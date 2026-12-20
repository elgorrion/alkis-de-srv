"""High-level ingestion runner orchestrating adapters, normalization, SQL derivation, and swaps."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import psycopg
from psycopg import sql

from alkis_de_srv.adapters import SqlDerivedAdapter, create_adapter
from alkis_de_srv.adapters.base import is_ogc_capabilities_ok
from alkis_de_srv.config import AppSettings, SourcesRegistry
from alkis_de_srv.ingest.swap import (
    PartitionSwapResult,
    _create_staging_table,
    _handle_swap_failure,
    _previous_feature_count,
    finalize_and_swap_staging,
    ingest_stream_into_partition,
    record_run_failure,
    record_run_start,
)
from alkis_de_srv.models import AdapterKind, CapabilityClass, LayerName, SourceMode
from alkis_de_srv.normalize import PIIViolationError


def run_sql_derived_layer(
    conn: psycopg.Connection[Any],
    *,
    land_code: str,
    layer: LayerName,
    registry: SourcesRegistry,
) -> PartitionSwapResult:
    """Execute SQL-derived layer build via the unified advisory-locked swap pipeline."""
    state_cfg = registry.states[land_code]
    layer_cfg = state_cfg.layers[layer]
    if layer != LayerName.KATASTERBEZIRKE:
        raise ValueError(f"SQL derivation is only defined for katasterbezirke, got {layer!r}")

    started = time.monotonic()
    run_id = uuid.uuid4()
    layer_str = str(layer)
    staging_name = f"{layer_str}_{land_code}_{run_id.hex[:8]}"
    partition_name = f"{layer_str}_{land_code}"
    license_url = registry.license_url_for(state_cfg.license_id)

    record_run_start(conn, run_id=run_id, land_code=land_code, layer=layer)
    prev_count = _previous_feature_count(conn, land_code, layer)

    try:
        _create_staging_table(conn, staging_name=staging_name, layer_str=layer_str)
        union_sql = SqlDerivedAdapter.build_katasterbezirke_union_sql(
            land_code=land_code, staging_name=staging_name
        )
        with conn.cursor() as cur:
            cur.execute(union_sql)
            staged_count = int(cur.rowcount or 0)
            if staged_count == 0:
                cur.execute(
                    sql.SQL("SELECT count(*) FROM staging.{}").format(sql.Identifier(staging_name))
                )
                row = cur.fetchone()
                staged_count = int(row[0]) if row else 0
            cur.execute(
                sql.SQL("SELECT MAX(source_updated_at) FROM staging.{}").format(
                    sql.Identifier(staging_name)
                )
            )
            date_row = cur.fetchone()
            max_stand_date = date_row[0] if date_row else None
        conn.commit()
    except Exception as exc:
        _handle_swap_failure(
            conn,
            exc=exc,
            run_id=run_id,
            started_wall=started,
            land_code=land_code,
            layer=layer,
            staging_name=staging_name,
            partition_name=partition_name,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            license_url=license_url,
            source_mode=SourceMode.DERIVED_SQL,
            prev_count=prev_count,
            rows_invalid_fixed=0,
        )
        raise

    return finalize_and_swap_staging(
        conn,
        run_id=run_id,
        started_wall=started,
        land_code=land_code,
        layer=layer,
        staging_name=staging_name,
        rows_staged=staged_count,
        rows_invalid_fixed=0,
        max_stand_date=max_stand_date,
        prev_count=prev_count,
        state_cfg=state_cfg,
        layer_cfg=layer_cfg,
        license_url=license_url,
        source_mode=SourceMode.DERIVED_SQL,
    )


def _last_successful_etag(
    conn: psycopg.Connection[Any], land_code: str, layer: LayerName
) -> str | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT etag_or_hash
            FROM meta.ingestion_runs
            WHERE land_code = %s AND layer_name = %s AND status = 'ok' AND etag_or_hash IS NOT NULL
            ORDER BY finished_at DESC NULLS LAST, started_at DESC
            LIMIT 1
            """,
            (land_code, str(layer)),
        )
        row = cur.fetchone()
    conn.commit()
    return str(row[0]) if row and row[0] else None


