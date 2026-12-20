"""Ingestion pipeline: quality gates, staging loader, atomic partition swapper, and CLI."""

from alkis_de_srv.ingest.gates import QualityGateError, QualityGateReport, run_quality_gates
from alkis_de_srv.ingest.swap import (
    PartitionSwapResult,
    apply_migrations,
    ingest_rows_into_partition,
    purge_partition,
    sweep_orphan_old_tables,
)

__all__ = [
    "PartitionSwapResult",
    "QualityGateError",
    "QualityGateReport",
    "apply_migrations",
    "ingest_rows_into_partition",
    "purge_partition",
    "run_quality_gates",
    "sweep_orphan_old_tables",
]
