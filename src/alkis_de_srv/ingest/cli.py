"""alkis-ingest CLI: migrations, metadata seeding, per-state ingestion, probe, and purge."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import psycopg
import typer

from alkis_de_srv.config import AppSettings, load_sources_registry
from alkis_de_srv.ingest.runner import ingest_state_layer, probe_all_sources
from alkis_de_srv.ingest.swap import (
    apply_migrations,
    purge_partition,
    seed_metadata_from_registry,
)
from alkis_de_srv.ingest.vg250 import ingest_vg250
from alkis_de_srv.models import ALL_LAYERS, LayerName

app = typer.Typer(
    name="alkis-ingest",
    help="alkis-de-srv ingestion, migration, probe, and partition management CLI.",
    no_args_is_help=True,
)


def _load_context() -> tuple[AppSettings, object]:
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
    return settings, registry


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
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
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
    settings = AppSettings()
    effective_clip = bavaria_clip_path or settings.vg250_gpkg_path
    effective_cache = cache_dir or effective_clip.parent
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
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


def _run_state_worker(
    code: str,
    layers: list[LayerName],
    max_archives: int | None,
    max_features: int | None,
    deduplicate: bool,
    force: bool,
) -> tuple[str, int, list[tuple[bool, str]]]:
    """Process-isolated ingestion worker for one Bundesland (avoids Python GIL contention)."""
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
    state_failures = 0
    messages: list[tuple[bool, str]] = []
    with psycopg.connect(settings.database_url) as conn:
        for lyr in layers:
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
                messages.append((False, msg))
            except Exception as exc:
                state_failures += 1
                err_msg = f"[{code}/{lyr}] FAILED: {exc}"
                print(err_msg, file=sys.stderr, flush=True)
                messages.append((True, err_msg))
    return code, state_failures, messages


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
        1, "--workers", "-w", min=1, max=16, help="Parallel state worker threads."
    ),
) -> None:
    """Run isolated staging -> quality-gate -> atomic partition swap ingestion."""
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
    codes = (
        [c.zfill(2) for c in state]
        if state
        else registry.enabled_state_codes(settings.enabled_states)
    )
    layers = layer or list(ALL_LAYERS)
    active_codes = [
        c for c in codes if not (schedule_filter and registry.states[c].schedule != schedule_filter)
    ]

    failures = 0
    if workers <= 1 or len(active_codes) <= 1:
        for code in active_codes:
            _, st_fail, _ = _run_state_worker(
                code, layers, max_archives, max_features, deduplicate, force
            )
            failures += st_fail
    else:
        with ProcessPoolExecutor(max_workers=min(workers, len(active_codes))) as pool:
            futs = [
                pool.submit(
                    _run_state_worker, code, layers, max_archives, max_features, deduplicate, force
                )
                for code in active_codes
            ]
            for fut in as_completed(futs):
                _, st_fail, _ = fut.result()
                failures += st_fail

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
    settings = AppSettings()
    registry = load_sources_registry(settings.sources_path, settings.local_sources_path)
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
