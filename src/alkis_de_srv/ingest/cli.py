"""alkis-ingest CLI: migrations, metadata seeding, per-state ingestion, probe, and purge."""

from __future__ import annotations

import json
import sys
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
        None, "--schedule", help="Optional filter: 'monthly' or 'weekly'."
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

    failures = 0
    with psycopg.connect(settings.database_url) as conn:
        for code in codes:
            st_cfg = registry.states[code]
            if schedule_filter and st_cfg.schedule != schedule_filter:
                continue
            for lyr in layers:
                try:
                    res = ingest_state_layer(
                        conn,
                        land_code=code,
                        layer=lyr,
                        registry=registry,
                        settings=settings,
                    )
                    typer.echo(
                        f"[{code}/{lyr}] status={res.status} rows={res.rows_staged} "
                        f"repaired={res.rows_invalid_fixed} duration={res.duration_s:.2f}s"
                    )
                except Exception as exc:
                    failures += 1
                    typer.echo(f"[{code}/{lyr}] FAILED: {exc}", err=True)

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
