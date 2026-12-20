"""All 6+1 ALKIS schema mappers normalizing upstream features into canonical EPSG:25832 rows."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import UTC, date, datetime
from typing import Any

from alkis_de_srv.config import StateSourceConfig
from alkis_de_srv.models import (
    LayerName,
    NormalizationResult,
    RawFeature,
    SchemaMapperKind,
)
from alkis_de_srv.normalize.crs import (
    AxisOrderError,
    check_within_state_bounds,
    compute_label_point,
    normalize_geometry,
    prepare_buffered_boundary,
)
from alkis_de_srv.normalize.flstkennz import (
    format_flurstueck_label,
    normalize_flstkennz,
    parse_flstkennz_parts,
)
from alkis_de_srv.normalize.pii import (
    PIIViolationError,
    assert_no_pii_payload,
    enforce_canonical_allowlist,
)


def _lower_props(props: dict[str, Any]) -> dict[str, Any]:
    return {k.lower(): v for k, v in props.items()}


def _pick(props: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        val = props.get(key.lower())
        if val is not None and val != "":
            return val
    return None


def _reject_non_scalar(val: Any) -> None:
    if isinstance(val, (dict, list, tuple, set)):
        raise PIIViolationError(
            "Refusing non-scalar upstream attribute value of type "
            f"{type(val).__name__}"
        )


def _as_str(val: Any) -> str | None:
    if val is None:
        return None
    _reject_non_scalar(val)
    text = str(val).strip()
    return text if text else None


def _as_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    _reject_non_scalar(val)
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    text = str(val).strip().replace(",", ".")
    try:
        return float(text)
    except ValueError:
        return None


def _as_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    _reject_non_scalar(val)
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    try:
        return int(float(str(val).strip()))
    except ValueError:
        return None


def _as_date(val: Any) -> date | None:
    if val is None or val == "":
        return None
    _reject_non_scalar(val)
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    text = str(val).strip()
    for candidate in (text[:10], text):
        try:
            return date.fromisoformat(candidate)
        except ValueError:
            continue
    return None


def _source_oid(
    props: dict[str, Any], raw_hint: str | None, fallback_seed: str, geom_wkb: bytes | None = None
) -> str:
    oid = _pick(
        props,
        "oid",
        "oi",
        "gml_id",
        "gmlid",
        "uuid",
        "objid",
        "identifikator",
        "objectid",
        "fid",
        "id",
        "idflurst",
    )
    oid_str = _as_str(oid)
    if oid_str is not None:
        return oid_str
    hint_str = _as_str(raw_hint)
    if hint_str is not None:
        return hint_str
    if geom_wkb is not None:
        return f"{fallback_seed}:{hashlib.sha256(geom_wkb).hexdigest()[:16]}"
    return fallback_seed


def _map_flurstuecke(
    mapper: SchemaMapperKind,
    props: dict[str, Any],
    *,
    land_code: str,
    land_name: str,
    raw_hint: str | None,
) -> dict[str, Any]:
    if mapper in (SchemaMapperKind.AVE, SchemaMapperKind.SL_ARCGIS, SchemaMapperKind.BY_OPENDATA):
        raw_kennz = _as_str(_pick(props, "flstkennz", "flstkz", "idflurst", "fsk"))
        gmk_code = _as_str(_pick(props, "gemaschl", "gmkschl", "gemarkung_schluessel", "gmk"))
        gmk_name = _as_str(_pick(props, "gemarkung", "gemarkung_name", "gmkname", "gmk__bez"))
        flur = _as_str(_pick(props, "flurschl", "flur", "flurnr", "fln"))
        zae = _as_str(_pick(props, "flstnrzae", "zaehler", "zae", "fsn__zae"))
        nen = _as_str(_pick(props, "flstnrnen", "nenner", "nen", "fsn__nen"))
        if zae is None:
            flurstnr = _as_str(_pick(props, "flurstnr", "flurstuecksnummer"))
            if flurstnr:
                parts = flurstnr.split("/", 1)
                zae = parts[0].strip() or None
                if nen is None and len(parts) > 1:
                    nen = parts[1].strip() or None
        flaeche = _as_float(
            _pick(props, "flaeche", "amtlicheflaeche", "amtliche_flaeche", "afl")
        )
        gmd_code = _as_str(_pick(props, "gmdschl", "gemeindeschl", "ags", "gem"))
        gmd_name = _as_str(_pick(props, "gemeinde", "gemeindename", "gem__bez"))
        lage = _as_str(_pick(props, "lagebeztxt", "lagebezeichnung", "lage"))
        tn = _as_str(_pick(props, "tntxt", "nutzungsart", "nutzung"))
        updated = _as_date(_pick(props, "aktualit", "aktualitaet", "beginn", "stand"))
    elif mapper == SchemaMapperKind.BW_NORA:
        raw_kennz = _as_str(_pick(props, "flurstueckskennzeichen", "flstkennz", "fsk"))
        gmk_code = _as_str(_pick(props, "gemarkungsnummer", "gemarkung_id", "gemaschl", "gmk"))
        gmk_name = _as_str(_pick(props, "gemarkungsname", "gemarkung_name", "gemarkung"))
        flur = _as_str(_pick(props, "flurnummer", "flur"))
        zae = _as_str(_pick(props, "zaehler", "flstnrzae"))
        nen = _as_str(_pick(props, "nenner", "flstnrnen"))
        flaeche = _as_float(_pick(props, "amtlicheflaeche", "amtliche_flaeche", "flaeche"))
        gmd_code = _as_str(_pick(props, "gemeindeschluessel", "gemeinde_id", "gmdschl"))
        gmd_name = _as_str(_pick(props, "gemeindename", "gemeinde_name", "gemeinde"))
        lage = _as_str(_pick(props, "lagebezeichnung", "lagebeztxt"))
        tn = _as_str(_pick(props, "tatsaechlichenutzung", "tntxt"))
        updated = _as_date(_pick(props, "beginnlebenszeitintervall", "beginn", "aktualit", "stand"))
    elif mapper == SchemaMapperKind.BE_ALKIS:
        raw_kennz = _as_str(_pick(props, "flstkennz", "kennzeichen", "fsko", "fsk"))
        gmk_code = _as_str(_pick(props, "gmk", "gemaschl", "gemarkung_nr"))
        gmk_name = _as_str(_pick(props, "namgmk", "gemarkung"))
        flur = _as_str(_pick(props, "fln", "flur"))
        zae = _as_str(_pick(props, "zae", "zaehler"))
        nen = _as_str(_pick(props, "nen", "nenner"))
        flaeche = _as_float(_pick(props, "afl", "flaeche", "amtliche_flaeche"))
        gmd_code = _as_str(_pick(props, "gem", "gdz", "gmdschl")) or "11000000"
        gmd_name = _as_str(_pick(props, "namgem", "bezirk", "gemeinde")) or "Berlin"
        lage = _as_str(_pick(props, "lagebeztxt", "lage"))
        tn = _as_str(_pick(props, "tntxt", "nutzung"))
        updated = _as_date(_pick(props, "beg", "aktualit", "stand"))
    elif mapper == SchemaMapperKind.HB_AX:
        raw_kennz = _as_str(_pick(props, "flurstueckskennzeichen", "flstkennz"))
        gmk_code = _as_str(_pick(props, "gemarkungsnummer", "gemaschl"))
        gmk_name = _as_str(_pick(props, "gemarkungsname", "gemarkung"))
        flur = _as_str(_pick(props, "flurnummer", "flur"))
        zae = _as_str(_pick(props, "zaehler", "flurstuecksnummer_zaehler"))
        nen = _as_str(_pick(props, "nenner", "flurstuecksnummer_nenner"))
        flaeche = _as_float(_pick(props, "amtlicheflaeche", "flaeche"))
        gmd_code = _as_str(_pick(props, "gemeindezugehoerigkeit_gemeinde", "gmdschl"))
        gmd_name = _as_str(_pick(props, "gemeindename", "gemeinde"))
        lage = _as_str(_pick(props, "lagebezeichnung", "lagebeztxt"))
        tn = _as_str(_pick(props, "nutzungsart", "tntxt"))
        updated = _as_date(_pick(props, "beginnt", "aktualit"))
    else:
        raise ValueError(f"Mapper {mapper!r} does not support layer flurstuecke")

    flstkennz = normalize_flstkennz(
        raw_kennz,
        land_code=land_code,
        gemarkung_code=gmk_code,
        flur_code=flur,
        zaehler=zae,
        nenner=nen,
    )
    _, parsed_gmk, parsed_flur, parsed_zae, parsed_nen = parse_flstkennz_parts(flstkennz)
    final_zae = zae or parsed_zae
    final_nen = nen if (nen is not None and nen.lstrip("0")) else parsed_nen
    oid = _source_oid(props, raw_hint, fallback_seed=flstkennz)

    return {
        "land_code": land_code,
        "flstkennz": flstkennz,
        "land_name": land_name,
        "gemarkung_code": parsed_gmk,
        "gemarkung_name": gmk_name,
        "flur_code": parsed_flur,
        "zaehler": final_zae,
        "nenner": final_nen,
        "flurstueck_label": format_flurstueck_label(final_zae, final_nen),
        "amtliche_flaeche": flaeche,
        "gemeinde_code": gmd_code,
        "gemeinde_name": gmd_name,
        "lagebezeichnung": lage,
        "nutzungsart_text": tn,
        "source_oid": oid,
        "source_updated_at": updated,
    }


def _map_gebaeude(
    mapper: SchemaMapperKind,
    props: dict[str, Any],
    *,
    land_code: str,
    raw_hint: str | None,
    geom_wkb: bytes | None = None,
) -> dict[str, Any]:
    oid = _source_oid(props, raw_hint, fallback_seed=f"{land_code}_geb", geom_wkb=geom_wkb)
    funktion = _as_str(
        _pick(
            props,
            "gebfkt",
            "gebaeudefunktion_name",
            "gebaeudefunktion",
            "funktion",
            "gfk__bez",
            "bezgfk",
            "gfk",
            "nutzart",
            "bauwerkfunktion",
        )
    )
    nutzung = _as_str(
        _pick(
            props,
            "nutztxt",
            "gebnutzbez",
            "nutzung",
            "bezeichnung",
            "gfk__bez",
            "bezgfk",
            "gebaeudefunktion_kuerzel",
            "nam",
            "name",
        )
    )
    geschosse = _as_int(
        _pick(
            props,
            "anzahlgeschosse",
            "anzahlderoberirdischengeschosse",
            "anzahlgs",
            "aog",
            "geschosse",
        )
    )
    gmd_code = _as_str(_pick(props, "gmdschl", "ags", "gemeindeschluessel", "gemeinde_id", "gem"))
    if gmd_code and gmd_code.isdigit() and len(gmd_code) == 7 and land_code.startswith("0"):
        gmd_code = gmd_code.zfill(8)
    gmd_name = _as_str(_pick(props, "gemeinde", "gemeindename", "gemeinde_name", "namgem"))
    lage = _as_str(_pick(props, "lagebeztxt", "lagebezeichnung", "strasse", "hnr"))
    updated = _as_date(_pick(props, "aktualit", "beginnt", "beginn", "beg", "stand", "aktualitaet"))
    if mapper == SchemaMapperKind.BY_OPENDATA and funktion is None:
        funktion = _as_str(_pick(props, "objart", "funktion_txt", "gfk_txt"))
    return {
        "land_code": land_code,
        "source_oid": oid,
        "gebaeude_funktion": funktion,
        "nutzung_text": nutzung,
        "geschosse": geschosse,
        "gemeinde_code": gmd_code,
        "gemeinde_name": gmd_name,
        "lagebezeichnung": lage,
        "source_updated_at": updated,
    }


def _map_nutzung(
    mapper: SchemaMapperKind,
    props: dict[str, Any],
    *,
    land_code: str,
    raw_hint: str | None,
) -> dict[str, Any]:
    oid = _source_oid(props, raw_hint, fallback_seed=f"{land_code}_nutz")
    gruppe = _as_str(
        _pick(
            props,
            "nutzartgrp",
            "bereich",
            "gruppe",
            "nutzungsartengruppe",
            "objart_grp",
            "unterart_typ",
            "art",
        )
    )
    nutzart = _as_str(
        _pick(
            props,
            "nutzart",
            "nutzungsart",
            "tn__bez",
            "tn",
            "objektname",
            "bezfkt",
            "bezveg",
            "bezagt",
            "bezhyd",
            "art",
            "funktion",
            "objart_txt",
            "tatsaechliche_nutzung",
        )
    )
    bez = _as_str(_pick(props, "bez", "bezeichnung", "unterart_name", "nutzbez", "info"))
    name = _as_str(_pick(props, "name", "nam", "eigenname"))
    updated = _as_date(_pick(props, "aktualit", "beginnt", "beginn", "beg", "stand"))
    if mapper == SchemaMapperKind.BY_OPENDATA and nutzart is None:
        nutzart = _as_str(_pick(props, "nutzart_txt", "tntxt"))
    return {
        "land_code": land_code,
        "source_oid": oid,
        "nutzungsart_gruppe": gruppe,
        "nutzungsart": nutzart,
        "bezeichnung": bez,
        "name": name,
        "source_updated_at": updated,
    }


def _map_katasterbezirke(
    mapper: SchemaMapperKind,
    props: dict[str, Any],
    *,
    land_code: str,
    raw_hint: str | None,
    feature_type: str | None,
) -> dict[str, Any]:
    ft_lower = (feature_type or "").lower()
    raw_typ = _as_str(_pick(props, "bezirk_typ", "typ", "art", "objart")) or ""
    bezirk_typ = "flur" if "flur" in ft_lower or "flur" in raw_typ.lower() else "gemarkung"

    schluessel = (
        _as_str(
            _pick(
                props,
                "schluessel",
                "flurschl" if bezirk_typ == "flur" else "gemaschl",
                "gemarkungsnummer",
                "gemarkung_id",
                "flurnummer",
                "gmk",
                "fln",
                "kennz",
                "name" if mapper == SchemaMapperKind.BE_ALKIS else "schluessel",
            )
        )
        or f"{land_code}0000"
    )
    name = _as_str(
        _pick(
            props,
            "namgmk",
            "gemarkungsname",
            "gemarkung_name",
            "gemarkung",
            "gmk_name",
            "name",
            "bezeichnung",
            "flur",
        )
    )
    gmd_code = _as_str(_pick(props, "gmdschl", "ags", "gemeindeschluessel", "gemeinde_id"))
    gmd_name = _as_str(_pick(props, "gemeinde", "gemeindename", "gemeinde_name", "namgem"))
    oid = _source_oid(props, raw_hint, fallback_seed=f"{land_code}_{bezirk_typ}_{schluessel}")
    updated = _as_date(_pick(props, "aktualit", "beginnt", "beginn", "beg", "stand"))
    if mapper == SchemaMapperKind.BY_OPENDATA and name is None:
        name = _as_str(_pick(props, "gmk_name", "gemarkung_txt"))
    return {
        "land_code": land_code,
        "bezirk_typ": bezirk_typ,
        "schluessel": schluessel,
        "name": name,
        "gemeinde_code": gmd_code,
        "gemeinde_name": gmd_name,
        "source_oid": oid,
        "source_updated_at": updated,
    }


def _map_verwaltungseinheiten(
    mapper: SchemaMapperKind,
    props: dict[str, Any],
    *,
    land_code: str,
    land_name: str,
    raw_hint: str | None,
    feature_type: str | None,
) -> dict[str, Any]:
    ft_lower = (feature_type or "").lower()
    raw_ebene = _as_str(_pick(props, "ebene", "art", "bez", "ade")) or ""
    if mapper == SchemaMapperKind.BKG_VG250:
        ade = _as_int(_pick(props, "ade"))
        if ade == 2 or "lan" in ft_lower:
            ebene = "land"
        elif ade == 3 or "rbz" in ft_lower:
            ebene = "regbez"
        elif ade == 4 or "krs" in ft_lower:
            ebene = "kreis"
        else:
            ebene = "gemeinde"
        schluessel = _as_str(_pick(props, "ags", "ars", "sn_l")) or land_code
        name = _as_str(_pick(props, "gen", "name")) or land_name
        updated = _as_date(_pick(props, "beginn", "stand"))
    else:
        if "land" in ft_lower or raw_ebene.lower() == "land":
            ebene = "land"
        elif "regbez" in ft_lower or "regierungsbezirk" in raw_ebene.lower():
            ebene = "regbez"
        elif "kreis" in ft_lower or "bezirk" in ft_lower or "kreis" in raw_ebene.lower():
            ebene = "kreis"
        else:
            ebene = "gemeinde"
        schluessel = (
            _as_str(
                _pick(
                    props,
                    "schluessel",
                    "gmdschl",
                    "ags",
                    "ars",
                    "gemeinde_id",
                    "kreisschl",
                    "kreis_id",
                    "landschl",
                    "gemeindeschluessel",
                    "name" if mapper == SchemaMapperKind.BE_ALKIS else "schluessel",
                )
            )
            or land_code
        )
        name = (
            _as_str(
                _pick(
                    props,
                    "namgem",
                    "gemeinde_name",
                    "gemeinde",
                    "kreis_name",
                    "kreis",
                    "land",
                    "gen",
                    "name",
                    "bezeichnung",
                )
            )
            or land_name
        )
        updated = _as_date(_pick(props, "aktualit", "beginnt", "beginn", "beg", "stand"))

    oid = _source_oid(props, raw_hint, fallback_seed=f"{land_code}_{ebene}_{schluessel}")
    return {
        "land_code": land_code,
        "ebene": ebene,
        "schluessel": schluessel,
        "name": name,
        "source_oid": oid,
        "source_updated_at": updated,
    }


def normalize_feature(
    raw: RawFeature,
    *,
    layer: LayerName,
    land_code: str,
    state_cfg: StateSourceConfig,
    mapper: SchemaMapperKind | None = None,
    enforce_state_bounds: bool = True,
    reference_boundary: Any | None = None,
    prepared_boundary: Any | None = None,
    auto_fix_axis: bool = False,
    ingested_at: datetime | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Normalize one upstream RawFeature into a canonical, Zero-PII EPSG:25832 dict."""
    assert_no_pii_payload(raw.properties)
    props = _lower_props(raw.properties)
    active_mapper = mapper or state_cfg.effective_mapper(layer)

    # Filter national BKG VG250 datasets fail-closed to the requested state before bounds checks
    if active_mapper == SchemaMapperKind.BKG_VG250:
        vg_code_raw = _as_str(_pick(props, "sn_l", "ags", "ars"))
        if not vg_code_raw or vg_code_raw[:2].zfill(2) != land_code:
            return None, False

    geom, was_repaired = normalize_geometry(
        raw.geometry,
        source_crs=raw.source_crs or state_cfg.native_crs,
        auto_fix_axis=auto_fix_axis,
    )
    if geom is None:
        return None, was_repaired

    if enforce_state_bounds and not check_within_state_bounds(
        geom,
        state_cfg.bbox_25832,
        reference_boundary=reference_boundary,
        prepared_boundary=prepared_boundary,
    ):
        raise AxisOrderError(
            f"Normalized geometry for state {land_code} ({state_cfg.iso_code}) "
            f"fell outside expected EPSG:25832 bounds {state_cfg.bbox_25832}: {geom.bounds}"
        )

    if layer == LayerName.FLURSTUECKE:
        record = _map_flurstuecke(
            active_mapper,
            props,
            land_code=land_code,
            land_name=state_cfg.name,
            raw_hint=raw.source_oid_hint,
        )
        record["label_pt"] = compute_label_point(geom)
    elif layer == LayerName.GEBAEUDE:
        record = _map_gebaeude(
            active_mapper,
            props,
            land_code=land_code,
            raw_hint=raw.source_oid_hint,
            geom_wkb=geom.wkb,
        )
    elif layer == LayerName.NUTZUNG:
        record = _map_nutzung(
            active_mapper, props, land_code=land_code, raw_hint=raw.source_oid_hint
        )
    elif layer == LayerName.KATASTERBEZIRKE:
        record = _map_katasterbezirke(
            active_mapper,
            props,
            land_code=land_code,
            raw_hint=raw.source_oid_hint,
            feature_type=raw.feature_type,
        )
        record["label_pt"] = compute_label_point(geom)
    elif layer == LayerName.VERWALTUNGSEINHEITEN:
        record = _map_verwaltungseinheiten(
            active_mapper,
            props,
            land_code=land_code,
            land_name=state_cfg.name,
            raw_hint=raw.source_oid_hint,
            feature_type=raw.feature_type,
        )
        record["label_pt"] = compute_label_point(geom)
    else:
        raise ValueError(f"Unsupported layer: {layer!r}")

    record["geom"] = geom
    record["ingested_at"] = ingested_at or datetime.now(UTC)
    return enforce_canonical_allowlist(layer, record), was_repaired


