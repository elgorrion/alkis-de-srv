"""alkis-ingest CLI: migrations, metadata seeding, parallel ingestion, probe, and purge."""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlparse

import psycopg
import typer

from alkis_de_srv.config import AppSettings, SourcesRegistry, load_sources_registry
from alkis_de_srv.ingest.runner import ingest_state_layer, probe_all_sources
from alkis_de_srv.ingest.swap import (
    apply_migrations,
    purge_partition,
    seed_metadata_from_registry,
)
from alkis_de_srv.ingest.vg250 import ingest_vg250
from alkis_de_srv.models import ALL_LAYERS, AdapterKind, LayerName

app = typer.Typer(
    name="alkis-ingest",
    help="alkis-de-srv ingestion, migration, probe, and partition management CLI.",
    no_args_is_help=True,
)

# Longest Processing Time (LPT) scheduling priority: heaviest vector layers first.
_LAYER_WEIGHT: dict[LayerName, int] = {
    LayerName.FLURSTUECKE: 5,
    LayerName.GEBAEUDE: 4,
    LayerName.NUTZUNG: 3,
    LayerName.KATASTERBEZIRKE: 2,
    LayerName.VERWALTUNGSEINHEITEN: 1,
}


def _load_context() -> tuple[AppSettings, SourcesRegistry]:
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
    return settings, registry


def plan_ingestion_units(
    registry: SourcesRegistry,
    codes: list[str],
    layers: list[LayerName],
) -> tuple[list[tuple[str, LayerName]], dict[tuple[str, LayerName], tuple[str, LayerName]]]:
    """Build LPT-ordered (land_code, layer) work units and sql_derived dependency edges.

    Returns ``(ordered_units, dependencies)`` where ``dependencies[unit] = prerequisite_unit``
    for any ``sql_derived`` layer whose source layer is also part of the requested batch.
    """
    unique_layers = list(dict.fromkeys(layers))
    requested_set = {(code, lyr) for code in codes for lyr in unique_layers}
    dependencies: dict[tuple[str, LayerName], tuple[str, LayerName]] = {}

    units: list[tuple[str, LayerName]] = []
    for code in codes:
        st_cfg = registry.states[code]
        for lyr in unique_layers:
            lcfg = st_cfg.layers[lyr]
            if lcfg.adapter == AdapterKind.SQL_DERIVED and lcfg.derived_from:
                try:
                    dep_layer = LayerName(lcfg.derived_from)
                except ValueError:
                    dep_layer = None
                if dep_layer is not None and (code, dep_layer) in requested_set:
                    dependencies[(code, lyr)] = (code, dep_layer)
            units.append((code, lyr))

    # LPT ordering: heavier layers first; keep deterministic state code tie-breaker.
    units.sort(key=lambda u: (-_LAYER_WEIGHT[u[1]], u[0]))
    # Ensure prerequisites precede dependents for sequential execution.
    if dependencies:
        ordered: list[tuple[str, LayerName]] = []
        placed: set[tuple[str, LayerName]] = set()
        for unit in units:
            dep = dependencies.get(unit)
            if dep is not None and dep not in placed:
                ordered.append(dep)
                placed.add(dep)
            if unit not in placed:
                ordered.append(unit)
                placed.add(unit)
        units = ordered
    return units, dependencies


def _unit_host_key(registry: SourcesRegistry, unit: tuple[str, LayerName]) -> str | None:
    """Return upstream hostname for rate-limited WFS/ATOM endpoints (None for bulk/SQL)."""
    code, lyr = unit
    lcfg = registry.states[code].layers[lyr]
    if lcfg.adapter in (
        AdapterKind.PAGED_WFS,
        AdapterKind.QUADTREE_WFS,
        AdapterKind.ATOM_STORED_QUERY,
    ):
        url = lcfg.derived_from or lcfg.url
        if url:
            return urlparse(url).netloc.lower() or None
    return None


@app.command("migrate")
def cmd_migrate(
    sql_dir: Path = typer.Option(Path("sql"), help="Directory with SQL migrations"),
) -> None:
    """Apply PostGIS 19 migrations (sql/001..005) idempotently."""
    settings = AppSettings()
    with psycopg.connect(settings.database_url) as conn:
        applied = apply_migrations(conn, sql_dir=sql_dir)
    typer.echo(f"Applied {len(applied)} SQL migrations: {', '.join(applied)}")


