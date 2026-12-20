"""Offline unit tests for WFS/Bulk/ATOM/Live/Derived adapters and staging quality gates."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from shapely.geometry import MultiPolygon, box

from alkis_de_srv.adapters import (
    AtomStoredQueryAdapter,
    BBoxTooLargeError,
    BulkGpkgIndexAdapter,
    LiveWfsProxyAdapter,
    PagedWfsAdapter,
    QuadtreeWfsAdapter,
    SqlDerivedAdapter,
)
from alkis_de_srv.adapters.bulk import discover_bulk_urls
from alkis_de_srv.config import load_sources_registry
from alkis_de_srv.ingest.gates import QualityGateError, run_quality_gates
from alkis_de_srv.models import LayerName

pytestmark = pytest.mark.unit


def _geojson_collection(features: list[dict[str, Any]], *, matched: int | None = None) -> bytes:
    payload: dict[str, Any] = {
        "type": "FeatureCollection",
        "features": features,
        "numberReturned": len(features),
    }
    if matched is not None:
        payload["numberMatched"] = matched
    return json.dumps(payload).encode("utf-8")


def _parcel_geojson(oid: str, x0: float, y0: float) -> dict[str, Any]:
    return {
        "type": "Feature",
        "id": oid,
        "properties": {"oid": oid, "flstkennz": "061234001000010000__", "flstnrzae": "1"},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[x0, y0], [x0 + 10, y0], [x0 + 10, y0 + 10], [x0, y0 + 10], [x0, y0]]],
        },
    }


def test_quadtree_splits_on_5xx_and_cap_and_deduplicates_border_features() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    he_cfg = registry.states["06"]
    lcfg = he_cfg.layers[LayerName.FLURSTUECKE].model_copy(update={"count_default": 3})

    calls: list[str] = []
    border_feat = _parcel_geojson("HE_BORDER", 499995.0, 5597495.0)
    east_feat = _parcel_geojson("HE_EAST", 520000.0, 5550000.0)

    def handler(request: httpx.Request) -> httpx.Response:
        bbox_str = request.url.params["BBOX"]
        calls.append(bbox_str)
        parts = [float(x) for x in bbox_str.split(",")[:4]]
        width = parts[2] - parts[0]
        # Simulate HTTP 500 on full-state oversized bbox
        if width > 150_000:
            return httpx.Response(500, text="Query timeout")
        # Simulate cap hit on western half -> forces another split
        if width > 80_000 and parts[0] < 450_000:
            return httpx.Response(
                200,
                content=_geojson_collection(
                    [
                        border_feat,
                        _parcel_geojson("HE_TMP1", 420000, 5500000),
                        _parcel_geojson("HE_TMP2", 420050, 5500000),
                    ],
                    matched=5,
                ),
                headers={"content-type": "application/geo+json"},
            )
        # Return border feature in multiple overlapping quadrants to test deduplication
        feats = [border_feat]
        if parts[0] >= 500_000:
            feats.append(east_feat)
        return httpx.Response(
            200,
            content=_geojson_collection(feats, matched=len(feats)),
            headers={"content-type": "application/geo+json"},
        )

    adapter = QuadtreeWfsAdapter(transport=httpx.MockTransport(handler))
    features = list(
        adapter.iter_features(
            land_code="06", layer=LayerName.FLURSTUECKE, state_cfg=he_cfg, layer_cfg=lcfg
        )
    )
    oids = sorted(f.properties["oid"] for f in features)
    assert oids == ["HE_BORDER", "HE_EAST"]
    assert len(calls) > 5


def test_paged_wfs_iterates_startindex_until_complete() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    be_cfg = registry.states["11"]
    lcfg = be_cfg.layers[LayerName.FLURSTUECKE]

    pages = {
        0: _geojson_collection(
            [_parcel_geojson("P1", 390000, 5819000), _parcel_geojson("P2", 390020, 5819000)],
            matched=3,
        ),
        2: _geojson_collection([_parcel_geojson("P3", 390040, 5819000)], matched=3),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("STARTINDEX", "0"))
        return httpx.Response(
            200,
            content=pages.get(start, _geojson_collection([], matched=3)),
            headers={"content-type": "application/geo+json"},
        )

    adapter = PagedWfsAdapter(page_size=2, transport=httpx.MockTransport(handler))
    feats = list(
        adapter.iter_features(
            land_code="11", layer=LayerName.FLURSTUECKE, state_cfg=be_cfg, layer_cfg=lcfg
        )
    )
    assert [f.properties["oid"] for f in feats] == ["P1", "P2", "P3"]


def test_atom_stored_query_parses_feed_and_fetches_gml() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    sh_cfg = registry.states["01"]
    lcfg = sh_cfg.layers[LayerName.FLURSTUECKE]

    atom_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <link rel="section" href="https://dienste.gdi-sh.de/WFS_SH_ALKIS_vereinf_OpenGBD?SERVICE=WFS&amp;REQUEST=GetFeature&amp;STOREDQUERY_ID=urn:sh:muni1"/>
      </entry>
    </feed>"""
    gml_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
        xmlns:gml="http://www.opengis.net/gml/3.2"
        xmlns:ave="http://repository.gdi-de.org/schemas/adv/produkt/alkis-vereinfacht/2.0"
        numberMatched="1" numberReturned="1">
      <wfs:member>
        <ave:Flurstueck gml:id="DESH001">
          <ave:flstkennz>011234001000100000__</ave:flstkennz>
          <ave:flstnrzae>10</ave:flstnrzae>
          <ave:flaeche>512.5</ave:flaeche>
          <ave:geometrie>
            <gml:Polygon srsName="urn:ogc:def:crs:EPSG::25832">
              <gml:exterior><gml:LinearRing>
                <gml:posList>
                  570000 6010000 570020 6010000 570020 6010025 570000 6010025 570000 6010000
                </gml:posList>
              </gml:LinearRing></gml:exterior>
            </gml:Polygon>
          </ave:geometrie>
        </ave:Flurstueck>
      </wfs:member>
    </wfs:FeatureCollection>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if "Atom_SH" in str(request.url):
            return httpx.Response(
                200, content=atom_xml, headers={"content-type": "application/xml"}
            )
        return httpx.Response(200, content=gml_xml, headers={"content-type": "application/xml"})

    adapter = AtomStoredQueryAdapter(transport=httpx.MockTransport(handler))
    feats = list(
        adapter.iter_features(
            land_code="01", layer=LayerName.FLURSTUECKE, state_cfg=sh_cfg, layer_cfg=lcfg
        )
    )
    assert len(feats) == 1
    assert feats[0].properties["flstkennz"] == "011234001000100000__"
    assert feats[0].source_oid_hint == "DESH001"


