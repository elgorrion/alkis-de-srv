"""PostGIS staging loader, orphan sweeper, and lock-aware atomic partition swapper."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, LiteralString, cast

import psycopg
from psycopg import sql
from shapely import from_wkb, set_srid, to_wkb
from shapely.geometry.base import BaseGeometry

from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.ingest.gates import QualityGateError, run_quality_gates
from alkis_de_srv.models import (
    LAYER_COLUMN_ORDER,
    LAYER_PK_COLUMNS,
    LayerName,
    RawFeature,
    SourceMode,
    default_source_mode,
)
from alkis_de_srv.normalize import PIIViolationError, normalize_batch
from alkis_de_srv.normalize.crs import prepare_buffered_boundary

_LOGGER = logging.getLogger(__name__)
_GEOM_COLUMNS: frozenset[str] = frozenset({"geom", "label_pt"})
_PG_DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(ms|s|min|h|d)?$", re.IGNORECASE)
_PG_UNIT_TO_SECONDS = {
    "ms": 0.001,
    "s": 1.0,
    "min": 60.0,
    "h": 3600.0,
    "d": 86400.0,
}


@dataclass(slots=True)
class PartitionSwapResult:
    run_id: uuid.UUID
    land_code: str
    layer: LayerName
    status: str
    rows_staged: int
    rows_invalid_fixed: int
    duration_s: float
    error_detail: str | None = None


def apply_migrations(conn: psycopg.Connection[Any], sql_dir: Path = Path("sql")) -> list[str]:
    """Apply sql/001..005 migrations idempotently in sorted filename order."""
    applied: list[str] = []
    for path in sorted(sql_dir.glob("*.sql")):
        content = cast(LiteralString, path.read_text(encoding="utf-8"))
        with conn.cursor() as cur:
            cur.execute(content)
        conn.commit()
        applied.append(path.name)
    return applied


def sweep_orphan_old_tables(
    conn: psycopg.Connection[Any],
    *,
    land_code: str | None = None,
    layer: LayerName | None = None,
) -> list[str]:
    """Drop detached alkis-de-srv partition backups matching canonical *_old_<hex8> names.

    When ``land_code`` and ``layer`` are supplied, sweeps only backups for that partition
    (safe inside a per-layer swap lock without racing unrelated parallel workers).
    """
    if land_code is not None and layer is not None:
        pattern = f"^{re.escape(str(layer))}_{re.escape(land_code)}_old_[0-9a-f]{{8}}$"
    else:
        pattern = (
            "^(flurstuecke|gebaeude|nutzung|katasterbezirke|verwaltungseinheiten)"
            "_(0[1-9]|1[0-6])_old_[0-9a-f]{8}$"
        )
    dropped: list[str] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public'
              AND c.relkind = 'r'
              AND c.relname ~ %s
              AND NOT EXISTS (
                  SELECT 1 FROM pg_inherits i WHERE i.inhrelid = c.oid
              )
              AND NOT EXISTS (
                  SELECT 1 FROM pg_locks l
                  WHERE l.relation = c.oid AND l.pid <> pg_backend_pid()
              )
            """,
            (pattern,),
        )
        names = [row[0] for row in cur.fetchall()]
        for name in names:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS public.{}").format(sql.Identifier(name)))
            dropped.append(name)
    conn.commit()
    return dropped


def sweep_orphan_staging_tables(conn: psycopg.Connection[Any]) -> list[str]:
    """Drop unlocked staging.* tables left behind by crashed (SIGKILL/OOM) ingestor runs."""
    pattern = (
        "^(flurstuecke|gebaeude|nutzung|katasterbezirke|verwaltungseinheiten)"
        "_(0[1-9]|1[0-6])_[0-9a-f]{8}$"
    )
    dropped: list[str] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT c.relname
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'staging'
              AND c.relkind = 'r'
              AND c.relname ~ %s
              AND NOT EXISTS (
                  SELECT 1 FROM pg_locks l
                  WHERE l.relation = c.oid AND l.pid <> pg_backend_pid()
              )
              AND NOT EXISTS (
                  SELECT 1 FROM meta.ingestion_runs r
                  WHERE r.status = 'running'
                    AND c.relname = r.layer_name || '_' || r.land_code || '_' ||
                        substr(replace(r.run_id::text, '-', ''), 1, 8)
              )
            """,
            (pattern,),
        )
        names = [row[0] for row in cur.fetchall()]
        for name in names:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS staging.{}").format(sql.Identifier(name)))
            dropped.append(name)
    conn.commit()
    return dropped


def load_reference_boundary(conn: psycopg.Connection[Any], land_code: str) -> BaseGeometry | None:
    """Load official VG250 state boundary polygon from meta.state_boundaries when available."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT ST_AsBinary(geom) FROM meta.state_boundaries WHERE land_code = %s",
            (land_code,),
        )
        row = cur.fetchone()
    conn.commit()
    if row and row[0] is not None:
        return from_wkb(bytes(row[0]))
    return None