@app.command("seed-meta")
def cmd_seed_meta() -> None:
    """Seed meta.state_layer_status for all 16 states x 5 layers from config/sources.yaml."""
    settings, registry = _load_context()
    with psycopg.connect(settings.database_url) as conn:
        count = seed_metadata_from_registry(
            conn, states=registry.states, license_urls=registry.license_urls
        )
    typer.echo(f"Seeded {count} state x layer metadata rows.")


@app.command("ingest-vg250")
def cmd_ingest_vg250(
    cache_dir: Path | None = typer.Option(
        None, help="Cache directory for BKG VG250 ZIP (defaults to parent of VG250_GPKG_PATH)"
    ),
    bavaria_clip_path: Path | None = typer.Option(
        None, help="Output GeoPackage for MapProxy Bavaria clip (defaults to VG250_GPKG_PATH)"
    ),
) -> None:
    """Download BKG VG250, populate meta.state_boundaries (16 states), and export Bavaria clip."""
    settings, registry = _load_context()
    effective_clip = bavaria_clip_path or settings.vg250_gpkg_path
    effective_cache = cache_dir or effective_clip.parent
    with psycopg.connect(settings.database_url) as conn:
        report = ingest_vg250(
            conn,
            registry=registry,
            cache_dir=effective_cache,
            bavaria_clip_path=effective_clip,
            user_agent=settings.user_agent,
        )
    typer.echo(
        f"Loaded {report.states_loaded} BKG VG250 state boundaries "
        f"(archive={report.archive_size_mb} MB, clip={report.bavaria_clip_path}, "
        f"duration={report.duration_s}s)"
    )


def _run_unit_worker(
    code: str,
    lyr: LayerName,
    max_archives: int | None,
    max_features: int | None,
    deduplicate: bool,
    force: bool,
) -> tuple[str, LayerName, bool, str]:
    """Process-isolated ingestion worker for one (land_code, layer) unit."""
    settings, registry = _load_context()
    with psycopg.connect(settings.database_url) as conn:
        try:
            res = ingest_state_layer(
                conn,
                land_code=code,
                layer=lyr,
                registry=registry,
                settings=settings,
                max_archives=max_archives,
                max_features=max_features,
                allow_deduplicate=deduplicate,
                force=force,
            )
            msg = (
                f"[{code}/{lyr}] status={res.status} rows={res.rows_staged} "
                f"repaired={res.rows_invalid_fixed} duration={res.duration_s:.2f}s"
            )
            print(msg, flush=True)
            return code, lyr, True, msg
        except Exception as exc:
            err_msg = f"[{code}/{lyr}] FAILED: {exc}"
            print(err_msg, file=sys.stderr, flush=True)
            return code, lyr, False, err_msg


