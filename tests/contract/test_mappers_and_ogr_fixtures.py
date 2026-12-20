"""Offline contract tests covering all 6+1 schema mappers, all 5 layers, and real OGR fixtures."""

from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

import numpy as np
import pyogrio
import pytest
from shapely import to_wkb
from shapely.geometry import box

from alkis_de_srv.adapters import LocalOgrAdapter
from alkis_de_srv.config import LayerSourceConfig, load_sources_registry
from alkis_de_srv.models import (
    AdapterKind,
    CapabilityClass,
    LayerName,
    RawFeature,
    SchemaMapperKind,
)
from alkis_de_srv.normalize import CANONICAL_COLUMNS, normalize_batch, normalize_feature

pytestmark = pytest.mark.contract


@pytest.mark.parametrize(
    ("land_code", "mapper", "crs", "coords", "props", "expected_label"),
    [
        (
            "05",
            SchemaMapperKind.AVE,
            "EPSG:25832",
            (360000, 5650000, 360030, 5650040),
            {
                "flstkennz": "051234002000120003__",
                "gemaschl": "051234",
                "gemarkung": "Köln",
                "flur": "2",
                "flstnrzae": "12",
                "flstnrnen": "3",
                "flaeche": 1200.0,
                "gmdschl": "05315000",
                "gemeinde": "Köln",
                "oid": "DENW001",
                "aktualit": "2026-06-01",
            },
            "12/3",
        ),
        (
            "08",
            SchemaMapperKind.BW_NORA,
            "EPSG:25832",
            (510000, 5400000, 510025, 5400025),
            {
                "flurstueckskennzeichen": "082345000000440000__",
                "gemarkungsnummer": "082345",
                "gemarkungsname": "Stuttgart",
                "zaehler": "44",
                "amtlicheflaeche": 625.0,
                "gemeindename": "Stuttgart",
                "oid": "DEBW001",
            },
            "44",
        ),
        (
            "11",
            SchemaMapperKind.BE_ALKIS,
            "EPSG:25833",
            (391000, 5819000, 391020, 5819030),
            {
                "gmk": "110001",
                "namgmk": "Mitte",
                "fln": "019",
                "zae": "77",
                "nen": "2",
                "afl": 600.0,
                "gml_id": "DEBE001",
            },
            "77/2",
        ),
        (
            "04",
            SchemaMapperKind.HB_AX,
            "EPSG:25832",
            (485000, 5880000, 485020, 5880020),
            {
                "flurstueckskennzeichen": "040100001000050001__",
                "gemarkungsname": "Bremen",
                "zaehler": "5",
                "nenner": "1",
                "amtlicheflaeche": 400.0,
                "gml_id": "DEHB001",
            },
            "5/1",
        ),
        (
            "10",
            SchemaMapperKind.SL_ARCGIS,
            "EPSG:25832",
            (350000, 5460000, 350020, 5460020),
            {
                "flstkennz": "100123003000990000__",
                "gemarkung": "Saarbrücken",
                "flstnrzae": "99",
                "flaeche": 400.0,
                "OBJECTID": 1001,
            },
            "99",
        ),
    ],
)
def test_all_parcel_mappers_produce_canonical_schema(
    land_code: str,
    mapper: SchemaMapperKind,
    crs: str,
    coords: tuple[float, float, float, float],
    props: dict[str, Any],
    expected_label: str,
) -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    st_cfg = registry.states[land_code]
    raw = RawFeature(properties=props, geometry=box(*coords), source_crs=crs)
    row, repaired = normalize_feature(
        raw, layer=LayerName.FLURSTUECKE, land_code=land_code, state_cfg=st_cfg, mapper=mapper
    )
    assert row is not None
    assert not repaired
    assert set(row.keys()) == CANONICAL_COLUMNS[LayerName.FLURSTUECKE]
    assert row["land_code"] == land_code
    assert row["flurstueck_label"] == expected_label
    assert row["geom"].is_valid
    assert row["geom"].contains(row["label_pt"])