def record_run_start(
    conn: psycopg.Connection[Any],
    *,
    run_id: uuid.UUID,
    land_code: str,
    layer: LayerName,
    etag_or_hash: str | None = None,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO meta.ingestion_runs (
                run_id, land_code, layer_name, started_at, status, etag_or_hash
            ) VALUES (%s, %s, %s, %s, 'running', %s)
            ON CONFLICT (run_id) DO UPDATE SET
                etag_or_hash = COALESCE(EXCLUDED.etag_or_hash, meta.ingestion_runs.etag_or_hash)
            """,
            (run_id, land_code, str(layer), datetime.now(UTC), etag_or_hash),
        )
    conn.commit()


def record_run_failure(
    conn: psycopg.Connection[Any],
    *,
    run_id: uuid.UUID,
    land_code: str,
    layer: LayerName,
    state_cfg: StateSourceConfig,
    layer_cfg: LayerSourceConfig,
    license_url: str | None,
    source_mode: SourceMode,
    prev_count: int,
    rows_invalid_fixed: int,
    duration_s: float,
    error_detail: str,
) -> None:
    """Persist failed run audit + state_layer_status without touching live feature counts."""
    safe_invalid_fixed = max(0, int(rows_invalid_fixed))
    now = datetime.now(UTC)
    layer_str = str(layer)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO meta.state_layer_status (
                land_code, layer_name, capability_class, source_mode,
                last_attempt_at, last_status, last_error, feature_count,
                source_url, license_id, license_url, attribution_text
            ) VALUES (
                %s, %s, %s::meta.capability_class, %s,
                %s, 'failed', %s, %s,
                %s, %s, %s, %s
            )
            ON CONFLICT (land_code, layer_name) DO UPDATE SET
                last_attempt_at = EXCLUDED.last_attempt_at,
                last_status = 'failed',
                last_error = EXCLUDED.last_error
            """,
            (
                land_code,
                layer_str,
                str(layer_cfg.capability),
                str(source_mode),
                now,
                error_detail,
                prev_count,
                layer_cfg.url,
                state_cfg.license_id,
                license_url,
                state_cfg.rendered_attribution(),
            ),
        )
        cur.execute(
            """
            UPDATE meta.ingestion_runs
            SET finished_at = %s,
                status = 'failed',
                rows_invalid_fixed = %s,
                duration_s = %s,
                error_detail = %s
            WHERE run_id = %s
            """,
            (now, safe_invalid_fixed, duration_s, error_detail, run_id),
        )
    conn.commit()


def _parse_pg_timeout_seconds(raw: str | None) -> float:
    if not raw:
        return 0.0
    text = raw.strip()
    if text == "0":
        return 0.0
    match = _PG_DURATION_RE.match(text)
    if not match:
        return 0.0
    value = float(match.group(1))
    unit = (match.group(2) or "ms").lower()
    return value * _PG_UNIT_TO_SECONDS.get(unit, 0.001)


def _current_statement_timeout_seconds(conn: psycopg.Connection[Any]) -> float:
    with conn.cursor() as cur:
        cur.execute("SELECT current_setting('statement_timeout')")
        row = cur.fetchone()
    conn.commit()
    return _parse_pg_timeout_seconds(str(row[0]) if row and row[0] is not None else None)


