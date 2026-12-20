"""WFS 2.0 adapters: PagedWfsAdapter, QuadtreeWfsAdapter, and bounded LiveWfsProxyAdapter."""

from __future__ import annotations

import hashlib
import json
import math
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

import httpx
from shapely.geometry import MultiPolygon, Polygon, shape

from alkis_de_srv.adapters.base import (
    AdapterError,
    BBoxTooLargeError,
    SourceAdapter,
    build_http_client,
    get_with_retry,
    is_ogc_capabilities_ok,
    resolve_basic_auth,
)
from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.models import LayerName, RawFeature
from alkis_de_srv.normalize.crs import _get_transformer
from alkis_de_srv.normalize.pii import PIIViolationError, assert_no_pii_columns

_EPSG_CODE_RE = re.compile(r"EPSG(?::+|/0/)(\d+)", re.IGNORECASE)


def _parse_optional_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        text = val.strip()
        if text.isdigit():
            return int(text)
    return None


@dataclass(slots=True)
class WfsPage:
    features: list[RawFeature]
    number_matched: int | None
    number_returned: int


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _parse_pos_list(text: str) -> list[tuple[float, float]]:
    nums = [float(tok) for tok in text.strip().split()]
    if len(nums) < 6 or len(nums) % 2 != 0:
        return []
    return [(nums[i], nums[i + 1]) for i in range(0, len(nums), 2)]


def _parse_gml_geometry(elem: ET.Element) -> Polygon | MultiPolygon | None:
    polygons: list[Polygon] = []

    def _parse_polygon_el(poly_el: ET.Element) -> Polygon | None:
        ext_coords: list[tuple[float, float]] = []
        holes: list[list[tuple[float, float]]] = []
        for child in poly_el:
            cname = _strip_ns(child.tag).lower()
            if cname == "exterior":
                for pos in child.iter():
                    if _strip_ns(pos.tag).lower() == "poslist" and pos.text:
                        ext_coords = _parse_pos_list(pos.text)
                        break
            elif cname == "interior":
                for pos in child.iter():
                    if _strip_ns(pos.tag).lower() == "poslist" and pos.text:
                        hole = _parse_pos_list(pos.text)
                        if hole:
                            holes.append(hole)
                        break
        if len(ext_coords) >= 4:
            return Polygon(ext_coords, holes=holes or None)
        return None

    for sub in elem.iter():
        sname = _strip_ns(sub.tag).lower()
        if sname in ("polygon", "polygonpatch"):
            poly = _parse_polygon_el(sub)
            if poly is not None:
                polygons.append(poly)

    if not polygons:
        return None
    if len(polygons) == 1:
        return polygons[0]
    return MultiPolygon(polygons)


def _extract_srs_from_gml(elem: ET.Element, default_crs: str) -> str:
    for node in elem.iter():
        srs = node.attrib.get("srsName")
        if not srs:
            continue
        m = _EPSG_CODE_RE.search(srs)
        if m:
            return f"EPSG:{m.group(1)}"
        upper = srs.upper()
        if "UTM33" in upper or "25833" in upper:
            return "EPSG:25833"
        if "UTM32" in upper or "25832" in upper:
            return "EPSG:25832"
        if "CRS84" in upper or "4326" in upper:
            return "EPSG:4326"
    return default_crs