def test_bavaria_open_vectors_and_bkg_vg250_all_4_non_parcel_layers() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    by_cfg = registry.states["09"]
    munich_box = box(690000, 5335000, 690030, 5335030)

    # 1. Bavaria gebaeude (Hausumringe)
    geb, _ = normalize_feature(
        RawFeature(
            properties={"objid": "DEBY_H1", "objart": "Wohnhaus", "aog": 3, "gemeinde": "München"},
            geometry=munich_box,
            source_crs="EPSG:25832",
        ),
        layer=LayerName.GEBAEUDE,
        land_code="09",
        state_cfg=by_cfg,
    )
    assert geb is not None
    assert set(geb.keys()) == CANONICAL_COLUMNS[LayerName.GEBAEUDE]
    assert geb["gebaeude_funktion"] == "Wohnhaus"
    assert geb["geschosse"] == 3

    # 2. Bavaria nutzung (Nutzung_kreis.gpkg)
    nutz, _ = normalize_feature(
        RawFeature(
            properties={"oid": "DEBY_N1", "nutzart_txt": "Wohnbaufläche", "bereich": "Siedlung"},
            geometry=munich_box,
            source_crs="EPSG:25832",
        ),
        layer=LayerName.NUTZUNG,
        land_code="09",
        state_cfg=by_cfg,
    )
    assert nutz is not None
    assert set(nutz.keys()) == CANONICAL_COLUMNS[LayerName.NUTZUNG]
    assert nutz["nutzungsart"] == "Wohnbaufläche"

    # 3. Bavaria katasterbezirke
    kat, _ = normalize_feature(
        RawFeature(
            properties={"oid": "DEBY_K1", "gemaschl": "091620", "gmk_name": "München Sektion I"},
            geometry=munich_box,
            source_crs="EPSG:25832",
            feature_type="gemarkung",
        ),
        layer=LayerName.KATASTERBEZIRKE,
        land_code="09",
        state_cfg=by_cfg,
    )
    assert kat is not None
    assert set(kat.keys()) == CANONICAL_COLUMNS[LayerName.KATASTERBEZIRKE]
    assert kat["bezirk_typ"] == "gemarkung"
    assert kat["name"] == "München Sektion I"

    # 4. BKG VG250 verwaltungseinheiten
    verw, _ = normalize_feature(
        RawFeature(
            properties={"objid": "VG250_09", "ade": 2, "ags": "09", "gen": "Bayern"},
            geometry=munich_box,
            source_crs="EPSG:25832",
            feature_type="vg250_lan",
        ),
        layer=LayerName.VERWALTUNGSEINHEITEN,
        land_code="09",
        state_cfg=by_cfg,
        mapper=SchemaMapperKind.BKG_VG250,
    )
    assert verw is not None
    assert set(verw.keys()) == CANONICAL_COLUMNS[LayerName.VERWALTUNGSEINHEITEN]
    assert verw["ebene"] == "land"
    assert verw["name"] == "Bayern"


def test_local_ogr_adapter_reads_real_gpkg_and_zipped_gpkg(tmp_path: Path) -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]

    gpkg_path = tmp_path / "synthetic_nw.gpkg"
    geom = box(360000, 5650000, 360050, 5650050)
    pyogrio.raw.write(
        str(gpkg_path),
        layer="flurstueck",
        driver="GPKG",
        geometry=np.array([to_wkb(geom)], dtype=object),
        field_data=[
            np.array(["051234001000070000__"], dtype=object),
            np.array(["7"], dtype=object),
            np.array([2500.0], dtype=np.float64),
            np.array(["DENW_GPKG_1"], dtype=object),
        ],
        fields=["flstkennz", "flstnrzae", "flaeche", "oid"],
        geometry_type="Polygon",
        crs="EPSG:25832",
    )

    zip_path = tmp_path / "synthetic_nw.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(gpkg_path, arcname="synthetic_nw.gpkg")

    lcfg = LayerSourceConfig(
        capability=CapabilityClass.LICENSED_VECTOR_CONFIGURED,
        adapter=AdapterKind.LOCAL_OGR,
        url=str(zip_path),
    )
    adapter = LocalOgrAdapter()
    raw_feats = list(
        adapter.iter_features(
            land_code="05", layer=LayerName.FLURSTUECKE, state_cfg=nw_cfg, layer_cfg=lcfg
        )
    )
    res = normalize_batch(raw_feats, layer=LayerName.FLURSTUECKE, land_code="05", state_cfg=nw_cfg)
    assert len(res.rows) == 1
    assert res.rows[0]["flstkennz"] == "051234001000070000__"
    assert res.rows[0]["amtliche_flaeche"] == 2500.0


