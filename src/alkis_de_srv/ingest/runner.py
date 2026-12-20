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
from alkis_de_srv.config import AppSettings, SourcesRegistry
from alkis_de_srv.ingest.gates import QualityGateError
from alkis_de_srv.ingest.swap import (
    PartitionSwapResult,
    _build_staging_indexes,
    _previous_feature_count,
    _table_exists,
    detach_live_partition_safely,
    ensure_live_partition_reattached,
    ingest_rows_into_partition,
    load_reference_boundary,
    record_run_failure,
    record_run_start,
    sweep_orphan_old_tables,
)
from alkis_de_srv.models import AdapterKind, CapabilityClass, LayerName, SourceMode
from alkis_de_srv.normalize import PIIViolationError, normalize_batch


def run_sql_derived_layer(
    conn: psycopg.Connection[Any],
    *,
    land_code: str,
    layer: LayerName,
    registry: SourcesRegistry,
) -> PartitionSwapResult:
    """Execute SQL-derived layer build with audit trail, empty/retention gates, and recovery."""
    state_cfg = registry.states[land_code]
    layer_cfg = state_cfg.layers[layer]
    if layer != LayerName.KATASTERBEZIRKE:
        raise ValueError(f"SQL derivation is only defined for katasterbezirke, got {layer!r}")

    started = time.monotonic()
    run_id = uuid.uuid4()
    run_short = run_id.hex[:8]
    layer_str = str(layer)
    staging_name = f"{layer_str}_{land_code}_{run_short}"
    partition_name = f"{layer_str}_{land_code}"
    old_name = f"{layer_str}_{land_code}_old_{run_short}"
    license_url = registry.license_url_for(state_cfg.license_id)

    sweep_orphan_old_tables(conn)
    record_run_start(conn, run_id=run_id, land_code=land_code, layer=layer)
    prev_count = _previous_feature_count(conn, land_code, layer)

    try:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    "CREATE TABLE staging.{} "
                    "(LIKE public.{} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
                ).format(sql.Identifier(staging_name), sql.Identifier(layer_str))
            )
            union_sql = SqlDerivedAdapter.build_katasterbezirke_union_sql(
                land_code=land_code, staging_name=staging_name
            )
            cur.execute(union_sql)
            cur.execute(
                sql.SQL("SELECT count(*) FROM staging.{}").format(sql.Identifier(staging_name))
            )
            row = cur.fetchone()
            staged_count = int(row[0]) if row else 0
            if staged_count == 0:
                raise QualityGateError(
                    f"SQL derivation for {land_code}/{layer} produced 0 rows (source empty)"
                )
            if prev_count > 0 and (staged_count / prev_count) < layer_cfg.min_retention_ratio:
                raise QualityGateError(
                    f"SQL derivation non-regression gate failed for {land_code}/{layer}: "
                    f"staged={staged_count} vs previous={prev_count}"
                )
            _build_staging_indexes(cur, layer=layer, staging_name=staging_name, land_code=land_code)
        conn.commit()

        detach_live_partition_safely(conn, layer_str=layer_str, partition_name=partition_name)

        now = datetime.now(UTC)
        duration_s = time.monotonic() - started
        with conn.transaction(), conn.cursor() as cur:
            if _table_exists(conn, "public", partition_name):
                cur.execute(
                    sql.SQL("ALTER TABLE public.{} RENAME TO {}").format(
                        sql.Identifier(partition_name), sql.Identifier(old_name)
                    )
                )
            cur.execute(
                sql.SQL("ALTER TABLE staging.{} SET SCHEMA public").format(
                    sql.Identifier(staging_name)
                )
            )
            cur.execute(
                sql.SQL("ALTER TABLE public.{} RENAME TO {}").format(
                    sql.Identifier(staging_name), sql.Identifier(partition_name)
                )
            )
            cur.execute(
                sql.SQL(
                    "ALTER TABLE public.{} ATTACH PARTITION public.{} FOR VALUES IN ({})"
                ).format(
                    sql.Identifier(layer_str),
                    sql.Identifier(partition_name),
                    sql.Literal(land_code),
                )
            )
            cur.execute(
                """
                INSERT INTO meta.state_layer_status (
                    land_code, layer_name, capability_class, source_mode,
                    last_success_at, last_attempt_at, last_status, last_error,
                    feature_count, license_id, license_url, attribution_text
                ) VALUES (
                    %s, %s, %s::meta.capability_class, 'derived_sql',
                    %s, %s, 'ok', NULL, %s, %s, %s, %s
                )
                ON CONFLICT (land_code, layer_name) DO UPDATE SET
                    capability_class = EXCLUDED.capability_class,
                    source_mode = 'derived_sql',
                    last_success_at = EXCLUDED.last_success_at,
                    last_attempt_at = EXCLUDED.last_attempt_at,
                    last_status = 'ok',
                    last_error = NULL,
                    feature_count = EXCLUDED.feature_count
                """,
                (
                    land_code,
                    layer_str,
                    str(layer_cfg.capability),
                    now,
                    now,
                    staged_count,
                    state_cfg.license_id,
                    license_url,
                    state_cfg.rendered_attribution(),
                ),
            )
            cur.execute(
                """
                UPDATE meta.ingestion_runs
                SET finished_at = %s,
                    status = 'ok',
                    rows_staged = %s,
                    rows_invalid_fixed = 0,
                    duration_s = %s
                WHERE run_id = %s
                """,
                (now, staged_count, duration_s, run_id),
            )

        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS public.{}").format(sql.Identifier(old_name)))
        conn.commit()

        return PartitionSwapResult(
            run_id=run_id,
            land_code=land_code,
            layer=layer,
            status="ok",
            rows_staged=staged_count,
            rows_invalid_fixed=0,
            duration_s=duration_s,
        )

    except Exception as exc:
        conn.rollback()
        duration_s = time.monotonic() - started
        err_msg = f"{type(exc).__name__}: {exc}"
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("DROP TABLE IF EXISTS staging.{}").format(sql.Identifier(staging_name))
            )
        conn.commit()
        recovery_diag = ensure_live_partition_reattached(
            conn,
            layer_str=layer_str,
            partition_name=partition_name,
            land_code=land_code,
        )
        if recovery_diag:
            err_msg = f"{err_msg}; {recovery_diag}"
        record_run_failure(
            conn,
            run_id=run_id,
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            license_url=license_url,
            source_mode=SourceMode.DERIVED_SQL,
            prev_count=prev_count,
            rows_invalid_fixed=0,
            duration_s=duration_s,
            error_detail=err_msg,
        )
        raise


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
    force: bool = False,
) -> PartitionSwapResult:
    """Run full fetch -> normalize -> quality gates -> atomic swap with full failure auditing."""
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
    ref_boundary = load_reference_boundary(conn, land_code) if enforce_state_bounds else None

    record_run_start(conn, run_id=run_id, land_code=land_code, layer=layer)

    cached_paths_to_purge: list[Any] = []
    try:
        cache_subdir = (
            settings.download_cache_dir / f"{land_code}_{layer}"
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
        batch = adapter.fetch_all(
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            previous_etag=previous_etag,
        )
        cached_paths_to_purge = list(batch.cached_paths)
        if batch.skipped_unchanged:
            now = datetime.now(UTC)
            duration_s = time.monotonic() - started
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE meta.ingestion_runs
                    SET finished_at = %s, status = 'skipped', duration_s = %s, etag_or_hash = %s
                    WHERE run_id = %s
                    """,
                    (now, duration_s, batch.etag_or_hash, run_id),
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

        normalized = normalize_batch(
            batch.features,
            layer=layer,
            land_code=land_code,
            state_cfg=state_cfg,
            enforce_state_bounds=enforce_state_bounds,
            reference_boundary=ref_boundary,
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

    return ingest_rows_into_partition(
        conn,
        rows=normalized.rows,
        land_code=land_code,
        layer=layer,
        state_cfg=state_cfg,
        layer_cfg=layer_cfg,
        license_url=license_url,
        rows_invalid_fixed=normalized.rows_invalid_fixed,
        etag_or_hash=batch.etag_or_hash,
        source_mode=SourceMode.CENTRAL_POSTGIS,
        enforce_state_bounds=enforce_state_bounds,
        run_id=run_id,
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
                            "ok": resp.status_code == 200
                            and b"ServiceExceptionReport" not in resp.content[:2048],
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