def _has_blocking_reader(
    conn: psycopg.Connection[Any], layer_str: str, partition_name: str
) -> bool:
    """Return True iff another session holds a lock on the target live table or partition."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_locks l
                WHERE l.database = (
                    SELECT oid FROM pg_database WHERE datname = current_database()
                )
                  AND l.pid <> pg_backend_pid()
                  AND l.relation IN (to_regclass(%s), to_regclass(%s))
            )
            """,
            (f"public.{layer_str}", f"public.{partition_name}"),
        )
        row = cur.fetchone()
    conn.commit()
    return bool(row and row[0])


def _partition_attach_state(
    conn: psycopg.Connection[Any], parent_table: str, partition_name: str
) -> Literal["attached", "pending_detach", "detached"]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT i.inhdetachpending
            FROM pg_inherits i
            JOIN pg_class parent ON i.inhparent = parent.oid
            JOIN pg_class child ON i.inhrelid = child.oid
            JOIN pg_namespace n ON parent.relnamespace = n.oid
            WHERE n.nspname = 'public'
              AND parent.relname = %s
              AND child.relname = %s
            """,
            (parent_table, partition_name),
        )
        row = cur.fetchone()
    if row is None:
        return "detached"
    return "pending_detach" if bool(row[0]) else "attached"


def detach_live_partition_safely(
    conn: psycopg.Connection[Any],
    *,
    layer_str: str,
    partition_name: str,
) -> None:
    """Detach or finalize a live partition without leaving it stranded in pending-detach."""
    state = _partition_attach_state(conn, layer_str, partition_name)
    conn.commit()
    if state == "detached":
        return

    if state == "pending_detach":
        prev_ac = conn.autocommit
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("ALTER TABLE public.{} DETACH PARTITION public.{} FINALIZE").format(
                        sql.Identifier(layer_str), sql.Identifier(partition_name)
                    )
                )
        finally:
            conn.autocommit = prev_ac
        return

    stmt_timeout_s = _current_statement_timeout_seconds(conn)
    if stmt_timeout_s > 0.0:
        deadline = time.monotonic() + min(stmt_timeout_s * 0.5, 5.0)
        while _has_blocking_reader(conn, layer_str, partition_name):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Active reader on public.{partition_name} prevented safe DETACH "
                    f"CONCURRENTLY within statement_timeout ({stmt_timeout_s:.2f}s)"
                )
            time.sleep(0.05)

    prev_ac = conn.autocommit
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute(
                sql.SQL("ALTER TABLE public.{} DETACH PARTITION public.{} CONCURRENTLY").format(
                    sql.Identifier(layer_str), sql.Identifier(partition_name)
                )
            )
    finally:
        conn.autocommit = prev_ac


def ensure_live_partition_reattached(
    conn: psycopg.Connection[Any],
    *,
    layer_str: str,
    partition_name: str,
    land_code: str,
) -> str | None:
    """Ensure a live partition is attached and visible (not detached or pending-detach).

    Returns a diagnostic string if a secondary database error prevents immediate reattachment.
    """
    try:
        state = _partition_attach_state(conn, layer_str, partition_name)
        conn.commit()
        if state == "attached":
            return None
        if state == "pending_detach":
            prev_ac = conn.autocommit
            conn.autocommit = True
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        sql.SQL(
                            "ALTER TABLE public.{} DETACH PARTITION public.{} FINALIZE"
                        ).format(sql.Identifier(layer_str), sql.Identifier(partition_name))
                    )
            finally:
                conn.autocommit = prev_ac
            state = _partition_attach_state(conn, layer_str, partition_name)
            conn.commit()

        if state == "detached" and _table_exists(conn, "public", partition_name):
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL(
                        "ALTER TABLE public.{} ATTACH PARTITION public.{} FOR VALUES IN ({})"
                    ).format(
                        sql.Identifier(layer_str),
                        sql.Identifier(partition_name),
                        sql.Literal(land_code),
                    )
                )
            conn.commit()
        return None
    except psycopg.Error as rec_exc:
        conn.rollback()
        diag = f"partition recovery error ({type(rec_exc).__name__}: {rec_exc})"
        _LOGGER.warning("Failed to reattach public.%s: %s", partition_name, diag)
        return diag


def _previous_feature_count(conn: psycopg.Connection[Any], land_code: str, layer: LayerName) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT feature_count
            FROM meta.state_layer_status
            WHERE land_code = %s AND layer_name = %s
            """,
            (land_code, str(layer)),
        )
        row = cur.fetchone()
    conn.commit()
    return int(row[0]) if row and row[0] is not None else 0


