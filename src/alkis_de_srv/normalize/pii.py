"""Fail-closed Zero-PII gate and canonical column allowlists."""

from __future__ import annotations

import re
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


def assert_no_pii_columns(
    columns: Iterable[str],
    *,
    allowed_input_columns: frozenset[str] | None = None,
    strict_allowlist: bool = False,
) -> None:
    """Reject any owner/Grundbuch/PII column (and optionally any unknown column)."""
    col_list = list(columns)
    pii_hits = sorted(col for col in col_list if FORBIDDEN_PII_RE.search(col))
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
