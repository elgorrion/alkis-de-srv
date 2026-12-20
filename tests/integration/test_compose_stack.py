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

from alkis_de_srv.config import AppSettings, load_sources_registry
from alkis_de_srv.ingest.gates import QualityGateError
from alkis_de_srv.ingest.runner import ingest_state_layer, run_sql_derived_layer
from alkis_de_srv.ingest.swap import (
    ingest_rows_into_partition,
    seed_metadata_from_registry,
    sweep_orphan_old_tables,
)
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

        # 2. Intentional failures (pre-swap, post-detach, negative invalid count) preserve live 03!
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

        with pytest.raises(RuntimeError, match="Intentional post-detach failure"):
            ingest_rows_into_partition(
                conn,
                rows=ni_norm.rows,
                land_code="03",
                layer=LayerName.FLURSTUECKE,
                state_cfg=registry.states["03"],
                layer_cfg=registry.states["03"].layers[LayerName.FLURSTUECKE],
                force_fail_after_detach=True,
            )

        with pytest.raises(ValueError, match="rows_invalid_fixed must be >= 0"):
            ingest_rows_into_partition(
                conn,
                rows=ni_norm.rows,
                land_code="03",
                layer=LayerName.FLURSTUECKE,
                state_cfg=registry.states["03"],
                layer_cfg=registry.states["03"].layers[LayerName.FLURSTUECKE],
                rows_invalid_fixed=-1,
            )

        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM public.flurstuecke WHERE land_code = '03'")
            row = cur.fetchone()
            assert row is not None and row[0] == 1
            cur.execute(
                "SELECT count(*), count(*) FILTER (WHERE inhdetachpending) "
                "FROM pg_inherits WHERE inhparent = 'public.flurstuecke'::regclass"
            )
            att_row = cur.fetchone()
            assert att_row == (16, 0)
            cur.execute("SELECT count(*) FROM pg_tables WHERE schemaname = 'staging'")
            stg_row = cur.fetchone()
            assert stg_row is not None and stg_row[0] == 0
            cur.execute(
                "SELECT last_status, last_success_at IS NOT NULL "
                "FROM meta.state_layer_status WHERE land_code='03' AND layer_name='flurstuecke'"
            )
            st_row = cur.fetchone()
            assert st_row == ("failed", True)

        # 2b (D5): Fetch failure (HTTP 503) and empty sql_derived run both record audit failures
        with pytest.raises(httpx.HTTPStatusError):
            ingest_state_layer(
                conn,
                land_code="05",
                layer=LayerName.FLURSTUECKE,
                registry=registry,
                settings=AppSettings(),
                transport=httpx.MockTransport(lambda _r: httpx.Response(503)),
            )
        with pytest.raises(QualityGateError, match="produced 0 rows"):
            run_sql_derived_layer(
                conn, land_code="15", layer=LayerName.KATASTERBEZIRKE, registry=registry
            )
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status FROM meta.ingestion_runs "
                "WHERE land_code='05' AND layer_name='flurstuecke' ORDER BY started_at DESC LIMIT 1"
            )
            assert cur.fetchone() == ("failed",)
            cur.execute(
                "SELECT status FROM meta.ingestion_runs "
                "WHERE land_code='15' AND layer_name='katasterbezirke' "
                "ORDER BY started_at DESC LIMIT 1"
            )
            assert cur.fetchone() == ("failed",)

        # 2c (D6): Orphan sweep ignores unrelated *_old_* tables and drops only canonical backups
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS public.survey_old_notes (id int)")
            cur.execute("CREATE TABLE IF NOT EXISTS public.flurstuecke_03_old_deadbeef (id int)")
        conn.commit()
        dropped = sweep_orphan_old_tables(conn)
        assert "flurstuecke_03_old_deadbeef" in dropped
        assert "survey_old_notes" not in dropped
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.survey_old_notes')")
            assert cur.fetchone() == ("survey_old_notes",)
            cur.execute("DROP TABLE public.survey_old_notes")
        conn.commit()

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

        # 3b (D4): Active reader + statement_timeout preserves partition visibility and allows retry
        with psycopg.connect(DB_URL) as reader_conn:
            with reader_conn.cursor() as rcur:
                rcur.execute("SELECT count(*) FROM public.flurstuecke WHERE land_code = '12'")
                assert rcur.fetchone() == (1,)
            with conn.cursor() as wcur:
                wcur.execute("SET statement_timeout = '1200ms'")
            conn.commit()
            with pytest.raises((TimeoutError, psycopg.errors.QueryCanceled)):
                ingest_rows_into_partition(
                    conn,
                    rows=bb_norm.rows,
                    land_code="12",
                    layer=LayerName.FLURSTUECKE,
                    state_cfg=registry.states["12"],
                    layer_cfg=registry.states["12"].layers[LayerName.FLURSTUECKE],
                )
        with conn.cursor() as wcur:
            wcur.execute("SET statement_timeout = '0'")
            wcur.execute(
                "SELECT count(*), count(*) FILTER (WHERE inhdetachpending) "
                "FROM pg_inherits WHERE inhparent = 'public.flurstuecke'::regclass"
            )
            assert wcur.fetchone() == (16, 0)
            wcur.execute("SELECT count(*) FROM public.flurstuecke WHERE land_code = '12'")
            assert wcur.fetchone() == (1,)
        conn.commit()
        res_bb_retry = ingest_rows_into_partition(
            conn,
            rows=bb_norm.rows,
            land_code="12",
            layer=LayerName.FLURSTUECKE,
            state_cfg=registry.states["12"],
            layer_cfg=registry.states["12"].layers[LayerName.FLURSTUECKE],
        )
        assert res_bb_retry.status == "ok" and res_bb_retry.rows_staged == 1

        # 3c (D2): Rejected PII bulk archive is purged from download_cache_dir
        import tempfile
        import zipfile

        import numpy as np
        import pyogrio
        from shapely import to_wkb

        from alkis_de_srv.normalize import PIIViolationError

        with tempfile.TemporaryDirectory(prefix="alkis_pii_cache_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            bad_gpkg = tmp_path / "bad.gpkg"
            pyogrio.raw.write(
                str(bad_gpkg),
                layer="flurstueck",
                driver="GPKG",
                geometry=np.array([to_wkb(box(360000, 5650000, 360020, 5650020))], dtype=object),
                field_data=[
                    np.array(["051234001000010000__"], dtype=object),
                    np.array(["SYNTH_PII_MARK"], dtype=object),
                ],
                fields=["flstkennz", "Eigentümer"],
                geometry_type="Polygon",
                crs="EPSG:25832",
            )
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.write(bad_gpkg, arcname="bad.gpkg")
            bad_zip_bytes = bad_zip.read_bytes()

            def pii_index_handler(request: httpx.Request) -> httpx.Response:
                if str(request.url).endswith("index.json"):
                    return httpx.Response(
                        200,
                        json={"datasets": [{"files": [{"name": "bad.zip", "size": 1}]}]},
                    )
                return httpx.Response(200, content=bad_zip_bytes, headers={"etag": '"bad-1"'})

            cache_root = tmp_path / "cache"
            with pytest.raises(PIIViolationError):
                ingest_state_layer(
                    conn,
                    land_code="05",
                    layer=LayerName.FLURSTUECKE,
                    registry=registry,
                    settings=AppSettings(download_cache_dir=cache_root),
                    transport=httpx.MockTransport(pii_index_handler),
                )
            remaining = [p for p in cache_root.rglob("*") if p.is_file()]
            assert remaining == []

    with httpx.Client(base_url=GATEWAY_URL, timeout=15.0) as client:
        # 4. Verify progressive MVT LOD at the 25832+25833 border:
        #    z15 emits lean geometry-only parcels + 1-attr labels; z16 adds Identify flstkennz.
        tx15, ty15 = _xyz_for_25832_point(645052.0, 5885025.0, zoom=15)
        mvt_z15 = client.get(f"/tiles/mvt_alkis/15/{tx15}/{ty15}")
        assert mvt_z15.status_code == 200
        decoded_z15 = mapbox_vector_tile.decode(mvt_z15.content)
        assert "flurstuecke" in decoded_z15
        assert "flurstuecke_labels" in decoded_z15
        assert len(decoded_z15["flurstuecke"]["features"]) >= 2
        assert all(not f["properties"] for f in decoded_z15["flurstuecke"]["features"])

        tx16, ty16 = _xyz_for_25832_point(645052.0, 5885025.0, zoom=16)
        mvt_z16 = client.get(f"/tiles/mvt_alkis/16/{tx16}/{ty16}")
        assert mvt_z16.status_code == 200
        decoded_z16 = mapbox_vector_tile.decode(mvt_z16.content)
        codes_in_tile = {
            str(f["properties"]["flstkennz"])[:2]
            for f in decoded_z16["flurstuecke"]["features"]
            if "flstkennz" in f["properties"]
        }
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