def normalize_batch(
    features: Iterable[RawFeature],
    *,
    layer: LayerName,
    land_code: str,
    state_cfg: StateSourceConfig,
    mapper: SchemaMapperKind | None = None,
    enforce_state_bounds: bool = True,
    reference_boundary: Any | None = None,
    prepared_boundary: Any | None = None,
    auto_fix_axis: bool = False,
) -> NormalizationResult:
    """Normalize an iterable of raw features and collect repair/skip telemetry."""
    result = NormalizationResult()
    now = datetime.now(UTC)
    effective_prepared = (
        prepared_boundary
        if prepared_boundary is not None
        else (
            prepare_buffered_boundary(reference_boundary)
            if (enforce_state_bounds and reference_boundary is not None)
            else None
        )
    )
    for raw in features:
        row, repaired = normalize_feature(
            raw,
            layer=layer,
            land_code=land_code,
            state_cfg=state_cfg,
            mapper=mapper,
            enforce_state_bounds=enforce_state_bounds,
            reference_boundary=reference_boundary,
            prepared_boundary=effective_prepared,
            auto_fix_axis=auto_fix_axis,
            ingested_at=now,
        )
        if repaired:
            result.rows_invalid_fixed += 1
        if row is None:
            result.rows_skipped_empty += 1
        else:
            result.rows.append(row)
    return result
