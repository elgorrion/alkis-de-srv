"""AdV 20-character Flurstueckskennzeichen (flstkennz) normalization and validation."""

from __future__ import annotations

import re

FLSTKENNZ_RE = re.compile(r"^[0-9]{18}[0-9_]{2}$")
_DIGITS_ONLY_RE = re.compile(r"[^0-9]")


def _digits(value: str | int | None) -> str:
    if value is None:
        return ""
    return _DIGITS_ONLY_RE.sub("", str(value).strip())


def format_flurstueck_label(zaehler: str | int | None, nenner: str | int | None) -> str | None:
    """Format uniform QGIS parcel display label: '12/3' or '12'."""
    z_str = str(zaehler).strip().lstrip("0") if zaehler is not None else ""
    if not z_str and zaehler is not None and str(zaehler).strip():
        z_str = "0"
    if not z_str:
        return None

    n_raw = str(nenner).strip() if nenner is not None else ""
    n_clean = n_raw.lstrip("0")
    if n_clean:
        return f"{z_str}/{n_clean}"
    return z_str


def normalize_flstkennz(
    raw: str | None,
    *,
    land_code: str,
    gemarkung_code: str | None = None,
    flur_code: str | None = None,
    zaehler: str | int | None = None,
    nenner: str | int | None = None,
) -> str:
    """Validate or deterministically synthesize a 20-char AdV flstkennz.

    Standard AdV layout:
      LL (2) + GGGG (4) + FFF (3) + ZZZZZ (5) + NNNN (4) + __ (2) = 20 chars.
    """
    land = land_code.strip().zfill(2)
    if len(land) != 2 or not land.isdigit():
        raise ValueError(f"Invalid land_code: {land_code!r}")

    if raw:
        cleaned = raw.strip().replace(" ", "").replace("-", "")
        if FLSTKENNZ_RE.match(cleaned):
            if cleaned[:2] != land:
                # Some legacy feeds omit leading state code or differ; keep explicit land_code
                cleaned = land + cleaned[2:]
            return cleaned
        if len(cleaned) == 18 and cleaned.isdigit():
            return (land + cleaned[2:] if cleaned[:2] != land else cleaned) + "__"
        if len(cleaned) == 20 and cleaned[:18].isdigit() and cleaned[18:] in ("__", "00"):
            return land + cleaned[2:] if cleaned[:2] != land else cleaned

    # Deterministic synthesis from component parts
    gmk_digits = _digits(gemarkung_code)
    if len(gmk_digits) == 6 and gmk_digits.startswith(land):
        gmk4 = gmk_digits[2:]
    elif len(gmk_digits) >= 4:
        gmk4 = gmk_digits[-4:]
    else:
        gmk4 = gmk_digits.zfill(4)

    flur_digits = _digits(flur_code)
    flur3 = flur_digits[-3:].zfill(3) if flur_digits else "000"

    zae_digits = _digits(zaehler)
    if not zae_digits:
        raise ValueError(
            f"Cannot synthesize flstkennz for land={land}: missing raw flstkennz and zaehler"
        )
    zae5 = zae_digits[-5:].zfill(5)

    nen_digits = _digits(nenner)
    nen4 = nen_digits[-4:].zfill(4) if nen_digits else "0000"

    candidate = f"{land}{gmk4}{flur3}{zae5}{nen4}__"
    if not FLSTKENNZ_RE.match(candidate):
        raise ValueError(f"Synthesized invalid flstkennz: {candidate!r}")
    return candidate


def parse_flstkennz_parts(flstkennz: str) -> tuple[str, str, str, str, str | None]:
    """Return (land_code, gemarkung_code_6, flur_code_3, zaehler, nenner_or_none)."""
    if not FLSTKENNZ_RE.match(flstkennz):
        raise ValueError(f"Invalid flstkennz format: {flstkennz!r}")
    land_code = flstkennz[0:2]
    gemarkung_code = flstkennz[0:6]
    flur_code = flstkennz[6:9]
    zaehler = flstkennz[9:14].lstrip("0") or "0"
    nen_raw = flstkennz[14:18].lstrip("0")
    nenner = nen_raw if nen_raw else None
    return land_code, gemarkung_code, flur_code, zaehler, nenner