@app.command("run")
def cmd_run(
    state: list[str] = typer.Option(
        [],
        "--state",
        "-s",
        help="2-digit Bundesland code(s), e.g. 05 11. Defaults to ENABLED_STATES.",
    ),
    layer: list[LayerName] = typer.Option(
        [], "--layer", "-l", help="Canonical layer name(s). Defaults to all 5 layers."
    ),
    schedule_filter: str | None = typer.Option(
        None, "--schedule", help="Optional filter: 'quarterly' or 'monthly'."
    ),
    max_archives: int | None = typer.Option(
        None, "--max-archives", help="Optional cap on bulk archives downloaded per layer."
    ),
    max_features: int | None = typer.Option(
        None, "--max-features", help="Optional cap on features fetched per layer."
    ),
    force: bool = typer.Option(
        False, "--force", help="Ignore previous ETag/Last-Modified and re-ingest."
    ),
    deduplicate: bool = typer.Option(
        False,
        "--deduplicate",
        help="Deduplicate duplicate canonical PK rows across county/tile overlaps in staging.",
    ),
    workers: int = typer.Option(
        1, "--workers", "-w", min=1, max=16, help="Parallel worker processes."
    ),
) -> None:
    """Run isolated staging -> quality-gate -> atomic partition swap ingestion."""
    settings, registry = _load_context()
    codes = (
        [c.zfill(2) for c in state]
        if state
        else registry.enabled_state_codes(settings.enabled_states)
    )
    layers = layer or list(ALL_LAYERS)
    active_codes = [
        c for c in codes if not (schedule_filter and registry.states[c].schedule != schedule_filter)
    ]
    units, dependencies = plan_ingestion_units(registry, active_codes, layers)

    failures = 0
    if workers <= 1 or len(units) <= 1:
        failed_units: set[tuple[str, LayerName]] = set()
        for code, lyr in units:
            dep = dependencies.get((code, lyr))
            if dep is not None and dep in failed_units:
                failures += 1
                print(
                    f"[{code}/{lyr}] SKIPPED: prerequisite {dep[0]}/{dep[1]} failed",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            _, _, ok, _ = _run_unit_worker(
                code, lyr, max_archives, max_features, deduplicate, force
            )
            if not ok:
                failures += 1
                failed_units.add((code, lyr))
    else:
        pending = list(units)
        completed_ok: set[tuple[str, LayerName]] = set()
        completed_fail: set[tuple[str, LayerName]] = set()
        in_flight: dict[Future[tuple[str, LayerName, bool, str]], tuple[str, LayerName]] = {}
        host_active: dict[str, int] = defaultdict(int)
        max_per_wfs_host = 1
        max_pool = min(workers, len(units))

        with ProcessPoolExecutor(max_workers=max_pool) as pool:
            while pending or in_flight:
                progressed = False
                for unit in list(pending):
                    if len(in_flight) >= max_pool:
                        break
                    dep = dependencies.get(unit)
                    if dep is not None:
                        if dep in completed_fail:
                            pending.remove(unit)
                            completed_fail.add(unit)
                            failures += 1
                            print(
                                f"[{unit[0]}/{unit[1]}] SKIPPED: prerequisite "
                                f"{dep[0]}/{dep[1]} failed",
                                file=sys.stderr,
                                flush=True,
                            )
                            progressed = True
                            continue
                        if dep not in completed_ok:
                            continue
                    host = _unit_host_key(registry, unit)
                    if host is not None and host_active[host] >= max_per_wfs_host:
                        continue
                    pending.remove(unit)
                    if host is not None:
                        host_active[host] += 1
                    fut = pool.submit(
                        _run_unit_worker,
                        unit[0],
                        unit[1],
                        max_archives,
                        max_features,
                        deduplicate,
                        force,
                    )
                    in_flight[fut] = unit
                    progressed = True

                if not in_flight:
                    if not progressed and pending:
                        # Defensive break if cyclic/unsatisfiable dependency were ever introduced
                        failures += len(pending)
                        break
                    continue

                done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done:
                    unit = in_flight.pop(fut)
                    host = _unit_host_key(registry, unit)
                    if host is not None and host_active[host] > 0:
                        host_active[host] -= 1
                    _, _, ok, _ = fut.result()
                    if ok:
                        completed_ok.add(unit)
                    else:
                        completed_fail.add(unit)
                        failures += 1

    if failures:
        sys.exit(1)


@app.command("probe")
def cmd_probe(
    state: list[str] = typer.Option(
        [], "--state", "-s", help="Specific state codes (default: all)."
    ),
    all_states: bool = typer.Option(False, "--all", help="Probe all 16 states."),
) -> None:
    """Run read-only upstream endpoint health checks."""
    _, registry = _load_context()
    codes = list(registry.states.keys()) if all_states or not state else [c.zfill(2) for c in state]
    results = probe_all_sources(registry, states=codes)
    typer.echo(json.dumps(results, indent=2, ensure_ascii=False))
    if any(not r.get("ok", False) for r in results):
        sys.exit(1)


@app.command("purge")
def cmd_purge(
    state: str = typer.Option(..., "--state", "-s", help="2-digit Bundesland code to purge."),
    layer: list[LayerName] = typer.Option(
        [], "--layer", "-l", help="Layers to purge (default: all 5)."
    ),
) -> None:
    """Truncate one state's partition(s) cleanly and reset metadata counts."""
    settings = AppSettings()
    code = state.zfill(2)
    layers = layer or list(ALL_LAYERS)
    with psycopg.connect(settings.database_url) as conn:
        for lyr in layers:
            purge_partition(conn, land_code=code, layer=lyr)
            typer.echo(f"Purged public.{lyr}_{code}")


if __name__ == "__main__":
    app()