def test_discover_bulk_urls_supports_nrw_stac_kml_html() -> None:
    nrw = json.dumps({"datasets": [{"files": [{"name": "alkis_05111.zip"}]}]}).encode()
    assert discover_bulk_urls("https://example.org/nrw/index.json", nrw) == [
        "https://example.org/nrw/alkis_05111.zip"
    ]

    stac = json.dumps(
        {"features": [{"assets": {"gpkg": {"href": "https://ni.example/lk03.zip"}}}]}
    ).encode()
    assert discover_bulk_urls("https://ni.example/items", stac) == ["https://ni.example/lk03.zip"]

    kml = b"""<kml><Document>
      <Placemark><description>https://geodaten.bayern.de/091_Oberbayern_Hausumringe.zip</description></Placemark>
      <Placemark><description>https://geodaten.bayern.de/097_Schwaben_Hausumringe.zip</description></Placemark>
    </Document></kml>"""
    assert discover_bulk_urls("https://geodaten.bayern.de/HU.kml", kml) == [
        "https://geodaten.bayern.de/091_Oberbayern_Hausumringe.zip",
        "https://geodaten.bayern.de/097_Schwaben_Hausumringe.zip",
    ]

    html = b'<a href="alkis_12051.zip">lk</a><a href="readme.txt">txt</a>'
    assert discover_bulk_urls("https://data.geobasis-bb.de/shape/", html) == [
        "https://data.geobasis-bb.de/shape/alkis_12051.zip"
    ]


def test_live_wfs_proxy_rejects_oversized_bbox() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    lcfg = nw_cfg.layers[LayerName.FLURSTUECKE]

    adapter = LiveWfsProxyAdapter(max_bbox_km2=25.0)
    # 20 km x 20 km = 400 km^2 -> must reject immediately without hitting upstream
    with pytest.raises(BBoxTooLargeError, match="exceeds live proxy cap"):
        adapter.fetch_bbox(
            bbox_25832=(350_000, 5_650_000, 370_000, 5_670_000),
            land_code="05",
            layer=LayerName.FLURSTUECKE,
            state_cfg=nw_cfg,
            layer_cfg=lcfg,
        )


def test_sql_derived_adapter_generates_st_unary_union() -> None:
    composed = SqlDerivedAdapter.build_katasterbezirke_union_sql(
        land_code="15", staging_name="katasterbezirke_15_abcd1234"
    )
    stmt = composed.as_string()
    assert '"public"."flurstuecke_15"' in stmt
    assert "ST_UnaryUnion" in stmt
    assert "'gemarkung'" in stmt and "'flur'" in stmt


def test_quality_gates_enforce_retention_uniqueness_and_bounds() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    valid_poly = MultiPolygon([box(360000, 5650000, 360050, 5650050)])
    base_row = {
        "land_code": "05",
        "flstkennz": "051234001000010000__",
        "land_name": "Nordrhein-Westfalen",
        "gemarkung_code": "051234",
        "source_oid": "OID1",
        "geom": valid_poly,
        "label_pt": valid_poly.representative_point(),
    }

    # Retention failure: 1 row vs 100 previous rows (< 0.90)
    with pytest.raises(QualityGateError, match="Non-regression count gate failed"):
        run_quality_gates(
            [base_row],
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
            previous_feature_count=100,
        )

    # Duplicate PK failure when deduplication disabled
    with pytest.raises(QualityGateError, match="Duplicate primary key"):
        run_quality_gates(
            [base_row, dict(base_row)],
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
            allow_deduplicate=False,
        )

    # Out-of-bounds geometry failure
    outside_row = dict(base_row)
    outside_row["geom"] = MultiPolygon([box(800000, 5300000, 800050, 5300050)])
    with pytest.raises(QualityGateError, match="outside state 05 bounds"):
        run_quality_gates(
            [outside_row],
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
        )