def ingest_state_layer(
    conn: psycopg.Connection[Any],
    *,
    land_code: str,
    layer: LayerName,
    registry: SourcesRegistry,
    settings: AppSettings,
    transport: httpx.BaseTransport | None = None,
    max_archives: int | None = None,
    max_features: int | None = None,
    enforce_state_bounds: bool = True,
    allow_deduplicate: bool = False,
    force: bool = False,
) -> PartitionSwapResult:
    """Run streaming fetch -> normalize -> quality gates -> atomic swap with full auditing."""
    state_cfg = registry.states[land_code]
    layer_cfg = state_cfg.layers[layer]

    if layer_cfg.capability == CapabilityClass.OPEN_RASTER_NO_NUMBERS or (
        layer_cfg.adapter == AdapterKind.RASTER_PROXY
    ):
        return PartitionSwapResult(
            run_id=uuid.uuid4(),
            land_code=land_code,
            layer=layer,
            status="skipped",
            rows_staged=0,
            rows_invalid_fixed=0,
            duration_s=0.0,
            error_detail="Layer served via MapProxy raster fallback",
        )

    if layer_cfg.adapter == AdapterKind.SQL_DERIVED:
        return run_sql_derived_layer(conn, land_code=land_code, layer=layer, registry=registry)

    started = time.monotonic()
    run_id = uuid.uuid4()
    license_url = registry.license_url_for(state_cfg.license_id)
    prev_count = _previous_feature_count(conn, land_code, layer)
    previous_etag = None if force else _last_successful_etag(conn, land_code, layer)

    record_run_start(conn, run_id=run_id, land_code=land_code, layer=layer)

    cached_paths_to_purge: list[Any] = []
    try:
        cache_subdir = (
            settings.download_cache_dir / land_code
            if settings.download_cache_dir is not None
            else None
        )
        adapter = create_adapter(
            layer_cfg.adapter,
            timeout_s=max(settings.http_timeout_s, 120.0),
            user_agent=settings.user_agent,
            transport=transport,
            max_archives=max_archives,
            max_features=max_features,
            cache_dir=cache_subdir,
        )
        stream = adapter.open_stream(
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            previous_etag=previous_etag,
        )
        cached_paths_to_purge = list(stream.cached_paths)
        if stream.skipped_unchanged:
            now = datetime.now(UTC)
            duration_s = time.monotonic() - started
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE meta.ingestion_runs
                    SET finished_at = %s, status = 'skipped', duration_s = %s, etag_or_hash = %s
                    WHERE run_id = %s
                    """,
                    (now, duration_s, stream.etag_or_hash, run_id),
                )
            conn.commit()
            return PartitionSwapResult(
                run_id=run_id,
                land_code=land_code,
                layer=layer,
                status="skipped",
                rows_staged=0,
                rows_invalid_fixed=0,
                duration_s=duration_s,
            )
    except Exception as exc:
        if isinstance(exc, PIIViolationError):
            for cached_file in cached_paths_to_purge:
                cached_file.unlink(missing_ok=True)
        conn.rollback()
        error_detail = (
            f"PIIViolationError: Zero-PII gate blocked upstream payload ({land_code}/{layer})"
            if isinstance(exc, PIIViolationError)
            else f"{type(exc).__name__}: {exc}"
        )
        record_run_failure(
            conn,
            run_id=run_id,
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            license_url=license_url,
            source_mode=SourceMode.CENTRAL_POSTGIS,
            prev_count=prev_count,
            rows_invalid_fixed=0,
            duration_s=time.monotonic() - started,
            error_detail=error_detail,
        )
        raise

    return ingest_stream_into_partition(
        conn,
        raw_features=stream.features,
        land_code=land_code,
        layer=layer,
        state_cfg=state_cfg,
        layer_cfg=layer_cfg,
        license_url=license_url,
        etag_or_hash=stream.etag_or_hash,
        source_mode=SourceMode.CENTRAL_POSTGIS,
        allow_deduplicate=allow_deduplicate,
        enforce_state_bounds=enforce_state_bounds,
        run_id=run_id,
        cached_paths=cached_paths_to_purge,
    )


def probe_all_sources(
    registry: SourcesRegistry,
    *,
    states: list[str] | None = None,
    timeout_s: float = 15.0,
    transport: httpx.BaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Read-only reachability probe across configured state endpoints."""
    codes = states or list(registry.states.keys())
    results: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for code in codes:
        st = registry.states[code]
        for layer, lcfg in st.layers.items():
            if lcfg.adapter in (AdapterKind.SQL_DERIVED,):
                results.append(
                    {"land_code": code, "layer": str(layer), "ok": True, "mode": "sql_derived"}
                )
                continue
            if not lcfg.url or lcfg.url in seen_urls:
                continue
            seen_urls.add(lcfg.url)
            try:
                if lcfg.adapter == AdapterKind.RASTER_PROXY:
                    with httpx.Client(
                        timeout=timeout_s, follow_redirects=True, transport=transport
                    ) as client:
                        resp = client.get(
                            lcfg.url,
                            params={"SERVICE": "WMS", "REQUEST": "GetCapabilities"},
                        )
                        info = {
                            "ok": is_ogc_capabilities_ok(resp),
                            "status_code": resp.status_code,
                            "url": lcfg.url,
                        }
                else:
                    adapter = create_adapter(lcfg.adapter, timeout_s=timeout_s, transport=transport)
                    info = adapter.probe(layer_cfg=lcfg)
                results.append({"land_code": code, "layer": str(layer), **info})
            except Exception as exc:
                results.append(
                    {
                        "land_code": code,
                        "layer": str(layer),
                        "url": lcfg.url,
                        "ok": False,
                        "error": str(exc),
                    }
                )
    return results
