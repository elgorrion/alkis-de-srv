"""Normalization, Zero-PII enforcement, CRS/axis guard, and 6+1 schema mappers."""

from alkis_de_srv.normalize.crs import (
    AxisOrderError,
    check_within_state_bounds,
    compute_label_point,
    normalize_geometry,
    reproject_geometry,
)
from alkis_de_srv.normalize.flstkennz import (
    FLSTKENNZ_RE,
    format_flurstueck_label,
    normalize_flstkennz,
    parse_flstkennz_parts,
)
from alkis_de_srv.normalize.mappers import normalize_batch, normalize_feature
from alkis_de_srv.normalize.pii import (
    CANONICAL_COLUMNS,
    PIIViolationError,
    assert_no_pii_columns,
    assert_no_pii_payload,
    enforce_canonical_allowlist,
)

__all__ = [
    "CANONICAL_COLUMNS",
    "FLSTKENNZ_RE",
    "AxisOrderError",
    "PIIViolationError",
    "assert_no_pii_columns",
    "assert_no_pii_payload",
    "check_within_state_bounds",
    "compute_label_point",
    "enforce_canonical_allowlist",
    "format_flurstueck_label",
    "normalize_batch",
    "normalize_feature",
    "normalize_flstkennz",
    "normalize_geometry",
    "parse_flstkennz_parts",
    "reproject_geometry",
]