def test_bulk_adapter_per_archive_etag_cache_skips_unchanged_and_downloads_only_changed(
    tmp_path: Path,
) -> None:
    import numpy as np
    import pyogrio
    from shapely import to_wkb

    def _make_gpkg_bytes(oid: str) -> bytes:
        p = tmp_path / f"{oid}.gpkg"
        pyogrio.raw.write(
            str(p),
            layer="flurstueck",
            driver="GPKG",
            geometry=np.array([to_wkb(box(360000, 5650000, 360020, 5650020))], dtype=object),
            field_data=[
                np.array(["051234001000010000__"], dtype=object),
                np.array(["1"], dtype=object),
                np.array([oid], dtype=object),
            ],
            fields=["flstkennz", "flstnrzae", "oid"],
            geometry_type="Polygon",
            crs="EPSG:25832",
        )
        return p.read_bytes()

    gpkg_a = _make_gpkg_bytes("OID_A")
    gpkg_b_v1 = _make_gpkg_bytes("OID_B1")
    gpkg_b_v2 = _make_gpkg_bytes("OID_B2")

    etags = {"a.gpkg": '"etag-a-1"', "b.gpkg": '"etag-b-1"'}
    payloads = {"a.gpkg": gpkg_a, "b.gpkg": gpkg_b_v1}
    downloads: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("index.json"):
            idx = {
                "datasets": [
                    {"files": [{"name": "a.gpkg", "size": 1}, {"name": "b.gpkg", "size": 2}]}
                ]
            }
            return httpx.Response(200, json=idx)
        fname = url.rsplit("/", 1)[-1]
        if request.headers.get("if-none-match") == etags[fname]:
            return httpx.Response(304)
        downloads.append(fname)
        return httpx.Response(200, content=payloads[fname], headers={"etag": etags[fname]})

    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    lcfg = nw_cfg.layers[LayerName.FLURSTUECKE].model_copy(
        update={"url": "https://example.org/nrw/index.json"}
    )
    adapter = BulkGpkgIndexAdapter(
        cache_dir=tmp_path / "cache", transport=httpx.MockTransport(handler)
    )

    # Run 1: cold download fetches both archives
    b1 = adapter.fetch_all(
        land_code="05", layer=LayerName.FLURSTUECKE, state_cfg=nw_cfg, layer_cfg=lcfg
    )
    assert not b1.skipped_unchanged
    assert downloads == ["a.gpkg", "b.gpkg"]
    assert sorted(f.properties["oid"] for f in b1.features) == ["OID_A", "OID_B1"]

    # Run 2: neither changed -> 0 downloads, skipped_unchanged=True
    downloads.clear()
    b2 = adapter.fetch_all(
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        state_cfg=nw_cfg,
        layer_cfg=lcfg,
        previous_etag=b1.etag_or_hash,
    )
    assert b2.skipped_unchanged is True
    assert downloads == []

    # Run 3: only b.gpkg changed -> downloads ONLY b.gpkg, reads a.gpkg from local cache
    etags["b.gpkg"] = '"etag-b-2"'
    payloads["b.gpkg"] = gpkg_b_v2
    downloads.clear()
    b3 = adapter.fetch_all(
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        state_cfg=nw_cfg,
        layer_cfg=lcfg,
        previous_etag=b1.etag_or_hash,
    )
    assert not b3.skipped_unchanged
    assert downloads == ["b.gpkg"]
    assert sorted(f.properties["oid"] for f in b3.features) == ["OID_A", "OID_B2"]

    # Run 4 (D3): removed archive (only a.gpkg remains, returns 304) must NOT skip ingestion
    def removed_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("index.json"):
            return httpx.Response(
                200, json={"datasets": [{"files": [{"name": "a.gpkg", "size": 1}]}]}
            )
        return httpx.Response(304)

    adapter_removed = BulkGpkgIndexAdapter(
        cache_dir=tmp_path / "cache", transport=httpx.MockTransport(removed_handler)
    )
    b4 = adapter_removed.fetch_all(
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        state_cfg=nw_cfg,
        layer_cfg=lcfg,
        previous_etag=b3.etag_or_hash,
    )
    assert b4.skipped_unchanged is False
    assert [f.properties["oid"] for f in b4.features] == ["OID_A"]

    # Run 5 (D3): empty upstream index must raise AdapterError (never skipped_unchanged=True)
    from alkis_de_srv.adapters import AdapterError

    def empty_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"datasets": []})

    adapter_empty = BulkGpkgIndexAdapter(
        cache_dir=tmp_path / "cache", transport=httpx.MockTransport(empty_handler)
    )
    with pytest.raises(AdapterError, match="0 archive URLs"):
        adapter_empty.fetch_all(
            land_code="05",
            layer=LayerName.FLURSTUECKE,
            state_cfg=nw_cfg,
            layer_cfg=lcfg,
            previous_etag=b3.etag_or_hash,
        )


