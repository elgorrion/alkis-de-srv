"""Offline unit tests for Zero-PII gate, flstkennz, CRS/axis guard, and geometry repair."""

from __future__ import annotations

from pathlib import Path

import pytest
from shapely.geometry import Polygon, box

from alkis_de_srv.config import load_sources_registry
from alkis_de_srv.models import LayerName, RawFeature
from alkis_de_srv.normalize import (
    AxisOrderError,
    PIIViolationError,
    assert_no_pii_columns,
    enforce_canonical_allowlist,
    format_flurstueck_label,
    normalize_feature,
    normalize_flstkennz,
    normalize_geometry,
    parse_flstkennz_parts,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "bad_col",
    [
        "eigentuemer",
        "Eigentümer",
        "EigentuemerName",
        "owner_address",
        "grundbuchblatt",
        "buchungsstelle_id",
        "namensnummer",
        "vorname",
        "nachname",
        "anschrift",
    ],
)
def test_zero_pii_gate_rejects_owner_columns(bad_col: str) -> None:
    with pytest.raises(PIIViolationError):
        assert_no_pii_columns(["flstkennz", "flaeche", bad_col])


def test_zero_pii_gate_rejects_nested_owner_and_non_scalar_values() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    poly = box(360000.0, 5650000.0, 360050.0, 5650050.0)

    # Nested owner dict inside a benign-named field must fail closed
    raw_nested = RawFeature(
        properties={
            "flstkennz": "051234001000010000__",
            "gemarkung": {"owner": "TEST_MARKER"},
            "oid": "DENW_NESTED",
        },
        geometry=poly,
        source_crs="EPSG:25832",
    )
    with pytest.raises(PIIViolationError):
        normalize_feature(raw_nested, layer=LayerName.FLURSTUECKE, land_code="05", state_cfg=nw_cfg)

    # Even a non-PII nested dict must never be silently stringified into a scalar text column
    raw_dict = RawFeature(
        properties={
            "flstkennz": "051234001000010000__",
            "gemarkung": {"nested_code": "123"},
            "oid": "DENW_DICT",
        },
        geometry=poly,
        source_crs="EPSG:25832",
    )
    with pytest.raises(PIIViolationError):
        normalize_feature(raw_dict, layer=LayerName.FLURSTUECKE, land_code="05", state_cfg=nw_cfg)


def test_bkg_vg250_mapper_filters_out_other_states() -> None:
    from alkis_de_srv.models import SchemaMapperKind

    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    st_cfg = registry.states["15"]
    bavaria_feat = RawFeature(
        properties={"sn_l": "09", "ags": "09162000", "ade": 4, "gen": "München"},
        geometry=box(690000.0, 5335000.0, 691000.0, 5336000.0),
        source_crs="EPSG:25832",
        feature_type="vg250_krs",
    )
    row, _ = normalize_feature(
        bavaria_feat,
        layer=LayerName.VERWALTUNGSEINHEITEN,
        land_code="15",
        state_cfg=st_cfg,
        mapper=SchemaMapperKind.BKG_VG250,
    )
    assert row is None


def test_canonical_allowlist_rejects_extra_columns() -> None:
    with pytest.raises(PIIViolationError):
        enforce_canonical_allowlist(
            LayerName.GEBAEUDE,
            {"land_code": "05", "source_oid": "1", "unexpected_secret": "x"},
        )


def test_flstkennz_validation_synthesis_and_label() -> None:
    assert normalize_flstkennz("051234001000120003__", land_code="05") == "051234001000120003__"
    assert normalize_flstkennz("051234001000120000", land_code="05") == "051234001000120000__"
    synth = normalize_flstkennz(
        None,
        land_code="11",
        gemarkung_code="110001",
        flur_code="2",
        zaehler="45",
        nenner="7",
    )
    assert synth == "110001002000450007__"
    assert parse_flstkennz_parts(synth) == ("11", "110001", "002", "45", "7")
    assert format_flurstueck_label("00045", "0007") == "45/7"
    assert format_flurstueck_label("00045", "0000") == "45"
    assert format_flurstueck_label("45", None) == "45"


