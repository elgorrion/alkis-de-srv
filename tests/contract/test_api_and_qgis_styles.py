"""Offline contract tests for FastAPI /v1/*, lite bbox-guard, MapLibre JSON, and QGIS .qlr/.qml."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from alkis_de_srv.api import create_app
from alkis_de_srv.config import AppSettings, load_sources_registry
from alkis_de_srv.models import DeploymentProfile

pytestmark = pytest.mark.contract


def test_central_qgis_qlr_style_and_qml_xml_are_valid() -> None:
    settings = AppSettings(
        alkis_profile=DeploymentProfile.CENTRAL,
        public_base_url="https://alkis.example.org/cadastre",
        styles_dir=Path("styles"),
    )
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    client = TestClient(create_app(settings=settings, registry=registry))

    # 1. QLR in central profile must expose MVT, OAPIF (ETRS89), and Bavaria raster in EPSG:25832
    qlr_resp = client.get("/v1/qgis/alkis-de.qlr")
    assert qlr_resp.status_code == 200
    assert qlr_resp.headers["x-alkis-geodetic-datum"] == "ETRS89"
    root = ET.fromstring(qlr_resp.content)
    assert root.tag == "qlr"
    tree_ids = {el.attrib["id"] for el in root.findall(".//layer-tree-layer")}
    map_ids = {el.text for el in root.findall(".//maplayers/maplayer/id") if el.text}
    assert tree_ids == map_ids and len(tree_ids) == 4
    qlr_text = qlr_resp.text
    assert "https://alkis.example.org/cadastre/tiles/mvt_alkis/" in qlr_text
    assert "https://alkis.example.org/cadastre/ogc" in qlr_text
    assert "srsname='EPSG:25832'" in qlr_text
    assert "tileMatrixSet=utm32n" in qlr_text
    assert "https://alkis.example.org/cadastre/raster/wmts/1.0.0/WMTSCapabilities.xml" in qlr_text

    # 1b. Eastern Germany QLR (?crs=EPSG:25833) binds OAPIF directly to EPSG:25833
    qlr_33 = client.get("/v1/qgis/alkis-de.qlr?crs=EPSG:25833")
    assert qlr_33.status_code == 200
    assert ET.fromstring(qlr_33.content).tag == "qlr"
    assert "srsname='EPSG:25833'" in qlr_33.text

    # 1c. Reject WGS84 / Web Mercator on geodetic QLR endpoint to prevent datum-drift misuse
    for bad_crs in ("EPSG:4326", "EPSG:3857", "CRS84"):
        bad_resp = client.get(f"/v1/qgis/alkis-de.qlr?crs={bad_crs}")
        assert bad_resp.status_code == 400
        assert "ETRS89" in bad_resp.json()["detail"]

    # 2. MapLibre GL style JSON must substitute base URL and define all 7 layers
    style_resp = client.get("/v1/styles/alkis-cadastre.style.json")
    assert style_resp.status_code == 200
    style = style_resp.json()
    assert style["version"] == 8
    assert style["sources"]["alkis"]["tiles"] == [
        "https://alkis.example.org/cadastre/tiles/mvt_alkis/{z}/{x}/{y}"
    ]
    source_layers = {layer["source-layer"] for layer in style["layers"]}
    assert {
        "flurstuecke",
        "flurstuecke_labels",
        "gebaeude",
        "nutzung",
        "katasterbezirke",
        "verwaltungseinheiten",
        "coverage_status",
    }.issubset(source_layers)

    # 3. QML files parse as valid XML
    for name in ("flurstuecke", "coverage_status"):
        qml_resp = client.get(f"/v1/styles/{name}.qml")
        assert qml_resp.status_code == 200
        qml_root = ET.fromstring(qml_resp.content)
        assert qml_root.tag == "qgis"


def test_lite_profile_qlr_coverage_attributions_and_live_bbox_guard() -> None:
    def mock_wfs(_request: httpx.Request) -> httpx.Response:
        body = json.dumps(
            {
                "type": "FeatureCollection",
                "numberReturned": 1,
                "features": [
                    {
                        "type": "Feature",
                        "id": "DENW_LIVE_1",
                        "properties": {
                            "flstkennz": "051234001000010000__",
                            "flstnrzae": "1",
                            "flaeche": 500.0,
                            "oid": "DENW_LIVE_1",
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [360000, 5650000],
                                    [360025, 5650000],
                                    [360025, 5650020],
                                    [360000, 5650020],
                                    [360000, 5650000],
                                ]
                            ],
                        },
                    }
                ],
            }
        )
        return httpx.Response(200, text=body, headers={"content-type": "application/geo+json"})

    settings = AppSettings(
        alkis_profile=DeploymentProfile.LITE,
        public_base_url="http://localhost:8080",
        styles_dir=Path("styles"),
        live_proxy_max_bbox_km2=25.0,
    )
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    client = TestClient(
        create_app(
            settings=settings,
            registry=registry,
            live_transport=httpx.MockTransport(mock_wfs),
        )
    )

    # QLR in lite profile MUST NOT emit broken /tiles or /ogc URLs and tree IDs == maplayer IDs
    qlr = client.get("/v1/qgis/alkis-de.qlr")
    assert qlr.status_code == 200
    lite_root = ET.fromstring(qlr.content)
    lite_tree_ids = {el.attrib["id"] for el in lite_root.findall(".//layer-tree-layer")}
    lite_map_ids = {el.text for el in lite_root.findall(".//maplayers/maplayer/id") if el.text}
    assert lite_tree_ids == lite_map_ids == {"alkis_by_parzellarkarte_wmts"}
    assert "/tiles/" not in qlr.text
    assert "/ogc" not in qlr.text
    assert "/raster/wmts/1.0.0/WMTSCapabilities.xml" in qlr.text

    # Coverage matrix reports honest Bavaria raster fallback and live_upstream mode
    cov = client.get("/v1/coverage").json()
    assert cov["profile"] == "lite"
    assert len(cov["states"]) == 16
    by_state = next(s for s in cov["states"] if s["land_code"] == "09")
    assert by_state["layers"]["flurstuecke"]["capability_class"] == "open_raster_no_numbers"
    assert by_state["layers"]["flurstuecke"]["source_mode"] == "raster_proxy"
    assert by_state["layers"]["gebaeude"]["capability_class"] == "open_vector_full"

    # Attributions for a Bavaria bbox returns Bavaria CC BY 4.0 notice
    attr = client.get("/v1/attributions?bbox=690000,5335000,691000,5336000").json()
    codes = [a["land_code"] for a in attr["attributions"]]
    assert "09" in codes
    assert "Bayerische Vermessungsverwaltung" in attr["combined_notice"]

    # Oversized bbox (> 25 km^2) is rejected with HTTP 400 (even for Bavaria raster-only state 09!)
    too_big = client.get(
        "/v1/live/features/flurstuecke?bbox=350000,5640000,370000,5660000&land_code=05"
    )
    assert too_big.status_code == 400
    assert "exceeds live proxy cap" in too_big.json()["detail"]

    too_big_by = client.get(
        "/v1/live/features/flurstuecke?bbox=680000,5330000,690000,5340000&land_code=09"
    )
    assert too_big_by.status_code == 400
    assert "exceeds live proxy cap" in too_big_by.json()["detail"]

    # Bounded small bbox succeeds and tags source_mode=live_upstream
    ok_resp = client.get(
        "/v1/live/features/flurstuecke?bbox=360000,5650000,360500,5650500&land_code=05"
    )
    assert ok_resp.status_code == 200
    assert ok_resp.headers["x-alkis-source-mode"] == "live_upstream"
    fc = ok_resp.json()
    assert fc["source_mode"] == "live_upstream"
    assert fc["numberReturned"] == 1
    assert fc["features"][0]["properties"]["flstkennz"] == "051234001000010000__"


def test_live_proxy_blocks_nested_owner_payload_with_502() -> None:
    def pii_wfs(_request: httpx.Request) -> httpx.Response:
        body = json.dumps(
            {
                "type": "FeatureCollection",
                "numberReturned": 1,
                "features": [
                    {
                        "type": "Feature",
                        "id": "DENW_PII_1",
                        "properties": {
                            "flstkennz": "051234001000010000__",
                            "gemarkung": {"owner": "TEST_MARKER"},
                            "oid": "DENW_PII_1",
                        },
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [360000, 5650000],
                                    [360025, 5650000],
                                    [360025, 5650020],
                                    [360000, 5650020],
                                    [360000, 5650000],
                                ]
                            ],
                        },
                    }
                ],
            }
        )
        return httpx.Response(200, text=body, headers={"content-type": "application/geo+json"})

    settings = AppSettings(alkis_profile=DeploymentProfile.LITE, styles_dir=Path("styles"))
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    client = TestClient(
        create_app(
            settings=settings,
            registry=registry,
            live_transport=httpx.MockTransport(pii_wfs),
        )
    )
    resp = client.get(
        "/v1/live/features/flurstuecke?bbox=360000,5650000,360500,5650500&land_code=05"
    )
    assert resp.status_code == 502
    assert "TEST_MARKER" not in resp.text
    assert "Zero-PII" in resp.json()["detail"]

    # Structured feature id and secret key names must never leak into HTTP 502 error body
    for feature_override in (
        {"id": {"owner": "SECRET_ID_MARK"}, "properties": {"flstkennz": "051234001000010000__"}},
        {
            "id": "DENW_KEY_1",
            "properties": {"flstkennz": "051234001000010000__", "owner_SECRET_KEY": "VAL"},
        },
        {
            "id": "DENW_OID_1",
            "properties": {
                "flstkennz": "051234001000010000__",
                "oid": {"owner.name": "SECRET_OID_MARK"},
            },
        },
    ):
        payload = json.dumps(
            {
                "type": "FeatureCollection",
                "numberReturned": 1,
                "features": [
                    {
                        "type": "Feature",
                        **feature_override,
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [360000, 5650000],
                                    [360025, 5650000],
                                    [360025, 5650020],
                                    [360000, 5650020],
                                    [360000, 5650000],
                                ]
                            ],
                        },
                    }
                ],
            }
        )
        c2 = TestClient(
            create_app(
                settings=settings,
                registry=registry,
                live_transport=httpx.MockTransport(
                    lambda _r, b=payload: httpx.Response(
                        200, text=b, headers={"content-type": "application/geo+json"}
                    )
                ),
            )
        )
        r2 = c2.get("/v1/live/features/flurstuecke?bbox=360000,5650000,360500,5650500&land_code=05")
        assert r2.status_code == 502
        for secret in ("SECRET_ID_MARK", "owner_SECRET_KEY", "SECRET_OID_MARK"):
            assert secret not in r2.text

    # Invalid CRS or swapped axis order in bbox returns HTTP 400 (never HTTP 500)
    bad_crs = client.get("/v1/attributions?bbox=360000,5650000,360500,5650500&crs=EPSG:9999999")
    assert bad_crs.status_code == 400
    swapped_bbox = client.get("/v1/attributions?bbox=5650000,360000,5650500,360500&crs=EPSG:25833")
    assert swapped_bbox.status_code == 400
