"""Fail-closed Zero-PII gate and canonical column allowlists."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from alkis_de_srv.models import LayerName

FORBIDDEN_PII_RE = re.compile(
    r"(eigentuem|eigentum|owner|grundbuch|buchungsblatt|buchungsstelle|"
    r"namensnummer|person|vorname|nachname|geburt|anschrift|adresse_eigent|"
    r"berechtigter|steuer|iban|email|telefon|handy)",
    re.IGNORECASE,
)

CANONICAL_COLUMNS: dict[LayerName, frozenset[str]] = {
    LayerName.FLURSTUECKE: frozenset(
        {
            "land_code",
            "flstkennz",
            "land_name",
            "gemarkung_code",
            "gemarkung_name",
            "flur_code",
            "zaehler",
            "nenner",
            "flurstueck_label",
            "amtliche_flaeche",
            "gemeinde_code",
            "gemeinde_name",
            "lagebezeichnung",
            "nutzungsart_text",
            "source_oid",
            "source_updated_at",
            "ingested_at",
            "geom",
            "label_pt",
        }
    ),
    LayerName.GEBAEUDE: frozenset(
        {
            "land_code",
            "source_oid",
            "gebaeude_funktion",
            "nutzung_text",
            "geschosse",
            "gemeinde_code",
            "gemeinde_name",
            "lagebezeichnung",
            "source_updated_at",
            "ingested_at",
            "geom",
        }
    ),
    LayerName.NUTZUNG: frozenset(
        {
            "land_code",
            "source_oid",
            "nutzungsart_gruppe",
            "nutzungsart",
            "bezeichnung",
            "name",
            "source_updated_at",
            "ingested_at",
            "geom",
        }
    ),
    LayerName.KATASTERBEZIRKE: frozenset(
        {
            "land_code",
            "bezirk_typ",
            "schluessel",
            "name",
            "gemeinde_code",
            "gemeinde_name",
            "source_oid",
            "source_updated_at",
            "ingested_at",
            "geom",
            "label_pt",
        }
    ),
    LayerName.VERWALTUNGSEINHEITEN: frozenset(
        {
            "land_code",
            "ebene",
            "schluessel",
            "name",
            "source_oid",
            "source_updated_at",
            "ingested_at",
            "geom",
            "label_pt",
        }
    ),
}


class PIIViolationError(ValueError):
    """Raised when an upstream record or output record violates the Zero-PII gate."""


def _fold_german(name: str) -> str:
    composed = unicodedata.normalize("NFKC", name).lower()
    return (
        composed.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    )


def _is_forbidden_key(name: str) -> bool:
    return bool(FORBIDDEN_PII_RE.search(name) or FORBIDDEN_PII_RE.search(_fold_german(name)))


def _collect_nested_keys(obj: Any, prefix: str = "") -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            key_str = str(k)
            path = f"{prefix}.{key_str}" if prefix else key_str
            found.append((path, key_str))
            found.extend(_collect_nested_keys(v, prefix=path))
    elif isinstance(obj, (list, tuple, set)):
        for idx, item in enumerate(obj):
            found.extend(_collect_nested_keys(item, prefix=f"{prefix}[{idx}]"))
    return found


def assert_no_pii_columns(
    columns: Iterable[str],
    *,
    allowed_input_columns: frozenset[str] | None = None,
    strict_allowlist: bool = False,
) -> None:
    """Reject any owner/Grundbuch/PII column (including German umlaut variants)."""
    col_list = list(columns)
    pii_hits = sorted(col for col in col_list if _is_forbidden_key(col))
    if pii_hits:
        raise PIIViolationError(
            f"Zero-PII gate rejected forbidden owner/personal columns: {pii_hits}"
        )

    if strict_allowlist and allowed_input_columns is not None:
        unknown = sorted(col for col in col_list if col.lower() not in allowed_input_columns)
        if unknown:
            raise PIIViolationError(
                f"Strict input allowlist rejected unexpected upstream columns: {unknown}"
            )


def assert_no_pii_payload(properties: Mapping[str, Any]) -> None:
    """Fail-closed recursive scan rejecting forbidden keys at any nesting depth."""
    all_pairs = _collect_nested_keys(properties)
    pii_hits = sorted(path for path, raw_key in all_pairs if _is_forbidden_key(raw_key))
    if pii_hits:
        raise PIIViolationError(
            f"Zero-PII gate rejected forbidden top-level or nested keys: {pii_hits}"
        )


def enforce_canonical_allowlist(layer: LayerName, record: Mapping[str, Any]) -> dict[str, Any]:
    """Fail-closed verification that every emitted key belongs to the canonical DDL allowlist."""
    allowed = CANONICAL_COLUMNS[layer]
    keys = set(record.keys())
    assert_no_pii_columns(keys)
    unexpected = sorted(keys - allowed)
    if unexpected:
        raise PIIViolationError(
            f"Canonical allowlist for layer '{layer}' rejected non-canonical columns: {unexpected}"
        )
    return dict(record)