def test_reproject_25833_to_25832_preserves_official_area() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    be_cfg = registry.states["11"]
    # Berlin Mitte in EPSG:25833 (approx E=391000, N=5819000) -> ~E=799000, N=5828000 in 25832
    poly_25833 = box(391000.0, 5819000.0, 391040.0, 5819025.0)
    raw = RawFeature(
        properties={
            "gmk": "110001",
            "namgmk": "Mitte",
            "fln": "019",
            "zae": "123",
            "nen": "4",
            "afl": 1000.0,
            "oid": "DEBE00001",
            "beg": "2026-01-15",
        },
        geometry=poly_25833,
        source_crs="EPSG:25833",
    )
    row, repaired = normalize_feature(
        raw, layer=LayerName.FLURSTUECKE, land_code="11", state_cfg=be_cfg
    )
    assert row is not None
    assert not repaired
    assert row["flstkennz"] == "110001019001230004__"
    assert row["flurstueck_label"] == "123/4"
    # Official area must remain exact 1000.0 m^2 despite 25833->25832 projection scale distortion
    assert row["amtliche_flaeche"] == 1000.0
    minx, miny, maxx, maxy = row["geom"].bounds
    assert 770_000 < minx < maxx < 830_000
    assert 5_805_000 < miny < maxy < 5_855_000
    assert row["geom"].contains(row["label_pt"])


def test_axis_inversion_raises_axis_order_error() -> None:
    swapped = box(5_650_000.0, 360_000.0, 5_650_050.0, 360_050.0)
    with pytest.raises(AxisOrderError):
        normalize_geometry(swapped, source_crs="EPSG:25832", auto_fix_axis=False)

    fixed, _ = normalize_geometry(swapped, source_crs="EPSG:25832", auto_fix_axis=True)
    assert fixed is not None
    assert fixed.bounds == (360_000.0, 5_650_000.0, 360_050.0, 5_650_050.0)


def test_self_intersecting_bowtie_polygon_is_repaired() -> None:
    bowtie = Polygon([(360000, 5650000), (360050, 5650050), (360050, 5650000), (360000, 5650050)])
    assert not bowtie.is_valid
    fixed, was_repaired = normalize_geometry(bowtie, source_crs="EPSG:25832")
    assert was_repaired is True
    assert fixed is not None
    assert fixed.is_valid
    assert fixed.area > 0


def test_zero_pii_rejects_decomposed_umlaut_dotted_key_non_scalar_and_structured_id() -> None:
    import json

    from alkis_de_srv.adapters.wfs import parse_wfs_response

    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    poly = box(360000, 5650000, 360050, 5650050)

    # NFD decomposed Unicode "Eigentu\u0308mer"
    with pytest.raises(PIIViolationError):
        normalize_feature(
            RawFeature(
                properties={"oid": {"Eigentu\u0308mer": "X"}, "flstkennz": "051234001000010000__"},
                geometry=poly,
                source_crs="EPSG:25832",
            ),
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
        )

    # Dotted literal key inside oid dict
    with pytest.raises(PIIViolationError):
        normalize_feature(
            RawFeature(
                properties={"oid": {"owner.name": "MARK"}, "flstkennz": "051234001000010000__"},
                geometry=poly,
                source_crs="EPSG:25832",
            ),
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
        )

    # Non-scalar list-valued area
    with pytest.raises(PIIViolationError):
        normalize_feature(
            RawFeature(
                properties={"flaeche": [123.0], "flstkennz": "051234001000010000__"},
                geometry=poly,
                source_crs="EPSG:25832",
            ),
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
        )

    # Structured GeoJSON feature id={"owner": "MARK"} rejected at parser level
    payload = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": {"owner": "MARK"},
                    "properties": {"flstkennz": "051234001000010000__"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [
                                [360000, 5650000],
                                [360020, 5650000],
                                [360020, 5650020],
                                [360000, 5650020],
                                [360000, 5650000],
                            ]
                        ],
                    },
                }
            ],
        }
    ).encode("utf-8")
    with pytest.raises(PIIViolationError):
        parse_wfs_response(payload, default_crs="EPSG:25832", content_type="application/geo+json")