def parse_wfs_response(
    content: bytes,
    *,
    default_crs: str,
    feature_type: str | None = None,
    content_type: str = "",
) -> WfsPage:
    """Parse WFS 2.0 response in GeoJSON or GML 3.2 XML into a WfsPage."""
    stripped = content.lstrip()
    if stripped.startswith(b"{"):
        payload = json.loads(content.decode("utf-8"))
        raw_features = payload.get("features", [])
        features: list[RawFeature] = []
        for feat in raw_features:
            geom_obj = feat.get("geometry")
            if not geom_obj:
                continue
            raw_props = feat.get("properties")
            if raw_props is not None and not isinstance(raw_props, dict):
                raise PIIViolationError("Refusing non-mapping GeoJSON feature properties")
            props = dict(raw_props or {})
            fid = feat.get("id")
            if isinstance(fid, (dict, list, tuple, set)):
                raise PIIViolationError(
                    f"Refusing non-scalar GeoJSON feature id of type {type(fid).__name__}"
                )
            features.append(
                RawFeature(
                    properties=props,
                    geometry=shape(geom_obj),
                    source_crs=default_crs,
                    feature_type=feature_type,
                    source_oid_hint=str(fid) if fid is not None else None,
                )
            )
        matched = _parse_optional_int(payload.get("numberMatched"))
        returned_parsed = _parse_optional_int(payload.get("numberReturned"))
        returned = returned_parsed if returned_parsed is not None else len(features)
        return WfsPage(features=features, number_matched=matched, number_returned=returned)

    # GML 3.2 / WFS 2.0 FeatureCollection XML
    root = ET.fromstring(content)
    if _strip_ns(root.tag) == "ExceptionReport":
        text = " ".join(t.strip() for t in root.itertext() if t.strip())
        raise AdapterError(f"WFS ExceptionReport: {text[:400]}")

    matched_attr = root.attrib.get("numberMatched")
    matched = int(matched_attr) if matched_attr and matched_attr.isdigit() else None
    returned_attr = root.attrib.get("numberReturned")

    features = []
    for member in root:
        if _strip_ns(member.tag).lower() not in ("member", "featuremember"):
            continue
        for feat_el in member:
            # Fail-closed Zero-PII check across EVERY element tag in the feature subtree
            # before flattening nested AAA/NAS elements or skipping external references.
            assert_no_pii_columns(_strip_ns(node.tag) for node in feat_el.iter())
            gml_id = None
            for k, v in feat_el.attrib.items():
                if _strip_ns(k) == "id":
                    gml_id = v
                    break
            gml_props: dict[str, Any] = {}
            geom: Polygon | MultiPolygon | None = None
            crs = default_crs
            for child in feat_el:
                cname = _strip_ns(child.tag)
                if cname.lower() in (
                    "geometrie",
                    "geom",
                    "shape",
                    "position",
                    "the_geom",
                    "geometry",
                ):
                    geom = _parse_gml_geometry(child)
                    crs = _extract_srs_from_gml(child, default_crs)
                elif len(child) > 0:
                    # Only search for nested geometry when no geometry has been found yet
                    nested_geom = _parse_gml_geometry(child) if geom is None else None
                    if nested_geom is not None:
                        geom = nested_geom
                        crs = _extract_srs_from_gml(child, default_crs)
                    elif child.text and child.text.strip():
                        gml_props[cname] = child.text.strip()
                    elif cname.lower() != "zeigtaufexternes":
                        # Extract nested AAA/NAS GML leaf fields (e.g. AX_Flurstuecksnummer/zaehler)
                        for leaf in child.iter():
                            if leaf is child or len(leaf) > 0:
                                continue
                            if leaf.text and leaf.text.strip():
                                lname = _strip_ns(leaf.tag)
                                gml_props.setdefault(lname, leaf.text.strip())
                elif child.text is not None:
                    gml_props[cname] = child.text.strip()

            if geom is not None:
                features.append(
                    RawFeature(
                        properties=gml_props,
                        geometry=geom,
                        source_crs=crs,
                        feature_type=feature_type or _strip_ns(feat_el.tag),
                        source_oid_hint=gml_id,
                    )
                )

    returned = int(returned_attr) if returned_attr and returned_attr.isdigit() else len(features)
    return WfsPage(features=features, number_matched=matched, number_returned=returned)


def _feature_dedup_key(feat: RawFeature) -> str:
    props_lower = {k.lower(): v for k, v in feat.properties.items()}
    for key in (
        "oid",
        "oi",
        "gml_id",
        "uuid",
        "objid",
        "objectid",
        "fid",
        "id",
        "idflurst",
        "flstkennz",
    ):
        val = props_lower.get(key)
        if val:
            return f"{feat.feature_type}:{key}:{val}"
    if feat.source_oid_hint:
        return f"{feat.feature_type}:hint:{feat.source_oid_hint}"
    geom_hash = hashlib.blake2b(feat.geometry.wkb, digest_size=16).hexdigest()
    return f"{feat.feature_type}:geom:{geom_hash}"


def _feature_dedup_digest(feat: RawFeature) -> bytes:
    """Compact 16-byte dedup token (~4x smaller in RAM than storing full key strings)."""
    return hashlib.blake2b(_feature_dedup_key(feat).encode("utf-8"), digest_size=16).digest()


def _bbox_in_crs(
    bbox_25832: tuple[float, float, float, float], target_crs: str
) -> tuple[float, float, float, float]:
    if target_crs.upper() == "EPSG:25832":
        return bbox_25832
    return _get_transformer("EPSG:25832", target_crs).transform_bounds(*bbox_25832, densify_pts=8)