def test_direct_bulk_last_modified_uses_if_modified_since_and_reference_boundary_gate(
    tmp_path: Path,
) -> None:
    import numpy as np
    import pyogrio
    from shapely import to_wkb

    gpkg_path = tmp_path / "direct.gpkg"
    pyogrio.raw.write(
        str(gpkg_path),
        layer="flurstueck",
        driver="GPKG",
        geometry=np.array([to_wkb(box(360000, 5650000, 360020, 5650020))], dtype=object),
        field_data=[
            np.array(["051234001000010000__"], dtype=object),
            np.array(["1"], dtype=object),
            np.array(["OID_LM"], dtype=object),
        ],
        fields=["flstkennz", "flstnrzae", "oid"],
        geometry_type="Polygon",
        crs="EPSG:25832",
    )
    seen_headers: list[dict[str, str]] = []
    lm_val = "Tue, 21 Jul 2026 11:42:39 GMT"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.headers.get("if-modified-since") == lm_val:
            return httpx.Response(304)
        return httpx.Response(
            200, content=gpkg_path.read_bytes(), headers={"last-modified": lm_val}
        )

    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    nw_cfg = registry.states["05"]
    lcfg = nw_cfg.layers[LayerName.FLURSTUECKE].model_copy(
        update={"url": "https://example.org/direct.gpkg"}
    )
    adapter = BulkGpkgIndexAdapter(transport=httpx.MockTransport(handler))
    b1 = adapter.fetch_all(
        land_code="05", layer=LayerName.FLURSTUECKE, state_cfg=nw_cfg, layer_cfg=lcfg
    )
    assert b1.etag_or_hash == f"lm:{lm_val}"
    b2 = adapter.fetch_all(
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        state_cfg=nw_cfg,
        layer_cfg=lcfg,
        previous_etag=b1.etag_or_hash,
    )
    assert b2.skipped_unchanged is True
    assert seen_headers[1].get("if-modified-since") == lm_val
    assert "if-none-match" not in seen_headers[1]

    # D10: reference_boundary polygon rejects geometry inside bbox rectangle but outside polygon
    ref_poly = box(350000, 5640000, 370000, 5660000)
    outside_ref = MultiPolygon([box(400000, 5650000, 400050, 5650050)])
    row = {
        "land_code": "05",
        "flstkennz": "051234001000010000__",
        "land_name": "Nordrhein-Westfalen",
        "gemarkung_code": "051234",
        "source_oid": "OID_OUT",
        "geom": outside_ref,
        "label_pt": outside_ref.representative_point(),
    }
    with pytest.raises(QualityGateError, match="outside state 05 bounds"):
        run_quality_gates(
            [row],
            layer=LayerName.FLURSTUECKE,
            land_code="05",
            state_cfg=nw_cfg,
            reference_boundary=ref_poly,
        )

    # Coastal/estuary polygon touching ref_poly and inside bbox_25832 is accepted
    from alkis_de_srv.normalize.crs import check_within_state_bounds, prepare_buffered_boundary

    coastal_poly = MultiPolygon([box(369000, 5650000, 375000, 5652000)])
    prep = prepare_buffered_boundary(ref_poly)
    assert check_within_state_bounds(
        coastal_poly, nw_cfg.bbox_25832, prepared_boundary=prep
    )
    # Polygon extending outside state bbox_25832 is still rejected even if touching ref_poly
    oversized_poly = MultiPolygon([box(369000, 5650000, 900000, 5652000)])
    assert not check_within_state_bounds(
        oversized_poly, nw_cfg.bbox_25832, prepared_boundary=prep
    )


def test_legacy_untyped_validators_and_wfs_premature_empty_page() -> None:
    from alkis_de_srv.adapters import AdapterError
    from alkis_de_srv.adapters.bulk import _conditional_headers_for_token

    # Legacy bare HTTP date -> If-Modified-Since (never If-None-Match)
    lm_hdrs = _conditional_headers_for_token("Tue, 21 Jul 2026 11:42:39 GMT")
    assert lm_hdrs == {"If-Modified-Since": "Tue, 21 Jul 2026 11:42:39 GMT"}

    # Legacy bare 64-hex sha256 digest -> no conditional headers sent
    assert _conditional_headers_for_token("a" * 64) == {}

    # String numberMatched="3" continues across short pages; premature empty page raises
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    be_cfg = registry.states["11"]
    lcfg = be_cfg.layers[LayerName.FLURSTUECKE]

    def _feat(idx: int) -> dict[str, object]:
        return {
            "type": "Feature",
            "id": f"F{idx}",
            "properties": {"fsko": f"1100010190000{idx}0000__"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [390000, 5819000],
                        [390010, 5819000],
                        [390010, 5819010],
                        [390000, 5819010],
                        [390000, 5819000],
                    ]
                ],
            },
        }

    def string_matched_handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("STARTINDEX", "0"))
        if start < 3:
            body = {
                "type": "FeatureCollection",
                "numberMatched": "3",
                "numberReturned": 1,
                "features": [_feat(start + 1)],
            }
        else:
            body = {
                "type": "FeatureCollection",
                "numberMatched": "3",
                "numberReturned": 0,
                "features": [],
            }
        return httpx.Response(200, json=body, headers={"content-type": "application/geo+json"})

    ok_adapter = PagedWfsAdapter(page_size=2, transport=httpx.MockTransport(string_matched_handler))
    ok_batch = ok_adapter.fetch_all(
        land_code="11", layer=LayerName.FLURSTUECKE, state_cfg=be_cfg, layer_cfg=lcfg
    )
    assert len(ok_batch.features) == 3

    def premature_empty_handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("STARTINDEX", "0"))
        if start == 0:
            body = {
                "type": "FeatureCollection",
                "numberMatched": 3,
                "numberReturned": 1,
                "features": [_feat(1)],
            }
        else:
            body = {
                "type": "FeatureCollection",
                "numberMatched": 3,
                "numberReturned": 0,
                "features": [],
            }
        return httpx.Response(200, json=body, headers={"content-type": "application/geo+json"})

    bad_adapter = PagedWfsAdapter(
        page_size=2, transport=httpx.MockTransport(premature_empty_handler)
    )
    with pytest.raises(AdapterError, match="terminated prematurely"):
        bad_adapter.fetch_all(
            land_code="11", layer=LayerName.FLURSTUECKE, state_cfg=be_cfg, layer_cfg=lcfg
        )


