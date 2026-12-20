"""End-to-end Docker Compose integration tests (PostGIS swap isolation, MVT, OAPIF CRS, WMTS)."""

from __future__ import annotations

import math
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import mapbox_vector_tile
import psycopg
import pytest
from pyproj import Transformer
from shapely.geometry import box

from alkis_de_srv.config import load_sources_registry
from alkis_de_srv.ingest.swap import ingest_rows_into_partition, seed_metadata_from_registry
from alkis_de_srv.models import LayerName, RawFeature
from alkis_de_srv.normalize import normalize_batch

pytestmark = pytest.mark.integration

GATEWAY_URL = os.environ.get("ALKIS_TEST_GATEWAY_URL", "http://localhost:18080")
DB_URL = os.environ.get(
    "ALKIS_TEST_DB_URL", "postgresql://alkis:alkis_change_me@localhost:15432/alkis"
)


def _xyz_for_25832_point(easting: float, northing: float, zoom: int) -> tuple[int, int]:
    tr = Transformer.from_crs("EPSG:25832", "EPSG:4326", always_xy=True)
    lon, lat = tr.transform(easting, northing)
    lat_rad = math.radians(lat)
    n = 2**zoom
    xtile = int((lon + 180.0) / 360.0 * n)
    ytile = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return xtile, ytile


def test_full_central_stack_swap_isolation_mvt_oapif_and_bavaria_wmts() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)

    with psycopg.connect(DB_URL) as conn:
        seed_metadata_from_registry(
            conn, states=registry.states, license_urls=registry.license_urls
        )

        # 1. Seed a cross-border EPSG:25832 (NI 03) + EPSG:25833 (BB 12) fixture pair near Elbe
        ni_raw = [
            RawFeature(
                properties={
                    "flstkennz": "031234001000010000__",
                    "gemarkung": "Dannenberg",
                    "flstnrzae": "1",
                    "flaeche": 2500.0,
                    "oid": "DENI_INT_1",
                },
                geometry=box(645000.0, 5885000.0, 645050.0, 5885050.0),
                source_crs="EPSG:25832",
            )
        ]
        ni_norm = normalize_batch(
            ni_raw, layer=LayerName.FLURSTUECKE, land_code="03", state_cfg=registry.states["03"]
        )
        res_ni = ingest_rows_into_partition(
            conn,
            rows=ni_norm.rows,
            land_code="03",
            layer=LayerName.FLURSTUECKE,
            state_cfg=registry.states["03"],
            layer_cfg=registry.states["03"].layers[LayerName.FLURSTUECKE],
        )
        assert res_ni.status == "ok" and res_ni.rows_staged == 1

        # 2. Intentional failure BEFORE swap on state 03 MUST preserve the live partition untouched!
        with pytest.raises(RuntimeError, match="Intentional pre-swap failure"):
            ingest_rows_into_partition(
                conn,
                rows=ni_norm.rows,
                land_code="03",
                layer=LayerName.FLURSTUECKE,
                state_cfg=registry.states["03"],
                layer_cfg=registry.states["03"].layers[LayerName.FLURSTUECKE],
                force_fail_before_swap=True,
            )

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.flurstuecke WHERE land_code = '03'")
            row = cur.fetchone()
            assert row is not None and row[0] == 1
            cur.execute(
                "SELECT last_status, last_success_at IS NOT NULL "
                "FROM meta.state_layer_status WHERE land_code='03' AND layer_name='flurstuecke'"
            )
            st_row = cur.fetchone()
            assert st_row == ("failed", True)

        # 3. Also load an adjacent EPSG:25833 Brandenburg parcel right across the border
        tr_to_33 = Transformer.from_crs("EPSG:25832", "EPSG:25833", always_xy=True)
        bx0, by0 = tr_to_33.transform(645055.0, 5885000.0)
        bx1, by1 = tr_to_33.transform(645105.0, 5885050.0)
        bb_raw = [
            RawFeature(
                properties={
                    "flstkennz": "121234001000020000__",
                    "gemarkung": "Lenzen",
                    "flstnrzae": "2",
                    "flaeche": 2500.0,
                    "oid": "DEBB_INT_1",
                },
                geometry=box(min(bx0, bx1), min(by0, by1), max(bx0, bx1), max(by0, by1)),
                source_crs="EPSG:25833",
            )
        ]
        bb_norm = normalize_batch(
            bb_raw, layer=LayerName.FLURSTUECKE, land_code="12", state_cfg=registry.states["12"]
        )
        res_bb = ingest_rows_into_partition(
            conn,
            rows=bb_norm.rows,
            land_code="12",
            layer=LayerName.FLURSTUECKE,
            state_cfg=registry.states["12"],
            layer_cfg=registry.states["12"].layers[LayerName.FLURSTUECKE],
        )
        assert res_bb.status == "ok" and res_bb.rows_staged == 1

    with httpx.Client(base_url=GATEWAY_URL, timeout=15.0) as client:
        # 4. Verify MVT protobuf tile at the 25832+25833 border contains BOTH NI ('03') & BB ('12')
        tx, ty = _xyz_for_25832_point(645052.0, 5885025.0, zoom=15)
        mvt_resp = client.get(f"/tiles/mvt_alkis/15/{tx}/{ty}")
        assert mvt_resp.status_code == 200
        decoded = mapbox_vector_tile.decode(mvt_resp.content)
        assert "flurstuecke" in decoded
        assert "flurstuecke_labels" in decoded
        codes_in_tile = {f["properties"]["land_code"] for f in decoded["flurstuecke"]["features"]}
        assert {"03", "12"}.issubset(codes_in_tile)

        # 5. Verify pygeoapi OAPIF Part 2 Content-Crs header for EPSG:25832
        oapif_resp = client.get(
            "/ogc/collections/flurstuecke/items",
            params={"f": "json", "crs": "http://www.opengis.net/def/crs/EPSG/0/25832"},
        )
        assert oapif_resp.status_code == 200
        assert "25832" in oapif_resp.headers.get("content-crs", "")
        fc = oapif_resp.json()
        assert fc["numberReturned"] >= 2

        # 6. Verify /v1/coverage honesty, /v1/search/parcels, and /v1/qgis/alkis-de.qlr
        cov = client.get("/v1/coverage").json()
        by_cov = next(s for s in cov["states"] if s["land_code"] == "09")
        assert by_cov["layers"]["flurstuecke"]["capability_class"] == "open_raster_no_numbers"

        search = client.get(
            "/v1/search/parcels", params={"flstkennz": "121234001000020000__"}
        ).json()
        assert search["total"] == 1
        assert search["results"][0]["land_code"] == "12"

        qlr = client.get("/v1/qgis/alkis-de.qlr")
        assert qlr.status_code == 200
        assert ET.fromstring(qlr.content).tag == "qlr"

        # 7. Verify MapProxy WMTS Capabilities + transparent tile outside Bavaria (Berlin)
        wmts_caps = client.get("/raster/wmts/1.0.0/WMTSCapabilities.xml")
        assert wmts_caps.status_code == 200
        assert "by_parzellarkarte_grau" in wmts_caps.text

        # Tile outside Bavaria (Berlin z=12) should return a transparent PNG without hitting Bavaria
        bx, by = _xyz_for_25832_point(799000.0, 5828000.0, zoom=12)
        outside_tile = client.get(
            f"/raster/wmts/by_parzellarkarte_grau/webmercator/12/{bx}/{by}.png"
        )
        assert outside_tile.status_code == 200
        assert outside_tile.headers["content-type"].startswith("image/png")
        assert outside_tile.content[:8] == b"\x89PNG\r\n\x1a\n"