def _probe_wfs_capabilities(
    adapter: SourceAdapter, *, layer_cfg: LayerSourceConfig
) -> dict[str, Any]:
    if not layer_cfg.url:
        return {"ok": False, "detail": "No URL configured"}
    auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
    with build_http_client(
        timeout_s=adapter.timeout_s,
        user_agent=adapter.user_agent,
        auth=auth,
        transport=adapter.transport,
    ) as client:
        resp = client.get(
            layer_cfg.url,
            params={"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetCapabilities"},
        )
        return {
            "ok": is_ogc_capabilities_ok(resp),
            "status_code": resp.status_code,
            "url": layer_cfg.url,
        }


class PagedWfsAdapter(SourceAdapter):
    """WFS 2.0 adapter using native startIndex + count pagination (ImplementsResultPaging=TRUE)."""

    def __init__(
        self,
        *,
        page_size: int = 10_000,
        max_pages: int | None = None,
        max_features: int | None = None,
        max_http_workers: int = 4,
        prefer_json: bool = True,
        timeout_s: float = 60.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.page_size = page_size
        self.max_pages = max_pages
        self.max_features = max_features
        self.max_http_workers = max(1, max_http_workers)
        self.prefer_json = prefer_json

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        if not layer_cfg.url:
            raise AdapterError(f"PagedWfsAdapter requires url for {land_code}/{layer}")
        feature_types = layer_cfg.feature_types_list()
        if not feature_types:
            raise AdapterError(f"PagedWfsAdapter requires feature_type for {land_code}/{layer}")

        effective_count = min(self.page_size, layer_cfg.count_default or self.page_size)
        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        yielded_total = 0
        url = layer_cfg.url
        http_workers = 1 if self.transport is not None else self.max_http_workers

        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:

            def _fetch_page(
                ftype: str, si: int, count: int, use_json_flag: bool
            ) -> tuple[WfsPage, bool]:
                params: dict[str, str | int] = {
                    "SERVICE": "WFS",
                    "VERSION": "2.0.0",
                    "REQUEST": "GetFeature",
                    "TYPENAMES": ftype,
                    "COUNT": count,
                    "STARTINDEX": si,
                    "SRSNAME": state_cfg.native_crs,
                }
                if use_json_flag:
                    params["OUTPUTFORMAT"] = "application/json"
                resp = get_with_retry(client, url, params=params)
                if use_json_flag and (
                    resp.status_code >= 400 or not resp.content.lstrip().startswith(b"{")
                ):
                    # Server does not support GeoJSON (e.g. BW/SL/RP GML 3.2) -> fallback to GML
                    use_json_flag = False
                    params.pop("OUTPUTFORMAT", None)
                    resp = get_with_retry(client, url, params=params)
                resp.raise_for_status()
                page = parse_wfs_response(
                    resp.content,
                    default_crs=state_cfg.native_crs,
                    feature_type=ftype,
                    content_type=resp.headers.get("content-type", ""),
                )
                return page, use_json_flag

            for ftype in feature_types:
                start_index = 0
                use_json = self.prefer_json
                page_num = 0
                known_matched: int | None = None
                first_page = True

                with ThreadPoolExecutor(max_workers=http_workers) as pool:
                    while self.max_pages is None or page_num < self.max_pages:
                        remaining = (
                            self.max_features - yielded_total
                            if self.max_features is not None
                            else None
                        )
                        if remaining is not None and remaining <= 0:
                            return

                        # Probe page 0 sequentially to lock GeoJSON vs GML and read numberMatched.
                        wave_pages = 1 if (first_page or http_workers == 1) else http_workers
                        if self.max_pages is not None:
                            wave_pages = min(wave_pages, self.max_pages - page_num)
                        if wave_pages <= 0:
                            break

                        req_specs: list[tuple[int, int]] = []
                        cursor = start_index
                        rem_budget = remaining
                        for _ in range(wave_pages):
                            if known_matched is not None and cursor >= known_matched:
                                break
                            if rem_budget is not None and rem_budget <= 0:
                                break
                            req_count = (
                                min(effective_count, rem_budget)
                                if rem_budget is not None
                                else effective_count
                            )
                            req_specs.append((cursor, req_count))
                            cursor += req_count
                            if rem_budget is not None:
                                rem_budget -= req_count
                        if not req_specs:
                            break

                        if len(req_specs) == 1:
                            si0, cnt0 = req_specs[0]
                            p0, use_json = _fetch_page(ftype, si0, cnt0, use_json)
                            wave_results = [(cnt0, p0)]
                        else:
                            fetched = list(
                                pool.map(
                                    lambda sp, ft=ftype, uj=use_json: _fetch_page(
                                        ft, sp[0], sp[1], uj
                                    ),
                                    req_specs,
                                )
                            )
                            wave_results = [
                                (req_specs[i][1], fetched[i][0]) for i in range(len(req_specs))
                            ]
                            if any(not item[1] for item in fetched):
                                use_json = False

                        was_first = first_page
                        first_page = False
                        done_ftype = False
                        for req_count, page in wave_results:
                            page_num += 1
                            if page.number_matched is not None:
                                known_matched = page.number_matched
                            for feat in page.features:
                                yield feat
                                yielded_total += 1
                                if (
                                    self.max_features is not None
                                    and yielded_total >= self.max_features
                                ):
                                    return
                            returned = page.number_returned
                            start_index += returned
                            if returned == 0:
                                if known_matched is not None and start_index < known_matched:
                                    raise AdapterError(
                                        f"WFS paging for {land_code}/{layer} ({ftype}) terminated "
                                        f"prematurely: received {start_index} of {known_matched} "
                                        "matched features"
                                    )
                                done_ftype = True
                                break
                            if known_matched is not None:
                                if start_index >= known_matched:
                                    done_ftype = True
                                    break
                                if returned < req_count:
                                    # Server enforced a lower internal page cap than COUNT ->
                                    # tighten step and re-align next wave to exact start_index.
                                    effective_count = returned
                                    break
                            elif returned < req_count:
                                if was_first and returned > 0:
                                    # Unknown total + short page 0 may be an undeclared server cap
                                    # (e.g. 5,000 when COUNT=10,000): tighten step and probe next
                                    # page; an empty page 1 exits cleanly without truncating.
                                    effective_count = returned
                                    break
                                done_ftype = True
                                break
                        if done_ftype:
                            break

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        return _probe_wfs_capabilities(self, layer_cfg=layer_cfg)


class QuadtreeWfsAdapter(SourceAdapter):
    """Adaptive spatial quadtree WFS 2.0 adapter for servers with ImplementsResultPaging=FALSE.

    Splits a bounding box into 4 quadrants whenever:
      - numberReturned >= split_ratio * count_cap, OR
      - numberMatched > numberReturned, OR
      - upstream returns HTTP 5xx / timeout on an oversized bbox.
    Deduplicates border-straddling polygons by (source_oid / logical key).
    """

    def __init__(
        self,
        *,
        default_count_cap: int = 10_000,
        split_ratio: float = 0.90,
        max_depth: int = 10,
        max_features: int | None = None,
        max_http_workers: int = 4,
        timeout_s: float = 60.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.default_count_cap = default_count_cap
        self.split_ratio = split_ratio
        self.max_depth = max_depth
        self.max_features = max_features
        self.max_http_workers = max(1, max_http_workers)

    @staticmethod
    def split_bbox(
        bbox: tuple[float, float, float, float],
    ) -> list[tuple[float, float, float, float]]:
        minx, miny, maxx, maxy = bbox
        midx = (minx + maxx) / 2.0
        midy = (miny + maxy) / 2.0
        return [
            (minx, miny, midx, midy),
            (midx, miny, maxx, midy),
            (minx, midy, midx, maxy),
            (midx, midy, maxx, maxy),
        ]

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        if not layer_cfg.url:
            raise AdapterError(f"QuadtreeWfsAdapter requires url for {land_code}/{layer}")
        feature_types = layer_cfg.feature_types_list()
        if not feature_types:
            raise AdapterError(f"QuadtreeWfsAdapter requires feature_type for {land_code}/{layer}")

        count_cap = layer_cfg.count_default or self.default_count_cap
        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        seen_keys: set[bytes] = set()
        yielded = 0

        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            native_bbox = _bbox_in_crs(state_cfg.bbox_25832, state_cfg.native_crs)
            http_workers = 1 if self.transport is not None else self.max_http_workers
            assert layer_cfg.url is not None
            url = layer_cfg.url

            def _fetch_tile(
                ftype: str, bbox: tuple[float, float, float, float], depth: int
            ) -> tuple[tuple[float, float, float, float], int, bool, WfsPage | None]:
                minx, miny, maxx, maxy = bbox
                params: dict[str, str | int] = {
                    "SERVICE": "WFS",
                    "VERSION": "2.0.0",
                    "REQUEST": "GetFeature",
                    "TYPENAMES": ftype,
                    "BBOX": f"{minx},{miny},{maxx},{maxy},{state_cfg.native_crs}",
                    "SRSNAME": state_cfg.native_crs,
                }
                if layer_cfg.count_default:
                    params["COUNT"] = layer_cfg.count_default
                try:
                    resp = client.get(url, params=params)
                    if resp.status_code >= 500:
                        return bbox, depth, True, None
                    resp.raise_for_status()
                    page = parse_wfs_response(
                        resp.content,
                        default_crs=state_cfg.native_crs,
                        feature_type=ftype,
                        content_type=resp.headers.get("content-type", ""),
                    )
                    threshold = max(2, math.ceil(count_cap * self.split_ratio))
                    hit_cap = page.number_returned >= threshold
                    truncated = (
                        page.number_matched is not None
                        and page.number_matched > page.number_returned
                    )
                    return bbox, depth, (hit_cap or truncated), page
                except httpx.TimeoutException, httpx.TransportError:
                    return bbox, depth, True, None

            for ftype in feature_types:
                stack: list[tuple[tuple[float, float, float, float], int]] = [(native_bbox, 0)]
                with ThreadPoolExecutor(max_workers=http_workers) as pool:
                    while stack:
                        batch_n = 1 if http_workers == 1 else min(http_workers, len(stack))
                        wave = [stack.pop() for _ in range(batch_n)]
                        if len(wave) == 1:
                            results = [_fetch_tile(ftype, wave[0][0], wave[0][1])]
                        else:
                            results = list(
                                pool.map(
                                    lambda item, ft=ftype: _fetch_tile(ft, item[0], item[1]), wave
                                )
                            )

                        for bbox, depth, need_split, page in results:
                            if need_split:
                                if depth >= self.max_depth:
                                    raise AdapterError(
                                        f"QuadtreeWfsAdapter reached max_depth={self.max_depth} "
                                        f"for {land_code}/{layer} at bbox={bbox}"
                                    )
                                for child_bbox in reversed(self.split_bbox(bbox)):
                                    stack.append((child_bbox, depth + 1))
                                continue

                            if page is not None:
                                for feat in page.features:
                                    digest = _feature_dedup_digest(feat)
                                    if digest not in seen_keys:
                                        seen_keys.add(digest)
                                        yield feat
                                        yielded += 1
                                        if (
                                            self.max_features is not None
                                            and yielded >= self.max_features
                                        ):
                                            return

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        return _probe_wfs_capabilities(self, layer_cfg=layer_cfg)


class LiveWfsProxyAdapter(SourceAdapter):
    """Bounded-extent live WFS proxy used in lite profile (rejects oversized bboxes)."""

    def __init__(
        self,
        *,
        max_bbox_km2: float = 25.0,
        timeout_s: float = 20.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_bbox_km2 = max_bbox_km2

    def fetch_bbox(
        self,
        *,
        bbox_25832: tuple[float, float, float, float],
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        limit: int = 500,
    ) -> list[RawFeature]:
        minx, miny, maxx, maxy = bbox_25832
        if maxx <= minx or maxy <= miny:
            raise AdapterError(f"Invalid bbox: {bbox_25832}")
        area_km2 = ((maxx - minx) * (maxy - miny)) / 1_000_000.0
        if area_km2 > self.max_bbox_km2:
            raise BBoxTooLargeError(
                f"Requested bbox area {area_km2:.2f} km² exceeds live proxy cap "
                f"of {self.max_bbox_km2:.2f} km² (zoom in to avoid upstream WFS truncation)."
            )

        wfs_url = (
            layer_cfg.fallback_source
            if (layer_cfg.fallback_source and layer_cfg.fallback_source.startswith("http"))
            else layer_cfg.url
        )
        if not wfs_url or not wfs_url.startswith("http"):
            raise AdapterError(f"No live WFS endpoint available for {land_code}/{layer}")

        feature_types = layer_cfg.feature_types_list()
        if not feature_types:
            raise AdapterError(f"No feature_type configured for {land_code}/{layer}")

        n_minx, n_miny, n_maxx, n_maxy = _bbox_in_crs(bbox_25832, state_cfg.native_crs)
        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        results: list[RawFeature] = []
        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            for ftype in feature_types:
                params: dict[str, str | int] = {
                    "SERVICE": "WFS",
                    "VERSION": "2.0.0",
                    "REQUEST": "GetFeature",
                    "TYPENAMES": ftype,
                    "BBOX": f"{n_minx},{n_miny},{n_maxx},{n_maxy},{state_cfg.native_crs}",
                    "COUNT": limit,
                    "SRSNAME": state_cfg.native_crs,
                }
                resp = client.get(wfs_url, params=params)
                resp.raise_for_status()
                page = parse_wfs_response(
                    resp.content,
                    default_crs=state_cfg.native_crs,
                    feature_type=ftype,
                    content_type=resp.headers.get("content-type", ""),
                )
                results.extend(page.features)
        return results[:limit]

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        yield from self.fetch_bbox(
            bbox_25832=state_cfg.bbox_25832,
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
        )