def test_two_level_atom_stac_pagination_and_wfs_probe() -> None:
    # 1. Two-level INSPIRE ATOM feed (service feed -> child dataset feed -> layer StoredQuery)
    service_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <link rel="describedby" href="https://example.org/broken-csw-404"/>
        <link rel="alternate" type="application/atom+xml"
              href="https://example.org/feeds/01001000.xml"/>
      </entry>
    </feed>"""
    child_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <link rel="alternate" type="application/gml+xml"
              href="https://example.org/wfs?Request=GetFeature&amp;StoredQuery_ID=GetFlstPunktByGemeinde"/>
      </entry>
      <entry>
        <link rel="alternate" type="application/gml+xml"
              href="https://example.org/wfs?Request=GetFeature&amp;StoredQuery_ID=GetFlstByGemeinde"/>
      </entry>
    </feed>"""
    gml_body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
      xmlns:gml="http://www.opengis.net/gml/3.2" xmlns:ave="http://example.org/ave">
      <wfs:member>
        <ave:Flurstueck gml:id="SH_1">
          <ave:flstkennz>011259040003450000__</ave:flstkennz>
          <ave:geometrie>
            <gml:Polygon srsName="EPSG:25832"><gml:exterior><gml:LinearRing>
              <gml:posList>
                525000 6070000 525020 6070000 525020 6070020 525000 6070020 525000 6070000
              </gml:posList>
            </gml:LinearRing></gml:exterior></gml:Polygon>
          </ave:geometrie>
        </ave:Flurstueck>
      </wfs:member>
    </wfs:FeatureCollection>"""

    def atom_handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/service.xml"):
            return httpx.Response(200, content=service_xml)
        if u.endswith("/01001000.xml"):
            return httpx.Response(200, content=child_xml)
        if "GetFlstByGemeinde" in u:
            return httpx.Response(
                200, content=gml_body, headers={"content-type": "application/xml"}
            )
        return httpx.Response(404)

    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    sh_cfg = registry.states["01"]
    sh_lcfg = sh_cfg.layers[LayerName.FLURSTUECKE].model_copy(
        update={"derived_from": "https://example.org/service.xml"}
    )
    atom_ad = AtomStoredQueryAdapter(max_archives=1, transport=httpx.MockTransport(atom_handler))
    feats = list(
        atom_ad.iter_features(
            land_code="01", layer=LayerName.FLURSTUECKE, state_cfg=sh_cfg, layer_cfg=sh_lcfg
        )
    )
    assert len(feats) == 1
    assert feats[0].properties["flstkennz"] == "011259040003450000__"

    # 2. STAC rel="next" pagination + one preferred asset per item (.gpkg over .zip)
    stac_p1 = {
        "features": [
            {
                "id": "FS_LN_03_NI_240101",
                "properties": {"datetime": "2024-01-01T00:00:00Z"},
                "assets": {"g": {"href": "https://example.org/old_2024.gpkg"}},
            },
            {
                "id": "FS_LN_03_NI_260101",
                "properties": {"datetime": "2026-01-01T00:00:00Z"},
                "assets": {
                    "z": {"href": "https://example.org/d1.zip"},
                    "g": {"href": "https://example.org/d1.gpkg"},
                },
            },
        ],
        "links": [{"rel": "next", "href": "https://example.org/items?page=2"}],
    }
    stac_p2 = {
        "features": [{"assets": {"z": {"href": "https://example.org/d2.zip"}}}],
        "links": [],
    }
    urls_p1 = discover_bulk_urls(
        "https://example.org/items", json.dumps(stac_p1).encode("utf-8"), "application/json"
    )
    assert urls_p1 == ["https://example.org/d1.gpkg"]
    nxt = BulkGpkgIndexAdapter._next_stac_page_url(
        "https://example.org/items", json.dumps(stac_p1).encode("utf-8"), "application/json"
    )
    assert nxt == "https://example.org/items?page=2"
    assert (
        BulkGpkgIndexAdapter._next_stac_page_url(
            "https://example.org/items?page=2",
            json.dumps(stac_p2).encode("utf-8"),
            "application/json",
        )
        is None
    )

    # 3. WFS probe sends SERVICE=WFS&REQUEST=GetCapabilities and rejects ExceptionReport
    seen_params: list[dict[str, str]] = []

    def wfs_probe_handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        if request.url.params.get("REQUEST") == "GetCapabilities":
            return httpx.Response(200, text="<WFS_Capabilities/>")
        return httpx.Response(400)

    wfs_ad = PagedWfsAdapter(transport=httpx.MockTransport(wfs_probe_handler))
    probe_res = wfs_ad.probe(layer_cfg=registry.states["11"].layers[LayerName.FLURSTUECKE])
    assert probe_res["ok"] is True
    assert seen_params[0]["SERVICE"] == "WFS"
    assert seen_params[0]["REQUEST"] == "GetCapabilities"

    # F1: Point-only child ATOM feed never falls back to excluded FlstPunkt links
    point_only_child = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <link rel="alternate" type="application/gml+xml"
              href="https://example.org/wfs?Request=GetFeature&amp;StoredQuery_ID=GetFlstPunktByGemeinde"/>
      </entry>
    </feed>"""
    assert (
        AtomStoredQueryAdapter.parse_atom_links(
            point_only_child, layer=LayerName.FLURSTUECKE, strict_layer=True
        )
        == []
    )
    assert (
        AtomStoredQueryAdapter.parse_atom_links(
            point_only_child, layer=LayerName.FLURSTUECKE, strict_layer=False
        )
        == []
    )

    # F2: OGC probes reject ExceptionReport after >2048 bytes of leading XML comment (incl. WMS)
    from alkis_de_srv.ingest.runner import probe_all_sources

    padded_exc = f"<!-- {'x' * 2500} --><ExceptionReport/>".encode()
    wfs_exc_ad = PagedWfsAdapter(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=padded_exc))
    )
    assert (
        wfs_exc_ad.probe(layer_cfg=registry.states["11"].layers[LayerName.FLURSTUECKE])["ok"]
        is False
    )
    wms_probe = probe_all_sources(
        registry,
        states=["09"],
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=padded_exc)),
    )
    by_flst_probe = next(r for r in wms_probe if r["layer"] == "flurstuecke")
    assert by_flst_probe["ok"] is False


