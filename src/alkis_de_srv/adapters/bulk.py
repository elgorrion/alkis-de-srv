"""Bulk & file-based adapters: BulkGpkgIndex, BulkShpZip, AtomStoredQuery, LocalOgr."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pyogrio
from shapely import from_wkb

from alkis_de_srv.adapters.base import (
    AdapterError,
    FetchBatch,
    FetchStream,
    SourceAdapter,
    build_http_client,
    get_with_retry,
    is_ogc_capabilities_ok,
    resolve_basic_auth,
)
from alkis_de_srv.adapters.wfs import parse_wfs_response
from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.models import LayerName, RawFeature

_HREF_ZIP_RE = re.compile(r'href=["\']([^"\']+\.zip)["\']', re.IGNORECASE)
_KML_ZIP_RE = re.compile(r"https?://[^\s<>\"']+\.zip", re.IGNORECASE)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_STAC_DATE_SUFFIX_RE = re.compile(r"^(.+?)_(\d{6,8})$")

_LAYER_MATCH_HINTS: dict[LayerName, tuple[str, ...]] = {
    LayerName.FLURSTUECKE: ("flurst", "parcel"),
    LayerName.GEBAEUDE: ("gebaeud", "gebaued", "bauwerk", "hausumr", "hu_"),
    LayerName.NUTZUNG: ("nutzung", "tn_", "tatsaech"),
    LayerName.KATASTERBEZIRKE: ("kataster", "gemarkung", "flur"),
    LayerName.VERWALTUNGSEINHEITEN: (
        "verwaltung",
        "gemeinde",
        "kreis",
        "vg250_gem",
        "vg250_krs",
        "vg250_rbz",
        "vg250_lan",
    ),
}

_LAYER_EXCLUDE_HINTS: dict[LayerName, tuple[str, ...]] = {
    LayerName.FLURSTUECKE: ("punkt", "nutzung"),
    LayerName.GEBAEUDE: ("bauwerke_p", "bauwerke_l"),
    LayerName.NUTZUNG: ("nutzungflurst",),
    LayerName.KATASTERBEZIRKE: ("flurst",),
    LayerName.VERWALTUNGSEINHEITEN: (
        "v_vg250",
        "v_vz250",
        "vg250_sta",
        "vg250_vwg",
        "vg250_li",
        "vg250_pk",
    ),
}


def _name_matches_layer(name: str, target_layer: LayerName) -> bool:
    low = name.lower()
    hints = _LAYER_MATCH_HINTS[target_layer]
    excludes = _LAYER_EXCLUDE_HINTS[target_layer]
    return any(h in low for h in hints) and not any(ex in low for ex in excludes)


def _select_ogr_layers(path: Path, target_layer: LayerName) -> list[str]:
    available = [str(row[0]) for row in pyogrio.list_layers(path)]
    if len(available) <= 1:
        return available
    matched = [name for name in available if _name_matches_layer(name, target_layer)]
    return matched if matched else available


def read_ogr_path(
    path: Path,
    *,
    target_layer: LayerName,
    default_crs: str = "EPSG:25832",
    layer_names: list[str] | None = None,
    max_features: int | None = None,
    chunk_size: int = 50_000,
) -> Iterator[RawFeature]:
    """Stream features in bounded chunks from a local GPKG/SHP/GML/GeoJSON file via pyogrio."""
    chosen = layer_names or _select_ogr_layers(path, target_layer)
    emitted = 0
    for ogr_layer in chosen:
        offset = 0
        while True:
            remaining = (max_features - emitted) if max_features is not None else None
            if remaining is not None and remaining <= 0:
                return
            read_limit = min(chunk_size, remaining) if remaining is not None else chunk_size
            meta, fids, geometry_wkb, field_data = pyogrio.raw.read(
                str(path),
                layer=ogr_layer,
                skip_features=offset,
                max_features=read_limit,
            )
            crs_str = meta.get("crs") or default_crs
            fields: list[str] = list(meta.get("fields", []))
            count = len(geometry_wkb)
            if count == 0:
                break
            for idx in range(count):
                wkb_bytes = geometry_wkb[idx]
                if wkb_bytes is None:
                    continue
                geom = from_wkb(wkb_bytes)
                props: dict[str, Any] = {}
                for col_idx, col_name in enumerate(fields):
                    val = field_data[col_idx][idx]
                    if hasattr(val, "item"):
                        val = val.item()
                    props[col_name] = val
                if fids is not None and len(fids) > idx:
                    fid = f"{path.stem}:{ogr_layer}:{fids[idx]}"
                else:
                    fid = f"{path.stem}:{ogr_layer}:{offset + idx}"
                yield RawFeature(
                    properties=props,
                    geometry=geom,
                    source_crs=str(crs_str),
                    feature_type=ogr_layer,
                    source_oid_hint=fid,
                )
                emitted += 1
                if max_features is not None and emitted >= max_features:
                    return
            offset += count
            if count < read_limit:
                break


def read_zip_archive(
    zip_path: Path,
    *,
    target_layer: LayerName,
    default_crs: str = "EPSG:25832",
    max_features: int | None = None,
) -> Iterator[RawFeature]:
    """Extract supported vector datasets (.gpkg, .shp, .gml) from a ZIP archive and stream them."""
    with tempfile.TemporaryDirectory(prefix="alkis_zip_") as tmpdir:
        tmp = Path(tmpdir)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp)
        candidates = sorted(
            p
            for p in tmp.rglob("*")
            if p.is_file() and p.suffix.lower() in (".gpkg", ".shp", ".gml", ".geojson")
        )
        if len(candidates) > 1:
            filtered = [p for p in candidates if _name_matches_layer(p.stem, target_layer)]
            if filtered:
                candidates = filtered
        emitted = 0
        for candidate in candidates:
            remaining = (max_features - emitted) if max_features is not None else None
            if remaining is not None and remaining <= 0:
                return
            for feat in read_ogr_path(
                candidate,
                target_layer=target_layer,
                default_crs=default_crs,
                max_features=remaining,
            ):
                yield feat
                emitted += 1
                if max_features is not None and emitted >= max_features:
                    return


def discover_bulk_urls(
    index_url: str,
    content: bytes,
    content_type: str = "",
) -> list[str]:
    """Extract downloadable GPKG/SHP/ZIP URLs from NRW JSON index, NI STAC JSON, KML, or HTML."""
    lower_ct = content_type.lower()
    lower_url = index_url.lower()
    if lower_url.endswith((".gpkg", ".zip")):
        return [index_url]

    text = content.decode("utf-8", errors="replace")
    if "json" in lower_ct or text.lstrip().startswith("{"):
        import json

        data = json.loads(text)
        urls: list[str] = []
        # STAC FeatureCollection (Niedersachsen): keep latest dated snapshot per series + 1 asset
        if isinstance(data, dict) and "features" in data:
            series_best: dict[str, tuple[str, str, str]] = {}
            ordered_keys: list[str] = []
            for idx, feat in enumerate(data.get("features", [])):
                assets = feat.get("assets") or {}
                candidates = [
                    urljoin(index_url, asset["href"])
                    for asset in assets.values()
                    if isinstance(asset.get("href"), str)
                    and asset["href"].lower().endswith((".gpkg", ".zip"))
                ]
                if not candidates:
                    continue
                gpkg_first = [u for u in candidates if u.lower().endswith(".gpkg")]
                chosen = gpkg_first[0] if gpkg_first else candidates[0]
                item_id = str(feat.get("id") or f"item_{idx}")
                dt_str = str((feat.get("properties") or {}).get("datetime") or "")
                m = _STAC_DATE_SUFFIX_RE.match(item_id)
                series_key = m.group(1) if m else item_id
                rank = (dt_str, item_id, chosen)
                if series_key not in series_best:
                    ordered_keys.append(series_key)
                    series_best[series_key] = rank
                elif rank[:2] > series_best[series_key][:2]:
                    series_best[series_key] = rank
            urls.extend(series_best[k][2] for k in ordered_keys)
        # NRW index.json: datasets -> files -> name (sort smallest-first when size is present)
        elif isinstance(data, dict) and "datasets" in data:
            sized_urls: list[tuple[int, str]] = []
            for ds in data.get("datasets", []):
                for fobj in ds.get("files", []):
                    name = fobj.get("name")
                    if isinstance(name, str) and name.lower().endswith((".zip", ".gpkg")):
                        raw_size = fobj.get("size", 0)
                        try:
                            sz = int(raw_size)
                        except TypeError, ValueError:
                            sz = 0
                        sized_urls.append((sz, urljoin(index_url, name)))
            sized_urls.sort(key=lambda item: item[0])
            urls.extend(u for _, u in sized_urls)
        return list(dict.fromkeys(urls))

    # KML (Bavaria Hausumringe 091..097)
    if "kml" in lower_ct or "kml" in lower_url or "<kml" in text.lower():
        return list(dict.fromkeys(_KML_ZIP_RE.findall(text)))

    # HTML directory listing (Brandenburg)
    hrefs = _HREF_ZIP_RE.findall(text)
    return list(dict.fromkeys(urljoin(index_url, h) for h in hrefs))


def _normalize_version_token(token: str | None) -> str | None:
    """Normalize both typed tokens and legacy untyped validators from earlier revisions."""
    if not token:
        return None
    if token.startswith(("etag:", "lm:", "sha256:")):
        return token
    if _HEX64_RE.match(token):
        return f"sha256:{token.lower()}"
    try:
        parsedate_to_datetime(token)
    except TypeError, ValueError:
        return f"etag:{token}"
    return f"lm:{token}"


def _conditional_headers_for_token(token: str | None) -> dict[str, str]:
    norm = _normalize_version_token(token)
    if not norm:
        return {}
    if norm.startswith("etag:"):
        return {"If-None-Match": norm[5:]}
    if norm.startswith("lm:"):
        return {"If-Modified-Since": norm[3:]}
    return {}


def _response_version_token(resp: httpx.Response, *, content_sha256: str | None = None) -> str:
    if etag := resp.headers.get("etag"):
        return f"etag:{etag}"
    if lm := resp.headers.get("last-modified"):
        return f"lm:{lm}"
    digest = (
        content_sha256
        if content_sha256 is not None
        else hashlib.sha256(resp.content).hexdigest()
    )
    return f"sha256:{digest}"


class BulkGpkgIndexAdapter(SourceAdapter):
    """Streams GPKG or GPKG-in-ZIP archives with index + per-archive ETag/Last-Modified caching."""

    def __init__(
        self,
        *,
        max_archives: int | None = None,
        max_features: int | None = None,
        cache_dir: Path | None = None,
        timeout_s: float = 120.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_archives = max_archives
        self.max_features = max_features
        self.cache_dir = cache_dir

    def _fetch_archive_with_cache(
        self,
        client: httpx.Client,
        archive_url: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[Path | None, Path | None, bytes | None, str]:
        """Stream archive_url into cache_dir using ETag/Last-Modified without buffering in RAM.

        Returns (cached_data_path, cached_meta_path, raw_bytes_or_none, version_token).
        """
        if self.cache_dir is None:
            resp = client.get(archive_url, headers=extra_headers or {})
            resp.raise_for_status()
            return None, None, resp.content, _response_version_token(resp)

        self.cache_dir.mkdir(parents=True, exist_ok=True)
        url_hash = hashlib.sha256(archive_url.encode("utf-8")).hexdigest()[:16]
        suffix = Path(archive_url.split("?", 1)[0]).suffix.lower() or ".zip"
        data_path = self.cache_dir / f"{url_hash}{suffix}"
        meta_path = self.cache_dir / f"{url_hash}.meta.json"

        req_headers: dict[str, str] = dict(extra_headers or {})
        cached_meta: dict[str, str] = {}
        if data_path.exists() and meta_path.exists():
            try:
                cached_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except OSError, ValueError:
                cached_meta = {}
            if cached_meta.get("etag"):
                req_headers["If-None-Match"] = cached_meta["etag"]
            if cached_meta.get("last_modified"):
                req_headers["If-Modified-Since"] = cached_meta["last_modified"]

        with client.stream("GET", archive_url, headers=req_headers) as resp:
            if resp.status_code == 304 and data_path.exists():
                if cached_meta.get("etag"):
                    token = f"etag:{cached_meta['etag']}"
                elif cached_meta.get("last_modified"):
                    token = f"lm:{cached_meta['last_modified']}"
                else:
                    token = f"sha256:{cached_meta.get('sha256', '')}"
                return data_path, meta_path, None, token

            resp.raise_for_status()
            tmp_path = data_path.with_suffix(f"{suffix}.tmp")
            hasher = hashlib.sha256()
            try:
                with tmp_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        fh.write(chunk)
                        hasher.update(chunk)
                tmp_path.replace(data_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            content_hash = hasher.hexdigest()
            new_meta = {
                "url": archive_url,
                "etag": resp.headers.get("etag", ""),
                "last_modified": resp.headers.get("last-modified", ""),
                "sha256": content_hash,
            }
            meta_path.write_text(json.dumps(new_meta), encoding="utf-8")
            token = _response_version_token(resp, content_sha256=content_hash)
            return data_path, meta_path, None, token

    def open_stream(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> FetchStream:
        """Discover/download archives into disk cache and yield features lazily."""
        if not layer_cfg.url:
            raise AdapterError(f"BulkGpkgIndexAdapter requires url for {land_code}/{layer}")

        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        headers = _conditional_headers_for_token(previous_etag)
        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            if layer_cfg.url.lower().endswith((".gpkg", ".zip")):
                suffix = Path(layer_cfg.url.split("?", 1)[0]).suffix.lower() or ".gpkg"
                if self.cache_dir is not None:
                    c_path, m_path, _, token = self._fetch_archive_with_cache(
                        client, layer_cfg.url
                    )
                    c_paths = [p for p in (c_path, m_path) if p is not None]
                    if previous_etag and token == _normalize_version_token(previous_etag):
                        return FetchStream(
                            features=iter(()),
                            skipped_unchanged=True,
                            etag_or_hash=token,
                            cached_paths=c_paths,
                        )
                    entries: list[tuple[Path | None, bytes | None, str]] = [
                        (c_path, None, suffix)
                    ]
                    return FetchStream(
                        features=self._iter_entries(
                            entries, layer=layer, native_crs=state_cfg.native_crs
                        ),
                        etag_or_hash=token,
                        cached_paths=c_paths,
                    )

                resp = client.get(layer_cfg.url, headers=headers)
                if resp.status_code == 304:
                    return FetchStream(
                        features=iter(()),
                        skipped_unchanged=True,
                        etag_or_hash=_normalize_version_token(previous_etag),
                    )
                resp.raise_for_status()
                token = _response_version_token(resp)
                if previous_etag and token == _normalize_version_token(previous_etag):
                    return FetchStream(
                        features=iter(()), skipped_unchanged=True, etag_or_hash=token
                    )
                entries = [(None, resp.content, suffix)]
                return FetchStream(
                    features=self._iter_entries(
                        entries, layer=layer, native_crs=state_cfg.native_crs
                    ),
                    etag_or_hash=token,
                )

            urls: list[str] = []
            seen_index_pages: set[str] = set()
            next_index_url: str | None = layer_cfg.url
            while next_index_url and next_index_url not in seen_index_pages:
                seen_index_pages.add(next_index_url)
                idx_resp = client.get(next_index_url)
                idx_resp.raise_for_status()
                ct = idx_resp.headers.get("content-type", "")
                urls.extend(discover_bulk_urls(next_index_url, idx_resp.content, ct))
                next_index_url = self._next_stac_page_url(next_index_url, idx_resp.content, ct)
            urls = list(dict.fromkeys(urls))
            if not urls:
                raise AdapterError(
                    f"Bulk index at {layer_cfg.url} returned 0 archive URLs for {land_code}/{layer}"
                )
            if self.max_archives is not None:
                urls = urls[: self.max_archives]

            archive_entries: list[tuple[Path | None, bytes | None, str]] = []
            archive_tokens: list[str] = []
            cached_paths: list[Path] = []
            for archive_url in urls:
                suffix = Path(archive_url.split("?", 1)[0]).suffix.lower() or ".zip"
                c_path, m_path, c_bytes, token = self._fetch_archive_with_cache(client, archive_url)
                archive_entries.append((c_path, c_bytes, suffix))
                archive_tokens.append(f"{archive_url}={token}")
                if c_path is not None:
                    cached_paths.append(c_path)
                if m_path is not None:
                    cached_paths.append(m_path)

            combined_etag = (
                "sha256:" + hashlib.sha256("\n".join(archive_tokens).encode("utf-8")).hexdigest()
            )
            if previous_etag and combined_etag == _normalize_version_token(previous_etag):
                return FetchStream(
                    features=iter(()),
                    skipped_unchanged=True,
                    etag_or_hash=combined_etag,
                    cached_paths=cached_paths,
                )

            return FetchStream(
                features=self._iter_entries(
                    archive_entries, layer=layer, native_crs=state_cfg.native_crs
                ),
                etag_or_hash=combined_etag,
                cached_paths=cached_paths,
            )

    def _iter_entries(
        self,
        archive_entries: list[tuple[Path | None, bytes | None, str]],
        *,
        layer: LayerName,
        native_crs: str,
    ) -> Iterator[RawFeature]:
        emitted = 0
        for c_path, c_bytes, suffix in archive_entries:
            remaining = (self.max_features - emitted) if self.max_features is not None else None
            if remaining is not None and remaining <= 0:
                return
            if c_path is not None:
                stream = (
                    read_zip_archive(
                        c_path,
                        target_layer=layer,
                        default_crs=native_crs,
                        max_features=remaining,
                    )
                    if suffix == ".zip"
                    else read_ogr_path(
                        c_path,
                        target_layer=layer,
                        default_crs=native_crs,
                        max_features=remaining,
                    )
                )
            else:
                assert c_bytes is not None
                stream = self._read_downloaded_bytes(
                    c_bytes,
                    suffix=suffix,
                    layer=layer,
                    default_crs=native_crs,
                    max_features=remaining,
                )
            for feat in stream:
                yield feat
                emitted += 1
                if self.max_features is not None and emitted >= self.max_features:
                    return

    def fetch_all(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> FetchBatch:
        stream = self.open_stream(
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            previous_etag=previous_etag,
        )
        if stream.skipped_unchanged:
            return FetchBatch(
                skipped_unchanged=True,
                etag_or_hash=stream.etag_or_hash,
                cached_paths=stream.cached_paths,
            )
        return FetchBatch(
            features=list(stream.features),
            etag_or_hash=stream.etag_or_hash,
            cached_paths=stream.cached_paths,
        )

    @staticmethod
    def _next_stac_page_url(current_url: str, content: bytes, content_type: str) -> str | None:
        if "json" not in content_type.lower() and not content.lstrip().startswith(b"{"):
            return None
        try:
            data = json.loads(content.decode("utf-8", errors="replace"))
        except ValueError:
            return None
        if not isinstance(data, dict) or "features" not in data:
            return None
        for link in data.get("links") or []:
            if isinstance(link, dict) and link.get("rel") == "next":
                href = link.get("href")
                if isinstance(href, str) and href:
                    return urljoin(current_url, href)
        return None

    def _collect_bounded(self, stream: Iterator[RawFeature]) -> list[RawFeature]:
        if self.max_features is None:
            return list(stream)
        out: list[RawFeature] = []
        for feat in stream:
            out.append(feat)
            if len(out) >= self.max_features:
                break
        return out

    @staticmethod
    def _read_downloaded_bytes(
        payload: bytes,
        *,
        suffix: str,
        layer: LayerName,
        default_crs: str,
        max_features: int | None = None,
    ) -> Iterator[RawFeature]:
        with tempfile.TemporaryDirectory(prefix="alkis_dl_") as tmpdir:
            file_path = Path(tmpdir) / f"dataset{suffix}"
            file_path.write_bytes(payload)
            if suffix == ".zip":
                yield from read_zip_archive(
                    file_path,
                    target_layer=layer,
                    default_crs=default_crs,
                    max_features=max_features,
                )
            else:
                yield from read_ogr_path(
                    file_path,
                    target_layer=layer,
                    default_crs=default_crs,
                    max_features=max_features,
                )

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        yield from self.fetch_all(
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            previous_etag=previous_etag,
        ).features


class BulkShpZipAdapter(BulkGpkgIndexAdapter):
    """Streams Shapefile ZIPs from directory listings, Bavaria KML index, or direct ZIP URL."""


_ATOM_LAYER_QUERY_HINTS: dict[LayerName, tuple[tuple[str, ...], tuple[str, ...]]] = {
    LayerName.FLURSTUECKE: (("getflstbygemeinde", "flurstueck"), ("flstpunkt", "nutzungflurst")),
    LayerName.GEBAEUDE: (("getgebbygemeinde", "gebaeude"), ()),
    LayerName.NUTZUNG: (("getnutzungfromgem", "nutzung"), ("nutzungflurst",)),
    LayerName.KATASTERBEZIRKE: (("getkatasterbezirk", "katasterbezirk"), ()),
    LayerName.VERWALTUNGSEINHEITEN: (("getverwaltungseinheit", "verwaltungseinheit"), ()),
}


class AtomStoredQueryAdapter(SourceAdapter):
    """Parses 1- or 2-level OGC Predefined ATOM feeds (e.g. SH) and fetches StoredQuery slices."""

    def __init__(
        self,
        *,
        max_archives: int | None = None,
        max_features: int | None = None,
        timeout_s: float = 60.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_archives = max_archives
        self.max_features = max_features

    @staticmethod
    def parse_child_feed_links(xml_bytes: bytes) -> list[str]:
        """Extract child dataset ATOM feed URLs (rel='alternate', type='application/atom+xml')."""
        root = ET.fromstring(xml_bytes)
        links: list[str] = []
        for elem in root.iter():
            if elem.tag.split("}", 1)[-1].lower() != "link":
                continue
            href = elem.attrib.get("href")
            rel = elem.attrib.get("rel", "").lower()
            ltype = elem.attrib.get("type", "").lower()
            if href and rel == "alternate" and "atom+xml" in ltype:
                links.append(href)
        return list(dict.fromkeys(links))

    @staticmethod
    def parse_atom_links(
        xml_bytes: bytes,
        *,
        layer: LayerName | None = None,
        strict_layer: bool = False,
    ) -> list[str]:
        root = ET.fromstring(xml_bytes)
        links: list[str] = []
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1].lower()
            if tag == "link":
                href = elem.attrib.get("href")
                rel = elem.attrib.get("rel", "alternate").lower()
                if (
                    href
                    and rel in ("alternate", "section", "enclosure")
                    and "getfeature" in href.lower()
                ):
                    links.append(href)
        if not links:
            for elem in root.iter():
                tag = elem.tag.split("}", 1)[-1].lower()
                if tag == "link" and elem.attrib.get("href"):
                    href = elem.attrib["href"]
                    rel = elem.attrib.get("rel", "").lower()
                    if (
                        rel in ("alternate", "section", "enclosure")
                        and href.startswith("http")
                        and not href.endswith(".xml")
                    ):
                        links.append(href)
        unique_links = list(dict.fromkeys(links))
        if layer is None or not unique_links:
            return unique_links
        includes, excludes = _ATOM_LAYER_QUERY_HINTS[layer]
        other_layer_hints = tuple(
            h
            for other_layer, (inc, _) in _ATOM_LAYER_QUERY_HINTS.items()
            if other_layer != layer
            for h in inc
        )
        matched = [
            u
            for u in unique_links
            if any(h in u.lower() for h in includes) and not any(ex in u.lower() for ex in excludes)
        ]
        if matched or strict_layer:
            return matched
        # Single-level feeds with generic query IDs (e.g. urn:sh:muni1): drop explicit exclusions
        # and links clearly belonging to other layers, never falling back to excluded queries.
        return [
            u
            for u in unique_links
            if not any(ex in u.lower() for ex in excludes)
            and not any(h in u.lower() for h in other_layer_hints)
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
        feed_url = layer_cfg.derived_from or layer_cfg.url
        if not feed_url:
            raise AdapterError(
                f"AtomStoredQueryAdapter requires derived_from or url for {land_code}/{layer}"
            )

        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            feed_resp = get_with_retry(client, feed_url)
            feed_resp.raise_for_status()
            child_feeds = self.parse_child_feed_links(feed_resp.content)
            if child_feeds:
                if self.max_archives is not None:
                    child_feeds = child_feeds[: self.max_archives]
                query_links: list[str] = []
                for child_url in child_feeds:
                    child_resp = get_with_retry(client, child_url)
                    child_resp.raise_for_status()
                    query_links.extend(
                        self.parse_atom_links(child_resp.content, layer=layer, strict_layer=True)
                    )
                links = list(dict.fromkeys(query_links))
            else:
                links = self.parse_atom_links(feed_resp.content, layer=layer)
                if self.max_archives is not None:
                    links = links[: self.max_archives]

            emitted = 0
            for link in links:
                resp = get_with_retry(client, link)
                resp.raise_for_status()
                page = parse_wfs_response(
                    resp.content,
                    default_crs=state_cfg.native_crs,
                    feature_type=layer_cfg.feature_type,
                    content_type=resp.headers.get("content-type", ""),
                )
                for feat in page.features:
                    yield feat
                    emitted += 1
                    if self.max_features is not None and emitted >= self.max_features:
                        return

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        target_url = layer_cfg.derived_from or layer_cfg.url
        if not target_url:
            return {"ok": False, "detail": "No URL configured"}
        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            feed_resp = client.head(target_url)
            if feed_resp.status_code >= 400:
                feed_resp = client.get(target_url)
            ok = feed_resp.status_code == 200
            if ok and layer_cfg.url and layer_cfg.url != target_url:
                wfs_resp = client.get(
                    layer_cfg.url,
                    params={"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetCapabilities"},
                )
                return {
                    "ok": is_ogc_capabilities_ok(wfs_resp),
                    "status_code": wfs_resp.status_code,
                    "url": layer_cfg.url,
                    "feed_url": target_url,
                }
            return {"ok": ok, "status_code": feed_resp.status_code, "url": target_url}


class LocalOgrAdapter(SourceAdapter):
    """BYO licensed/local adapter reading mounted GPKG, SHP, GML, or ZIP files from disk."""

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
            raise AdapterError(
                f"LocalOgrAdapter requires filesystem path in url for {land_code}/{layer}"
            )
        root = Path(layer_cfg.url)
        if not root.exists():
            raise AdapterError(f"LocalOgrAdapter path does not exist: {root}")

        files = (
            [root]
            if root.is_file()
            else sorted(
                p
                for p in root.rglob("*")
                if p.is_file() and p.suffix.lower() in (".gpkg", ".shp", ".gml", ".geojson", ".zip")
            )
        )
        if not files:
            raise AdapterError(f"No supported OGR files found under {root}")

        for path in files:
            if path.suffix.lower() == ".zip":
                yield from read_zip_archive(
                    path, target_layer=layer, default_crs=state_cfg.native_crs
                )
            else:
                yield from read_ogr_path(path, target_layer=layer, default_crs=state_cfg.native_crs)

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        path = Path(layer_cfg.url) if layer_cfg.url else None
        ok = bool(path and path.exists())
        return {"ok": ok, "path": str(path) if path else None}