def _table_exists(conn: psycopg.Connection[Any], schema: str, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %s AND c.relname = %s
            """,
            (schema, table_name),
        )
        return cur.fetchone() is not None


def _serialize_geom(value: Any) -> Any:
    if value is None:
        return None
    return to_wkb(set_srid(value, 25832), hex=True, include_srid=True)


def _acquire_swap_lock(conn: psycopg.Connection[Any], layer_str: str) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (f"alkis_swap_{layer_str}",))
    conn.commit()


def _release_swap_lock(conn: psycopg.Connection[Any], layer_str: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (f"alkis_swap_{layer_str}",))
        conn.commit()
    except psycopg.Error:
        conn.rollback()


def _build_staging_indexes_and_analyze(
    conn: psycopg.Connection[Any],
    *,
    layer: LayerName,
    staging_name: str,
    land_code: str,
) -> None:
    """Build PK, CHECK constraint, GiST/B-tree indexes, and ANALYZE, committing per step.

    Committing after each DDL step keeps transaction lifetimes short so parallel workers'
    DETACH PARTITION CONCURRENTLY calls are never stalled by an unrelated long snapshot.
    """
    pk_cols = sql.SQL(", ").join(sql.Identifier(c) for c in LAYER_PK_COLUMNS[layer])
    stmts: list[sql.Composed] = [
        sql.SQL("ALTER TABLE staging.{} ADD PRIMARY KEY ({})").format(
            sql.Identifier(staging_name), pk_cols
        ),
        sql.SQL("ALTER TABLE staging.{} ADD CONSTRAINT {} CHECK (land_code = {})").format(
            sql.Identifier(staging_name),
            sql.Identifier(f"chk_{staging_name}_land"),
            sql.Literal(land_code),
        ),
        sql.SQL("CREATE INDEX {} ON staging.{} USING GIST (geom)").format(
            sql.Identifier(f"idx_{staging_name}_geom"),
            sql.Identifier(staging_name),
        ),
    ]
    if "label_pt" in LAYER_COLUMN_ORDER[layer]:
        stmts.append(
            sql.SQL("CREATE INDEX {} ON staging.{} USING GIST (label_pt)").format(
                sql.Identifier(f"idx_{staging_name}_label_pt"),
                sql.Identifier(staging_name),
            )
        )
    if layer == LayerName.FLURSTUECKE:
        stmts.append(
            sql.SQL("CREATE INDEX {} ON staging.{} (flstkennz)").format(
                sql.Identifier(f"idx_{staging_name}_flstkennz"),
                sql.Identifier(staging_name),
            )
        )
        stmts.append(
            sql.SQL("CREATE INDEX {} ON staging.{} (gemarkung_code, zaehler, nenner)").format(
                sql.Identifier(f"idx_{staging_name}_gmk_zae_nen"),
                sql.Identifier(staging_name),
            )
        )
    stmts.append(sql.SQL("ANALYZE staging.{}").format(sql.Identifier(staging_name)))

    for stmt in stmts:
        try:
            with conn.cursor() as cur:
                cur.execute(stmt)
            conn.commit()
        except psycopg.errors.UniqueViolation as uexc:
            conn.rollback()
            raise QualityGateError(
                f"Duplicate canonical PK keys in staged {land_code}/{layer}: {uexc}"
            ) from uexc


def _handle_swap_failure(
    conn: psycopg.Connection[Any],
    *,
    exc: Exception,
    run_id: uuid.UUID,
    started_wall: float,
    land_code: str,
    layer: LayerName,
    staging_name: str,
    partition_name: str,
    state_cfg: StateSourceConfig,
    layer_cfg: LayerSourceConfig,
    license_url: str | None,
    source_mode: SourceMode,
    prev_count: int,
    rows_invalid_fixed: int,
    detach_attempted: bool = False,
    cached_paths: Sequence[Path] | None = None,
) -> None:
    """Unified failure cleanup: purge poisoned cache, drop staging, reattach live if detached."""
    if isinstance(exc, PIIViolationError) and cached_paths:
        for cached_file in cached_paths:
            cached_file.unlink(missing_ok=True)
    conn.rollback()
    duration_s = time.monotonic() - started_wall
    err_msg = (
        f"PIIViolationError: Zero-PII gate blocked upstream payload ({land_code}/{layer})"
        if isinstance(exc, PIIViolationError)
        else f"{type(exc).__name__}: {exc}"
    )

    with conn.cursor() as cur:
        cur.execute(sql.SQL("DROP TABLE IF EXISTS staging.{}").format(sql.Identifier(staging_name)))
    conn.commit()

    # Only touch the live partition when this run actually entered the locked detach/swap phase.
    if detach_attempted:
        recovery_diag = ensure_live_partition_reattached(
            conn,
            layer_str=str(layer),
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
        source_mode=source_mode,
        prev_count=prev_count,
        rows_invalid_fixed=rows_invalid_fixed,
        duration_s=duration_s,
        error_detail=err_msg,
    )


def finalize_and_swap_staging(
    conn: psycopg.Connection[Any],
    *,
    run_id: uuid.UUID,
    started_wall: float,
    land_code: str,
    layer: LayerName,
    staging_name: str,
    rows_staged: int,
    rows_invalid_fixed: int,
    max_stand_date: date | None,
    prev_count: int,
    state_cfg: StateSourceConfig,
    layer_cfg: LayerSourceConfig,
    license_url: str | None,
    source_mode: SourceMode,
    force_fail_before_swap: bool = False,
    force_fail_after_detach: bool = False,
    cached_paths: Sequence[Path] | None = None,
) -> PartitionSwapResult:
    """Single canonical gate -> index+ANALYZE -> advisory-locked swap -> cleanup pipeline."""
    layer_str = str(layer)
    partition_name = f"{layer_str}_{land_code}"
    old_name = f"{layer_str}_{land_code}_old_{run_id.hex[:8]}"
    lock_held = False
    detach_attempted = False

    try:
        if rows_staged <= 0:
            raise QualityGateError(
                f"Staging build for {land_code}/{layer} produced 0 rows (source empty)"
            )

        if prev_count > 0:
            ratio = rows_staged / prev_count
            if ratio < layer_cfg.min_retention_ratio:
                raise QualityGateError(
                    f"Non-regression count gate failed for {land_code}/{layer}: "
                    f"staged={rows_staged} vs previous={prev_count} "
                    f"(ratio={ratio:.3f} < {layer_cfg.min_retention_ratio:.2f})"
                )

        _build_staging_indexes_and_analyze(
            conn, layer=layer, staging_name=staging_name, land_code=land_code
        )

        if force_fail_before_swap:
            raise RuntimeError("Intentional pre-swap failure (safety test)")

        _acquire_swap_lock(conn, layer_str)
        lock_held = True
        sweep_orphan_old_tables(conn, land_code=land_code, layer=layer)
        detach_attempted = True
        detach_live_partition_safely(conn, layer_str=layer_str, partition_name=partition_name)

        if force_fail_after_detach:
            raise RuntimeError("Intentional post-detach failure (recovery test)")

        now = datetime.now(UTC)
        duration_s = time.monotonic() - started_wall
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
                    source_stand_date, last_success_at, last_attempt_at,
                    last_status, last_error, feature_count, source_url,
                    license_id, license_url, attribution_text
                ) VALUES (
                    %s, %s, %s::meta.capability_class, %s,
                    %s, %s, %s,
                    'ok', NULL, %s, %s,
                    %s, %s, %s
                )
                ON CONFLICT (land_code, layer_name) DO UPDATE SET
                    capability_class = EXCLUDED.capability_class,
                    source_mode = EXCLUDED.source_mode,
                    source_stand_date = EXCLUDED.source_stand_date,
                    last_success_at = EXCLUDED.last_success_at,
                    last_attempt_at = EXCLUDED.last_attempt_at,
                    last_status = 'ok',
                    last_error = NULL,
                    feature_count = EXCLUDED.feature_count,
                    source_url = EXCLUDED.source_url,
                    license_id = EXCLUDED.license_id,
                    license_url = EXCLUDED.license_url,
                    attribution_text = EXCLUDED.attribution_text
                """,
                (
                    land_code,
                    layer_str,
                    str(layer_cfg.capability),
                    str(source_mode),
                    max_stand_date,
                    now,
                    now,
                    rows_staged,
                    layer_cfg.url,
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
                    rows_invalid_fixed = %s,
                    duration_s = %s
                WHERE run_id = %s
                """,
                (now, rows_staged, rows_invalid_fixed, duration_s, run_id),
            )

        _release_swap_lock(conn, layer_str)
        lock_held = False

        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS public.{}").format(sql.Identifier(old_name)))
        conn.commit()

        return PartitionSwapResult(
            run_id=run_id,
            land_code=land_code,
            layer=layer,
            status="ok",
            rows_staged=rows_staged,
            rows_invalid_fixed=rows_invalid_fixed,
            duration_s=duration_s,
        )
    except Exception as exc:
        try:
            _handle_swap_failure(
                conn,
                exc=exc,
                run_id=run_id,
                started_wall=started_wall,
                land_code=land_code,
                layer=layer,
                staging_name=staging_name,
                partition_name=partition_name,
                state_cfg=state_cfg,
                layer_cfg=layer_cfg,
                license_url=license_url,
                source_mode=source_mode,
                prev_count=prev_count,
                rows_invalid_fixed=rows_invalid_fixed,
                detach_attempted=detach_attempted,
                cached_paths=cached_paths,
            )
        finally:
            if lock_held:
                _release_swap_lock(conn, layer_str)
        raise


def _copy_rows_into_staging(
    conn: psycopg.Connection[Any],
    *,
    staging_name: str,
    layer: LayerName,
    rows: Sequence[dict[str, Any]],
) -> date | None:
    """COPY normalized rows into staging.<staging_name> and return max source_updated_at."""
    cols = LAYER_COLUMN_ORDER[layer]
    col_idents = sql.SQL(", ").join(sql.Identifier(c) for c in cols)
    copy_sql = sql.SQL("COPY staging.{} ({}) FROM STDIN").format(
        sql.Identifier(staging_name), col_idents
    )
    col_specs = [(c, c in _GEOM_COLUMNS) for c in cols]
    max_stand_date: date | None = None

    with conn.cursor() as cur:
        cur.execute("SET LOCAL synchronous_commit = off")
        with cur.copy(copy_sql) as copy:
            for row in rows:
                sdate = row.get("source_updated_at")
                if isinstance(sdate, date) and (
                    max_stand_date is None or sdate > max_stand_date
                ):
                    max_stand_date = sdate
                copy.write_row(
                    tuple(
                        _serialize_geom(row.get(c)) if is_geom else row.get(c)
                        for c, is_geom in col_specs
                    )
                )
    conn.commit()
    return max_stand_date


def _create_staging_table(
    conn: psycopg.Connection[Any], *, staging_name: str, layer_str: str
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE TABLE staging.{} "
                "(LIKE public.{} INCLUDING DEFAULTS INCLUDING CONSTRAINTS)"
            ).format(sql.Identifier(staging_name), sql.Identifier(layer_str))
        )
    conn.commit()


def ingest_rows_into_partition(
    conn: psycopg.Connection[Any],
    *,
    rows: Sequence[dict[str, Any]],
    land_code: str,
    layer: LayerName,
    state_cfg: StateSourceConfig,
    layer_cfg: LayerSourceConfig,
    license_url: str | None = None,
    rows_invalid_fixed: int = 0,
    etag_or_hash: str | None = None,
    source_mode: SourceMode = SourceMode.CENTRAL_POSTGIS,
    allow_deduplicate: bool = False,
    enforce_state_bounds: bool = True,
    force_fail_before_swap: bool = False,
    force_fail_after_detach: bool = False,
    run_id: uuid.UUID | None = None,
) -> PartitionSwapResult:
    """Validate an in-memory batch of normalized rows and atomically swap the partition."""
    started_wall = time.monotonic()
    effective_run_id = run_id or uuid.uuid4()
    layer_str = str(layer)
    staging_name = f"{layer_str}_{land_code}_{effective_run_id.hex[:8]}"
    partition_name = f"{layer_str}_{land_code}"

    record_run_start(
        conn,
        run_id=effective_run_id,
        land_code=land_code,
        layer=layer,
        etag_or_hash=etag_or_hash,
    )
    prev_count = _previous_feature_count(conn, land_code, layer)

    try:
        if rows_invalid_fixed < 0:
            raise ValueError(f"rows_invalid_fixed must be >= 0, got {rows_invalid_fixed}")
        ref_boundary = load_reference_boundary(conn, land_code) if enforce_state_bounds else None
        validated, _report = run_quality_gates(
            rows,
            layer=layer,
            land_code=land_code,
            state_cfg=state_cfg,
            previous_feature_count=prev_count,
            min_retention_ratio=layer_cfg.min_retention_ratio,
            allow_deduplicate=allow_deduplicate,
            enforce_state_bounds=enforce_state_bounds,
            reference_boundary=ref_boundary,
        )
        _create_staging_table(conn, staging_name=staging_name, layer_str=layer_str)
        max_stand_date = _copy_rows_into_staging(
            conn, staging_name=staging_name, layer=layer, rows=validated
        )
    except Exception as exc:
        _handle_swap_failure(
            conn,
            exc=exc,
            run_id=effective_run_id,
            started_wall=started_wall,
            land_code=land_code,
            layer=layer,
            staging_name=staging_name,
            partition_name=partition_name,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            license_url=license_url,
            source_mode=source_mode,
            prev_count=prev_count,
            rows_invalid_fixed=rows_invalid_fixed,
        )
        raise

    return finalize_and_swap_staging(
        conn,
        run_id=effective_run_id,
        started_wall=started_wall,
        land_code=land_code,
        layer=layer,
        staging_name=staging_name,
        rows_staged=len(validated),
        rows_invalid_fixed=rows_invalid_fixed,
        max_stand_date=max_stand_date,
        prev_count=prev_count,
        state_cfg=state_cfg,
        layer_cfg=layer_cfg,
        license_url=license_url,
        source_mode=source_mode,
        force_fail_before_swap=force_fail_before_swap,
        force_fail_after_detach=force_fail_after_detach,
    )


def ingest_stream_into_partition(
    conn: psycopg.Connection[Any],
    *,
    raw_features: Iterator[RawFeature],
    land_code: str,
    layer: LayerName,
    state_cfg: StateSourceConfig,
    layer_cfg: LayerSourceConfig,
    license_url: str | None = None,
    etag_or_hash: str | None = None,
    source_mode: SourceMode = SourceMode.CENTRAL_POSTGIS,
    allow_deduplicate: bool = False,
    enforce_state_bounds: bool = True,
    batch_size: int = 10_000,
    run_id: uuid.UUID | None = None,
    cached_paths: Sequence[Path] | None = None,
    force_fail_before_swap: bool = False,
    force_fail_after_detach: bool = False,
) -> PartitionSwapResult:
    """Stream raw features in bounded batches directly into staging.* and atomically swap.

    Memory usage stays bounded by ``batch_size`` regardless of state size (10M+ parcels).
    """
    started_wall = time.monotonic()
    effective_run_id = run_id or uuid.uuid4()
    layer_str = str(layer)
    staging_name = f"{layer_str}_{land_code}_{effective_run_id.hex[:8]}"
    partition_name = f"{layer_str}_{land_code}"

    record_run_start(
        conn,
        run_id=effective_run_id,
        land_code=land_code,
        layer=layer,
        etag_or_hash=etag_or_hash,
    )
    prev_count = _previous_feature_count(conn, land_code, layer)
    ref_boundary = load_reference_boundary(conn, land_code) if enforce_state_bounds else None
    prepared_boundary = prepare_buffered_boundary(ref_boundary)

    total_staged = 0
    total_repaired = 0
    max_stand_date: date | None = None

    try:
        _create_staging_table(conn, staging_name=staging_name, layer_str=layer_str)

        chunk: list[RawFeature] = []

        def _flush_chunk(items: list[RawFeature]) -> None:
            nonlocal total_staged, total_repaired, max_stand_date
            if not items:
                return
            norm = normalize_batch(
                items,
                layer=layer,
                land_code=land_code,
                state_cfg=state_cfg,
                enforce_state_bounds=enforce_state_bounds,
                reference_boundary=ref_boundary,
                prepared_boundary=prepared_boundary,
            )
            total_repaired += norm.rows_invalid_fixed
            if not norm.rows:
                return
            chunk_max = _copy_rows_into_staging(
                conn, staging_name=staging_name, layer=layer, rows=norm.rows
            )
            if chunk_max is not None and (max_stand_date is None or chunk_max > max_stand_date):
                max_stand_date = chunk_max
            total_staged += len(norm.rows)

        for feat in raw_features:
            chunk.append(feat)
            if len(chunk) >= batch_size:
                _flush_chunk(chunk)
                chunk.clear()
        if chunk:
            _flush_chunk(chunk)
            chunk.clear()

        if allow_deduplicate and total_staged > 0:
            pk_idents = sql.SQL(", ").join(sql.Identifier(c) for c in LAYER_PK_COLUMNS[layer])
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL(
                        "DELETE FROM staging.{tbl} a USING ("
                        "  SELECT ctid, ROW_NUMBER() OVER (PARTITION BY {pk} ORDER BY ctid) AS rn "
                        "  FROM staging.{tbl}"
                        ") b WHERE a.ctid = b.ctid AND b.rn > 1"
                    ).format(tbl=sql.Identifier(staging_name), pk=pk_idents)
                )
                if cur.rowcount is not None and cur.rowcount > 0:
                    total_staged -= cur.rowcount
            conn.commit()
    except Exception as exc:
        _handle_swap_failure(
            conn,
            exc=exc,
            run_id=effective_run_id,
            started_wall=started_wall,
            land_code=land_code,
            layer=layer,
            staging_name=staging_name,
            partition_name=partition_name,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            license_url=license_url,
            source_mode=source_mode,
            prev_count=prev_count,
            rows_invalid_fixed=total_repaired,
            cached_paths=cached_paths,
        )
        raise

    return finalize_and_swap_staging(
        conn,
        run_id=effective_run_id,
        started_wall=started_wall,
        land_code=land_code,
        layer=layer,
        staging_name=staging_name,
        rows_staged=total_staged,
        rows_invalid_fixed=total_repaired,
        max_stand_date=max_stand_date,
        prev_count=prev_count,
        state_cfg=state_cfg,
        layer_cfg=layer_cfg,
        license_url=license_url,
        source_mode=source_mode,
        force_fail_before_swap=force_fail_before_swap,
        force_fail_after_detach=force_fail_after_detach,
        cached_paths=cached_paths,
    )


def purge_partition(conn: psycopg.Connection[Any], *, land_code: str, layer: LayerName) -> None:
    """Truncate one state's partition cleanly and reset its metadata count to 0."""
    partition_name = f"{layer}_{land_code}"
    with conn.cursor() as cur:
        cur.execute(sql.SQL("TRUNCATE TABLE public.{}").format(sql.Identifier(partition_name)))
        cur.execute(
            """
            UPDATE meta.state_layer_status
            SET feature_count = 0, last_status = 'pending', last_error = NULL
            WHERE land_code = %s AND layer_name = %s
            """,
            (land_code, str(layer)),
        )
    conn.commit()


def seed_metadata_from_registry(
    conn: psycopg.Connection[Any],
    *,
    states: dict[str, StateSourceConfig],
    license_urls: dict[str, str],
) -> int:
    """Upsert baseline metadata rows for all 16 states x 5 layers without clobbering counts."""
    count = 0
    with conn.cursor() as cur:
        for land_code, state_cfg in states.items():
            for layer, layer_cfg in state_cfg.layers.items():
                mode = default_source_mode(layer_cfg.capability)
                cur.execute(
                    """
                    INSERT INTO meta.state_layer_status (
                        land_code, layer_name, capability_class, source_mode,
                        last_status, feature_count, source_url,
                        license_id, license_url, attribution_text
                    ) VALUES (
                        %s, %s, %s::meta.capability_class, %s,
                        'pending', 0, %s,
                        %s, %s, %s
                    )
                    ON CONFLICT (land_code, layer_name) DO UPDATE SET
                        capability_class = EXCLUDED.capability_class,
                        source_url = EXCLUDED.source_url,
                        license_id = EXCLUDED.license_id,
                        license_url = EXCLUDED.license_url,
                        attribution_text = EXCLUDED.attribution_text
                    """,
                    (
                        land_code,
                        str(layer),
                        str(layer_cfg.capability),
                        str(mode),
                        layer_cfg.url,
                        state_cfg.license_id,
                        license_urls.get(state_cfg.license_id),
                        state_cfg.rendered_attribution(),
                    ),
                )
                count += 1
    conn.commit()
    return count
