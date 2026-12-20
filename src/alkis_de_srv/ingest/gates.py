"""Automated 4-stage ingestion quality gates before atomic partition swap."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from shapely.geometry import MultiPolygon

from alkis_de_srv.config import StateSourceConfig
from alkis_de_srv.models import LayerName
from alkis_de_srv.normalize.crs import check_within_state_bounds, prepare_buffered_boundary
from alkis_de_srv.normalize.flstkennz import FLSTKENNZ_RE
from alkis_de_srv.normalize.pii import enforce_canonical_allowlist


class QualityGateError(RuntimeError):
    """Raised when staged data fails any Zero-PII, uniqueness, CRS, or retention gate."""


@dataclass(slots=True)
class QualityGateReport:
    rows_checked: int
    duplicates_removed: int = 0
    previous_count: int = 0
    retention_ratio: float | None = None


def primary_key_tuple(layer: LayerName, row: dict[str, Any]) -> tuple[str, ...]:
    if layer == LayerName.FLURSTUECKE:
        return (str(row["land_code"]), str(row["flstkennz"]), str(row["source_oid"]))
    if layer in (LayerName.GEBAEUDE, LayerName.NUTZUNG):
        return (str(row["land_code"]), str(row["source_oid"]))
    if layer == LayerName.KATASTERBEZIRKE:
        return (
            str(row["land_code"]),
            str(row["bezirk_typ"]),
            str(row["schluessel"]),
            str(row["source_oid"]),
        )
    if layer == LayerName.VERWALTUNGSEINHEITEN:
        return (
            str(row["land_code"]),
            str(row["ebene"]),
            str(row["schluessel"]),
            str(row["source_oid"]),
        )
    raise ValueError(f"Unsupported layer: {layer!r}")


def run_quality_gates(
    rows: Sequence[dict[str, Any]],
    *,
    layer: LayerName,
    land_code: str,
    state_cfg: StateSourceConfig,
    previous_feature_count: int = 0,
    min_retention_ratio: float = 0.90,
    allow_deduplicate: bool = False,
    enforce_state_bounds: bool = True,
    reference_boundary: Any | None = None,
) -> tuple[list[dict[str, Any]], QualityGateReport]:
    """Run all 4 staging quality gates; fail-closed on any violation.

    1. Zero-PII & canonical allowlist gate
    2. flstkennz regex & PK uniqueness gate
    3. Geometry validity & state bounding-box containment gate
    4. Non-regression feature-count retention gate
    """
    if not rows:
        raise QualityGateError(f"Staging batch for {land_code}/{layer} is empty (0 rows)")

    validated: list[dict[str, Any]] = []
    seen_pks: set[tuple[str, ...]] = set()
    duplicates_removed = 0
    prepared_boundary = (
        prepare_buffered_boundary(reference_boundary)
        if (enforce_state_bounds and reference_boundary is not None)
        else None
    )

    for idx, row in enumerate(rows):
        # Gate 1: Zero-PII & canonical allowlist
        clean_row = enforce_canonical_allowlist(layer, row)
        if clean_row.get("land_code") != land_code:
            raise QualityGateError(
                f"Row {idx} has mismatched land_code={clean_row.get('land_code')!r} "
                f"(expected {land_code!r})"
            )

        # Gate 2: flstkennz format + uniqueness
        if layer == LayerName.FLURSTUECKE:
            flstkennz = str(clean_row.get("flstkennz", ""))
            if not FLSTKENNZ_RE.match(flstkennz):
                raise QualityGateError(f"Row {idx} failed flstkennz format gate: {flstkennz!r}")

        pk = primary_key_tuple(layer, clean_row)
        if pk in seen_pks:
            if allow_deduplicate:
                duplicates_removed += 1
                continue
            raise QualityGateError(
                f"Duplicate primary key detected before PK build in {land_code}/{layer}: {pk}"
            )
        seen_pks.add(pk)

        # Gate 3: Geometry & CRS containment
        geom = clean_row.get("geom")
        if not isinstance(geom, MultiPolygon) or geom.is_empty or not geom.is_valid:
            raise QualityGateError(
                f"Row {idx} ({pk}) failed geometry gate: expected valid non-empty MultiPolygon"
            )
        if enforce_state_bounds and not check_within_state_bounds(
            geom,
            state_cfg.bbox_25832,
            reference_boundary=reference_boundary,
            prepared_boundary=prepared_boundary,
        ):
            raise QualityGateError(
                f"Row {idx} ({pk}) fell outside state {land_code} bounds {state_cfg.bbox_25832}: "
                f"{geom.bounds}"
            )

        validated.append(clean_row)

    # Gate 4: Non-regression count retention
    retention_ratio: float | None = None
    if previous_feature_count > 0:
        retention_ratio = len(validated) / previous_feature_count
        if retention_ratio < min_retention_ratio:
            raise QualityGateError(
                f"Non-regression count gate failed for {land_code}/{layer}: "
                f"staged={len(validated)} vs previous={previous_feature_count} "
                f"(ratio={retention_ratio:.3f} < {min_retention_ratio:.2f})"
            )

    return validated, QualityGateReport(
        rows_checked=len(validated),
        duplicates_removed=duplicates_removed,
        previous_count=previous_feature_count,
        retention_ratio=retention_ratio,
    )
