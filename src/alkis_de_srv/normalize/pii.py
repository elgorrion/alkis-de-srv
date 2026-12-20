"""Fail-closed Zero-PII gate and canonical column allowlists."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from functools import lru_cache
from typing import Any

from alkis_de_srv.models import LAYER_COLUMN_ORDER, LayerName

FORBIDDEN_PII_RE = re.compile(
    r"(eigentuem|eigentum|owner|grundbuch|buchungsblatt|buchungsstelle|"
    r"namensnummer|person|vorname|nachname|geburt|anschrift|adresse_eigent|"
    r"berechtigter|steuer|iban|email|telefon|handy)",
    re.IGNORECASE,
)

CANONICAL_COLUMNS: dict[LayerName, frozenset[str]] = {
    layer: frozenset(cols) for layer, cols in LAYER_COLUMN_ORDER.items()
}


class PIIViolationError(ValueError):
    """Raised when an upstream record or output record violates the Zero-PII gate."""


def _fold_german(name: str) -> str:
    composed = unicodedata.normalize("NFKC", name).lower()
    return (
        composed.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    )


@lru_cache(maxsize=4096)
def _is_forbidden_key(name: str) -> bool:
    return bool(FORBIDDEN_PII_RE.search(name) or FORBIDDEN_PII_RE.search(_fold_german(name)))


def _scan_nested_forbidden(obj: Any, prefix: str, hits: list[str]) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = k if isinstance(k, str) else str(k)
            if _is_forbidden_key(key_str):
                hits.append(f"{prefix}.{key_str}" if prefix else key_str)
            if isinstance(v, (Mapping, list, tuple, set)):
                path = f"{prefix}.{key_str}" if prefix else key_str
                _scan_nested_forbidden(v, path, hits)
    elif isinstance(obj, (list, tuple, set)):
        for idx, item in enumerate(obj):
            if isinstance(item, (Mapping, list, tuple, set)):
                _scan_nested_forbidden(item, f"{prefix}[{idx}]", hits)


def assert_no_pii_columns(
    columns: Iterable[str],
    *,
    allowed_input_columns: frozenset[str] | None = None,
    strict_allowlist: bool = False,
) -> None:
    """Reject any owner/Grundbuch/PII column (including German umlaut variants)."""
    pii_hits: list[str] = []
    unknown: list[str] = []
    check_allowlist = strict_allowlist and allowed_input_columns is not None
    for col in columns:
        if _is_forbidden_key(col):
            pii_hits.append(col)
        elif (
            check_allowlist
            and allowed_input_columns is not None
            and col.lower() not in allowed_input_columns
        ):
            unknown.append(col)
    if pii_hits:
        raise PIIViolationError(
            f"Zero-PII gate rejected forbidden owner/personal columns: {sorted(pii_hits)}"
        )
    if unknown:
        raise PIIViolationError(
            f"Strict input allowlist rejected unexpected upstream columns: {sorted(unknown)}"
        )


def assert_no_pii_payload(properties: Mapping[str, Any]) -> None:
    """Fail-closed recursive scan rejecting forbidden keys at any nesting depth."""
    hits: list[str] = []
    for k, v in properties.items():
        key_str = k if isinstance(k, str) else str(k)
        if _is_forbidden_key(key_str):
            hits.append(key_str)
        if isinstance(v, (Mapping, list, tuple, set)):
            _scan_nested_forbidden(v, key_str, hits)
    if hits:
        raise PIIViolationError(
            f"Zero-PII gate rejected forbidden top-level or nested keys: {sorted(hits)}"
        )


def enforce_canonical_allowlist(layer: LayerName, record: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed verification that every emitted key belongs to the canonical DDL allowlist."""
    allowed = CANONICAL_COLUMNS[layer]
    if record.keys() <= allowed:
        return dict(record)
    keys = set(record.keys())
    assert_no_pii_columns(keys)
    unexpected = sorted(keys - allowed)
    raise PIIViolationError(
        f"Canonical allowlist for layer '{layer}' rejected non-canonical columns: {unexpected}"
    )