def test_real_live_payload_regressions_by_hausumringe_be_gemarkung_bw_nora() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)

    # 1. Bavaria Hausumringe Shapefile has only integer 'ags' and no OID column
    by_cfg = registry.states["09"]
    b1, _ = normalize_feature(
        RawFeature(
            properties={"ags": 9474144},
            geometry=box(690000, 5335000, 690010, 5335010),
            source_crs="EPSG:25832",
        ),
        layer=LayerName.GEBAEUDE,
        land_code="09",
        state_cfg=by_cfg,
    )
    b2, _ = normalize_feature(
        RawFeature(
            properties={"ags": 9474144},
            geometry=box(690020, 5335000, 690030, 5335010),
            source_crs="EPSG:25832",
        ),
        layer=LayerName.GEBAEUDE,
        land_code="09",
        state_cfg=by_cfg,
    )
    assert b1 is not None and b2 is not None
    assert b1["source_oid"] != b2["source_oid"]
    assert b1["gemeinde_code"] == "09474144"

    # 2. Berlin alkis:gemarkung puts code in 'name' and human name in 'namgmk'
    be_cfg = registry.states["11"]
    gmk, _ = normalize_feature(
        RawFeature(
            properties={"name": "110001", "namgmk": "Mitte", "gmk": "0001", "lan": "11"},
            geometry=box(391000, 5819000, 391100, 5819100),
            source_crs="EPSG:25833",
            feature_type="alkis:gemarkung",
        ),
        layer=LayerName.KATASTERBEZIRKE,
        land_code="11",
        state_cfg=be_cfg,
    )
    assert gmk is not None
    assert gmk["name"] == "Mitte"
    assert gmk["schluessel"] == "0001"

    # 3. BW nora:v_al_gebaeude and nora:v_al_tatsaechliche_nutzung real live fields
    bw_cfg = registry.states["08"]
    bw_geb, _ = normalize_feature(
        RawFeature(
            properties={
                "gml_id": "DEBWL001",
                "gebaeudefunktion_name": "Wohnhaus",
                "gebaeudefunktion_kuerzel": "Whs",
            },
            geometry=box(510000, 5400000, 510020, 5400020),
            source_crs="EPSG:25832",
        ),
        layer=LayerName.GEBAEUDE,
        land_code="08",
        state_cfg=bw_cfg,
    )
    assert bw_geb is not None
    assert bw_geb["gebaeude_funktion"] == "Wohnhaus"
    assert bw_geb["nutzung_text"] == "Whs"

    bw_tn, _ = normalize_feature(
        RawFeature(
            properties={
                "gml_id": "DEBWL002",
                "objektname": "Weg",
                "unterart_typ": "FKT (Funktion)",
                "unterart_name": "Weg",
            },
            geometry=box(510000, 5400000, 510020, 5400020),
            source_crs="EPSG:25832",
        ),
        layer=LayerName.NUTZUNG,
        land_code="08",
        state_cfg=bw_cfg,
    )
    assert bw_tn is not None
    assert bw_tn["nutzungsart"] == "Weg"
    assert bw_tn["nutzungsart_gruppe"] == "FKT (Funktion)"