def test_retrying_transport_recovers_remote_protocol_and_503() -> None:
    from alkis_de_srv.adapters.base import RetryingTransport, build_http_client, get_with_retry

    calls = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        if calls == 2:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(200, text="ok")

    transport = RetryingTransport(
        httpx.MockTransport(flaky_handler), max_retries=3, backoff_s=0.0
    )
    with build_http_client(transport=transport) as client:
        resp = get_with_retry(client, "https://example.org/wfs", backoff_s=0.0)
    assert resp.status_code == 200
    assert resp.text == "ok"
    assert calls == 3

    # HTTP 500 is NOT retried by RetryingTransport (QuadtreeWfsAdapter splits on 500)
    calls_500 = 0

    def err_500_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls_500
        calls_500 += 1
        return httpx.Response(500, text="oversized bbox")

    transport_500 = RetryingTransport(
        httpx.MockTransport(err_500_handler), max_retries=3, backoff_s=0.0
    )
    with build_http_client(transport=transport_500) as client:
        resp_500 = client.get("https://example.org/wfs")
    assert resp_500.status_code == 500
    assert calls_500 == 1


def test_vg250_layer_filtering_excludes_views_and_drops_untagged_rows() -> None:
    from alkis_de_srv.adapters.bulk import _name_matches_layer
    from alkis_de_srv.models import RawFeature
    from alkis_de_srv.normalize import normalize_feature

    assert _name_matches_layer("vg250_gem", LayerName.VERWALTUNGSEINHEITEN)
    assert _name_matches_layer("vg250_krs", LayerName.VERWALTUNGSEINHEITEN)
    assert not _name_matches_layer("v_vg250_gem", LayerName.VERWALTUNGSEINHEITEN)
    assert not _name_matches_layer("vg250_sta", LayerName.VERWALTUNGSEINHEITEN)
    assert not _name_matches_layer("vg250_li", LayerName.VERWALTUNGSEINHEITEN)

    reg = load_sources_registry()
    st_cfg = reg.states["15"]
    untagged = RawFeature(
        properties={"GEN": "Flensburg"},
        geometry=box(523000, 6067000, 524000, 6068000),
        source_crs="EPSG:25832",
        feature_type="v_vg250_gem",
    )
    row, _ = normalize_feature(
        untagged,
        layer=LayerName.VERWALTUNGSEINHEITEN,
        land_code="15",
        state_cfg=st_cfg,
    )
    assert row is None


def test_gml_nested_pii_tags_rejected_fail_closed() -> None:
    from alkis_de_srv.adapters.wfs import parse_wfs_response
    from alkis_de_srv.normalize import PIIViolationError

    nested_owner_gml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <wfs:FeatureCollection xmlns:wfs="http://www.opengis.net/wfs/2.0"
        xmlns:gml="http://www.opengis.net/gml/3.2"
        xmlns:adv="http://www.adv-online.de/namespaces/adv/gid/7.1">
      <wfs:member>
        <adv:AX_Nutzung gml:id="DEHB_1">
          <adv:eigentuemer><adv:name>Max Mustermann</adv:name></adv:eigentuemer>
          <adv:geometrie>
            <gml:Polygon srsName="EPSG:25832">
              <gml:exterior><gml:LinearRing>
                <gml:posList>
                  480000 5880000 480020 5880000 480020 5880020 480000 5880000
                </gml:posList>
              </gml:LinearRing></gml:exterior>
            </gml:Polygon>
          </adv:geometrie>
        </adv:AX_Nutzung>
      </wfs:member>
    </wfs:FeatureCollection>"""
    with pytest.raises(PIIViolationError):
        parse_wfs_response(nested_owner_gml, default_crs="EPSG:25832")

    ext_ref_owner_gml = nested_owner_gml.replace(
        b"<adv:eigentuemer><adv:name>Max Mustermann</adv:name></adv:eigentuemer>",
        b"<adv:zeigtAufExternes><adv:eigentuemer>Secret</adv:eigentuemer></adv:zeigtAufExternes>",
    )
    with pytest.raises(PIIViolationError):
        parse_wfs_response(ext_ref_owner_gml, default_crs="EPSG:25832")


def test_quadtree_dedup_key_distinguishes_multipolygons_and_integer_polygons() -> None:
    from alkis_de_srv.adapters.wfs import _feature_dedup_digest, _feature_dedup_key
    from alkis_de_srv.models import RawFeature

    mp1 = RawFeature(
        properties={}, geometry=MultiPolygon([box(360000, 5650000, 360010, 5650010)])
    )
    mp2 = RawFeature(
        properties={}, geometry=MultiPolygon([box(500000, 5800000, 500010, 5800010)])
    )
    assert _feature_dedup_key(mp1) != _feature_dedup_key(mp2)
    assert _feature_dedup_digest(mp1) != _feature_dedup_digest(mp2)

    p1 = RawFeature(properties={}, geometry=box(360000, 5650000, 360010, 5650010))
    p2 = RawFeature(properties={}, geometry=box(360000, 5700000, 360010, 5700010))
    assert _feature_dedup_key(p1) != _feature_dedup_key(p2)
    assert _feature_dedup_digest(p1) != _feature_dedup_digest(p2)


def test_max_features_forwarded_to_quadtree_and_local_ogr(tmp_path: Path) -> None:
    import numpy as np
    import pyogrio
    from shapely import to_wkb

    from alkis_de_srv.adapters import create_adapter
    from alkis_de_srv.models import AdapterKind

    reg = load_sources_registry()
    st = reg.states["06"]
    lcfg = st.layers[LayerName.FLURSTUECKE]

    fc = {
        "type": "FeatureCollection",
        "numberReturned": 2,
        "features": [
            {
                "type": "Feature",
                "id": f"F_{i}",
                "properties": {"oid": f"OID_{i}"},
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [450000 + i * 50, 5550000],
                            [450010 + i * 50, 5550000],
                            [450010 + i * 50, 5550010],
                            [450000 + i * 50, 5550010],
                            [450000 + i * 50, 5550000],
                        ]
                    ],
                },
            }
            for i in range(2)
        ],
    }
    qt = create_adapter(
        AdapterKind.QUADTREE_WFS,
        max_features=1,
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=fc)),
    )
    qt_feats = qt.fetch_all(
        land_code="06", layer=LayerName.FLURSTUECKE, state_cfg=st, layer_cfg=lcfg
    ).features
    assert len(qt_feats) == 1

    gpkg_path = tmp_path / "local.gpkg"
    pyogrio.raw.write(
        str(gpkg_path),
        layer="flurstueck",
        driver="GPKG",
        geometry=np.array(
            [to_wkb(box(360000 + i * 20, 5650000, 360010 + i * 20, 5650010)) for i in range(10)],
            dtype=object,
        ),
        field_data=[np.array([f"OID_{i}" for i in range(10)], dtype=object)],
        fields=["oid"],
        geometry_type="Polygon",
        crs="EPSG:25832",
    )
    local_cfg = lcfg.model_copy(update={"adapter": AdapterKind.LOCAL_OGR, "url": str(gpkg_path)})
    lo = create_adapter(AdapterKind.LOCAL_OGR, max_features=3)
    feats = lo.fetch_all(
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        state_cfg=reg.states["05"],
        layer_cfg=local_cfg,
    ).features
    assert len(feats) == 3

    # Verify O(N) GPKG keyset pagination reads every feature across small chunks
    from alkis_de_srv.adapters.bulk import read_ogr_path

    all_keyset = list(read_ogr_path(gpkg_path, target_layer=LayerName.FLURSTUECKE, chunk_size=3))
    assert [f.properties["oid"] for f in all_keyset] == [f"OID_{i}" for i in range(10)]


def test_zip_selective_extraction_sql_derived_cte_and_cli_lpt_dependencies() -> None:
    import zipfile

    from alkis_de_srv.adapters.bulk import _select_zip_members
    from alkis_de_srv.adapters.derived import SqlDerivedAdapter
    from alkis_de_srv.ingest.cli import plan_ingestion_units

    infos = [
        zipfile.ZipInfo("flurstuecke.shp"),
        zipfile.ZipInfo("flurstuecke.dbf"),
        zipfile.ZipInfo("flurstuecke.shx"),
        zipfile.ZipInfo("gebaeude.shp"),
        zipfile.ZipInfo("gebaeude.dbf"),
        zipfile.ZipInfo("nutzung.shp"),
    ]
    selected_names = [i.filename for i in _select_zip_members(infos, LayerName.FLURSTUECKE)]
    assert selected_names == ["flurstuecke.shp", "flurstuecke.dbf", "flurstuecke.shx"]

    derived_sql = SqlDerivedAdapter.build_katasterbezirke_union_sql(
        land_code="15", staging_name="katasterbezirke_15_abcd1234"
    ).as_string(None)
    assert "WITH base_groups AS" in derived_sql
    assert "ST_PointOnSurface(geom)" in derived_sql
    assert "ST_PointOnSurface(\n        ST_Multi(" not in derived_sql

    reg = load_sources_registry()
    units, deps = plan_ingestion_units(
        reg,
        ["15", "04"],
        [LayerName.KATASTERBEZIRKE, LayerName.FLURSTUECKE],
    )
    assert deps[("15", LayerName.KATASTERBEZIRKE)] == ("15", LayerName.FLURSTUECKE)
    assert deps[("04", LayerName.KATASTERBEZIRKE)] == ("04", LayerName.FLURSTUECKE)
    assert units.index(("15", LayerName.FLURSTUECKE)) < units.index(
        ("15", LayerName.KATASTERBEZIRKE)
    )
    assert units.index(("04", LayerName.FLURSTUECKE)) < units.index(
        ("04", LayerName.KATASTERBEZIRKE)
    )


def test_paged_wfs_unknown_total_tightens_step_without_truncating() -> None:
    from alkis_de_srv.adapters import PagedWfsAdapter

    reg = load_sources_registry()
    st = reg.states["05"]
    lcfg = st.layers[LayerName.FLURSTUECKE].model_copy(
        update={
            "adapter": "paged_wfs",
            "url": "https://example.org/wfs",
            "feature_types": ["ave:Flurstueck"],
            "page_size": 5,
        }
    )

    def make_feature(idx: int) -> dict[str, object]:
        return {
            "type": "Feature",
            "id": f"F_{idx}",
            "properties": {"oid": f"OID_{idx}"},
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [360000 + idx * 20, 5650000],
                        [360010 + idx * 20, 5650000],
                        [360010 + idx * 20, 5650010],
                        [360000 + idx * 20, 5650010],
                        [360000 + idx * 20, 5650000],
                    ]
                ],
            },
        }

    # Server silently caps at 2 features per page and omits numberMatched
    all_items = [make_feature(i) for i in range(4)]
    seen_starts: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        start = int(req.url.params.get("STARTINDEX", "0"))
        count = min(int(req.url.params.get("COUNT", "5")), 2)
        seen_starts.append(start)
        batch = all_items[start : start + count]
        return httpx.Response(
            200,
            json={"type": "FeatureCollection", "numberReturned": len(batch), "features": batch},
        )

    adapter = PagedWfsAdapter(transport=httpx.MockTransport(handler))
    res = adapter.fetch_all(
        land_code="05", layer=LayerName.FLURSTUECKE, state_cfg=st, layer_cfg=lcfg
    )
    assert len(res.features) == 4
    assert 0 in seen_starts and 2 in seen_starts


def test_select_ogr_layers_drops_excluded_single_layer(tmp_path: Path) -> None:
    import numpy as np
    import pyogrio
    from shapely import to_wkb

    from alkis_de_srv.adapters.bulk import _select_ogr_layers

    gpkg = tmp_path / "only_excluded.gpkg"
    pyogrio.raw.write(
        str(gpkg),
        layer="v_vg250_gem",
        driver="GPKG",
        geometry=np.array([to_wkb(box(360000, 5650000, 360010, 5650010))], dtype=object),
        field_data=[np.array(["15001"], dtype=object)],
        fields=["ARS"],
        geometry_type="Polygon",
        crs="EPSG:25832",
    )
    assert _select_ogr_layers(gpkg, LayerName.VERWALTUNGSEINHEITEN) == []


def test_swap_failure_skips_reattach_before_detach_and_validates_invalid_fixed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from alkis_de_srv.ingest import swap as swap_mod
    from alkis_de_srv.models import SourceMode

    reattach_called = False
    recorded_errors: list[str] = []

    def fake_reattach(*_args: object, **_kwargs: object) -> None:
        nonlocal reattach_called
        reattach_called = True

    def fake_record_failure(*_args: object, **kwargs: object) -> None:
        recorded_errors.append(str(kwargs.get("error_detail", "")))

    class _DummyCursor:
        def __enter__(self) -> _DummyCursor:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, *_args: object, **_kwargs: object) -> None:
            return None

    class _DummyConn:
        def rollback(self) -> None:
            return None

        def commit(self) -> None:
            return None

        def cursor(self) -> _DummyCursor:
            return _DummyCursor()

    monkeypatch.setattr(swap_mod, "ensure_live_partition_reattached", fake_reattach)
    monkeypatch.setattr(swap_mod, "record_run_failure", fake_record_failure)

    st_cfg = load_sources_registry().states["05"]
    lcfg = st_cfg.layers[LayerName.FLURSTUECKE]
    dummy_conn: Any = _DummyConn()
    swap_mod._handle_swap_failure(
        dummy_conn,
        exc=RuntimeError("boom before lock"),
        run_id=uuid4(),
        started_wall=0.0,
        land_code="05",
        layer=LayerName.FLURSTUECKE,
        staging_name="flurstuecke_05_abcd",
        partition_name="flurstuecke_05",
        state_cfg=st_cfg,
        layer_cfg=lcfg,
        license_url=None,
        source_mode=SourceMode.CENTRAL_POSTGIS,
        prev_count=100,
        rows_invalid_fixed=0,
        detach_attempted=False,
    )
    assert not reattach_called
    assert recorded_errors == ["RuntimeError: boom before lock"]

    monkeypatch.setattr(swap_mod, "_previous_feature_count", lambda *_a, **_kw: 0)
    with pytest.raises(ValueError, match="rows_invalid_fixed must be >= 0"):
        swap_mod.ingest_rows_into_partition(
            dummy_conn,
            land_code="05",
            layer=LayerName.FLURSTUECKE,
            rows=[],
            state_cfg=st_cfg,
            layer_cfg=lcfg,
            rows_invalid_fixed=-1,
        )


def test_download_to_cache_304_reads_latest_metadata_under_lock(tmp_path: Path) -> None:
    import json

    from alkis_de_srv.adapters.base import download_to_cache

    url = "https://example.org/archive.zip"
    data_path = tmp_path / "archive.zip"
    meta_path = tmp_path / "archive.meta.json"
    data_path.write_bytes(b"payload-A")
    meta_path.write_text(
        json.dumps({"url": url, "etag": '"v1"', "last_modified": "", "sha256": "aaa"}),
        encoding="utf-8",
    )

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers.get("If-None-Match") == '"v1"'
        # Simulate Worker B atomically publishing version B while Worker A awaits HTTP 304
        data_path.write_bytes(b"payload-B")
        meta_path.write_text(
            json.dumps({"url": url, "etag": '"v2"', "last_modified": "", "sha256": "bbb"}),
            encoding="utf-8",
        )
        return httpx.Response(304)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        got_path, got_meta, token = download_to_cache(
            client, url, cache_dir=tmp_path, filename="archive.zip"
        )
    assert got_path == data_path
    assert got_meta == meta_path
    assert got_path.read_bytes() == b"payload-B"
    assert token == 'etag:"v2"'

    # Structurally corrupt metadata (non-dict JSON or empty dict) returns (None, None, "")
    for bad_meta in ("null", "[]", "{}"):
        meta_path.write_text(bad_meta, encoding="utf-8")
        with httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(304))) as client:
            assert download_to_cache(client, url, cache_dir=tmp_path, filename="archive.zip") == (
                None,
                None,
                "",
            )
