"""Bulk & file-based adapters: BulkGpkgIndex, BulkShpZip, AtomStoredQuery, LocalOgr."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pyogrio
from shapely import from_wkb

from alkis_de_srv.adapters.base import (
    AdapterError,
    FetchStream,
    SourceAdapter,
    build_http_client,
    conditional_headers_for_token,
    download_to_cache,
    get_with_retry,
    is_ogc_capabilities_ok,
    normalize_version_token,
    resolve_basic_auth,
    response_version_token,
)
from alkis_de_srv.adapters.wfs import parse_wfs_response
from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.models import LayerName, RawFeature

_HREF_ZIP_RE = re.compile(r'href=["\']([^"\']+\.zip)["\']', re.IGNORECASE)
_KML_ZIP_RE = re.compile(r"https?://[^\s<>\"']+\.zip", re.IGNORECASE)
_STAC_DATE_SUFFIX_RE = re.compile(r"^(.+?)_(\d{6,8})$")
_VECTOR_SUFFIXES = (".gpkg", ".shp", ".gml", ".geojson")
_SHP_SIDECAR_SUFFIXES = (".shp", ".dbf", ".shx", ".prj", ".cpg", ".qpj", ".sbn", ".sbx", ".xml")

# Preserve backward-compatible module-private aliases used by unit tests.
_normalize_version_token = normalize_version_token
_conditional_headers_for_token = conditional_headers_for_token
_response_version_token = response_version_token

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


def _is_excluded_layer(name: str, target_layer: LayerName) -> bool:
    low = name.lower()
    return any(ex in low for ex in _LAYER_EXCLUDE_HINTS[target_layer])


def _name_matches_layer(name: str, target_layer: LayerName) -> bool:
    low = name.lower()
    hints = _LAYER_MATCH_HINTS[target_layer]
    return any(h in low for h in hints) and not _is_excluded_layer(name, target_layer)


def _select_ogr_layers(path: Path, target_layer: LayerName) -> list[str]:
    available = [str(row[0]) for row in pyogrio.list_layers(path)]
    allowed = [name for name in available if not _is_excluded_layer(name, target_layer)]
    if not allowed:
        return []
    if len(allowed) <= 1:
        return allowed
    matched = [name for name in allowed if _name_matches_layer(name, target_layer)]
    return matched if matched else allowed


def read_ogr_path(
    path: Path,
    *,
    target_layer: LayerName,
    default_crs: str = "EPSG:25832",
    layer_names: list[str] | None = None,
    max_features: int | None = None,
    chunk_size: int = 50_000,
) -> Iterator[RawFeature]:
    """Stream features in O(N) bounded chunks from a local GPKG/SHP/GML/GeoJSON file via pyogrio."""
    chosen = layer_names or _select_ogr_layers(path, target_layer)
    suffix = path.suffix.lower()
    emitted = 0

    for ogr_layer in chosen:
        info = pyogrio.read_info(str(path), layer=ogr_layer)
        total_features = info.get("features")
        fid_col = str(info.get("fid_column") or "").strip()
        use_gpkg_keyset = (
            suffix == ".gpkg"
            and bool(fid_col)
            and '"' not in fid_col
            and (total_features is None or total_features > chunk_size)
        )
        single_pass = (
            suffix in (".geojson", ".gml")
            or (isinstance(total_features, int) and 0 <= total_features <= chunk_size)
        )

        offset = 0
        last_fid: int | None = None
        while True:
            remaining = (max_features - emitted) if max_features is not None else None
            if remaining is not None and remaining <= 0:
                return
            if single_pass:
                read_limit = remaining
                read_kwargs: dict[str, Any] = {"max_features": read_limit}
            elif use_gpkg_keyset:
                read_limit = min(chunk_size, remaining) if remaining is not None else chunk_size
                read_kwargs = {
                    "where": f'"{fid_col}" > {last_fid}' if last_fid is not None else None,
                    "max_features": read_limit,
                }
            else:
                # Shapefile (.shx random seek is O(1)) or fallback driver
                read_limit = min(chunk_size, remaining) if remaining is not None else chunk_size
                read_kwargs = {"skip_features": offset, "max_features": read_limit}

            meta, fids, geometry_wkb, field_data = pyogrio.raw.read(
                str(path),
                layer=ogr_layer,
                return_fids=True,
                **read_kwargs,
            )
            crs_str = str(meta.get("crs") or default_crs)
            fields: list[str] = list(meta.get("fields", []))
            count = len(geometry_wkb)
            if count == 0:
                break

            geoms = from_wkb(geometry_wkb)
            col_lists = [
                col.tolist() if hasattr(col, "tolist") else list(col) for col in field_data
            ]
            fids_list = fids.tolist() if (fids is not None and hasattr(fids, "tolist")) else None

            for idx in range(count):
                geom = geoms[idx]
                if geom is None:
                    continue
                props = {
                    col_name: col_lists[col_idx][idx] for col_idx, col_name in enumerate(fields)
                }
                if fids_list is not None and idx < len(fids_list):
                    fid = f"{path.stem}:{ogr_layer}:{fids_list[idx]}"
                else:
                    fid = f"{path.stem}:{ogr_layer}:{offset + idx}"
                yield RawFeature(
                    properties=props,
                    geometry=geom,
                    source_crs=crs_str,
                    feature_type=ogr_layer,
                    source_oid_hint=fid,
                )
                emitted += 1
                if max_features is not None and emitted >= max_features:
                    return

            if single_pass:
                break
            if use_gpkg_keyset:
                if fids_list is None or not fids_list:
                    break
                next_fid = int(fids_list[-1])
                if last_fid is not None and next_fid <= last_fid:
                    break
                last_fid = next_fid
            else:
                offset += count
            if read_limit is not None and count < read_limit:
                break


def _select_zip_members(
    infos: list[zipfile.ZipInfo], target_layer: LayerName
) -> list[zipfile.ZipInfo]:
    """Select only target-layer vector files (and matching shapefile sidecars) before extracting."""
    safe_files = [
        info
        for info in infos
        if not info.is_dir()
        and not Path(info.filename).is_absolute()
        and ".." not in Path(info.filename).parts
    ]
    vector_infos = [
        info for info in safe_files if Path(info.filename).suffix.lower() in _VECTOR_SUFFIXES
    ]
    if len(vector_infos) <= 1:
        return safe_files

    matched = [
        info for info in vector_infos if _name_matches_layer(Path(info.filename).stem, target_layer)
    ]
    if not matched:
        return safe_files

    allowed_stems = {
        (Path(info.filename).parent.as_posix().lower(), Path(info.filename).stem.lower())
        for info in matched
    }
    selected: list[zipfile.ZipInfo] = []
    for info in safe_files:
        p = Path(info.filename)
        key = (p.parent.as_posix().lower(), p.stem.lower())
        if info in matched or (key in allowed_stems and p.suffix.lower() in _SHP_SIDECAR_SUFFIXES):
            selected.append(info)
    return selected


def read_zip_archive(
    zip_path: Path,
    *,
    target_layer: LayerName,
    default_crs: str = "EPSG:25832",
    max_features: int | None = None,
) -> Iterator[RawFeature]:
    """Extract only matching vector datasets (.gpkg, .shp, .gml) from a ZIP archive and stream."""
    with tempfile.TemporaryDirectory(prefix="alkis_zip_") as tmpdir:
        tmp = Path(tmpdir)
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in _select_zip_members(zf.infolist(), target_layer):
                zf.extract(member, tmp)
        candidates = sorted(
            p for p in tmp.rglob("*") if p.is_file() and p.suffix.lower() in _VECTOR_SUFFIXES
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


class BulkGpkgIndexAdapter(SourceAdapter):
    """Streams GPKG or GPKG-in-ZIP archives with index + per-archive ETag/Last-Modified caching."""

    def __init__(
        self,
        *,
        max_archives: int | None = None,
        max_features: int | None = None,
        cache_dir: Path | None = None,
        max_http_workers: int = 4,
        timeout_s: float = 120.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_archives = max_archives
        self.max_features = max_features
        self.cache_dir = cache_dir
        self.max_http_workers = max(1, max_http_workers)

    def open_stream(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> FetchStream:
        """Discover/download archives into disk cache (or scoped tempdir) and yield lazily."""
        if not layer_cfg.url:
            raise AdapterError(f"BulkGpkgIndexAdapter requires url for {land_code}/{layer}")

        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        headers = conditional_headers_for_token(previous_etag)
        ephemeral_dir: tempfile.TemporaryDirectory[str] | None = None
        if self.cache_dir is not None:
            work_cache_dir = self.cache_dir
        else:
            ephemeral_dir = tempfile.TemporaryDirectory(prefix="alkis_bulk_")
            work_cache_dir = Path(ephemeral_dir.name)

        try:
            with build_http_client(
                timeout_s=self.timeout_s,
                user_agent=self.user_agent,
                auth=auth,
                transport=self.transport,
            ) as client:
                if layer_cfg.url.lower().endswith((".gpkg", ".zip")):
                    suffix = Path(layer_cfg.url.split("?", 1)[0]).suffix.lower() or ".gpkg"
                    c_path, m_path, token = download_to_cache(
                        client,
                        layer_cfg.url,
                        cache_dir=work_cache_dir,
                        extra_headers=headers if self.cache_dir is None else None,
                    )
                    if c_path is None:
                        if ephemeral_dir is not None:
                            ephemeral_dir.cleanup()
                        return FetchStream(
                            features=iter(()),
                            skipped_unchanged=True,
                            etag_or_hash=normalize_version_token(previous_etag),
                        )
                    c_paths = (
                        [p for p in (c_path, m_path) if p is not None]
                        if self.cache_dir is not None
                        else []
                    )
                    if previous_etag and token == normalize_version_token(previous_etag):
                        if ephemeral_dir is not None:
                            ephemeral_dir.cleanup()
                        return FetchStream(
                            features=iter(()),
                            skipped_unchanged=True,
                            etag_or_hash=token,
                            cached_paths=c_paths,
                        )
                    return FetchStream(
                        features=self._iter_entries(
                            [(c_path, suffix)],
                            layer=layer,
                            native_crs=state_cfg.native_crs,
                            cleanup_dir=ephemeral_dir,
                        ),
                        etag_or_hash=token,
                        cached_paths=c_paths,
                    )

                urls: list[str] = []
                seen_index_pages: set[str] = set()
                next_index_url: str | None = layer_cfg.url
                while next_index_url and next_index_url not in seen_index_pages:
                    seen_index_pages.add(next_index_url)
                    idx_resp = get_with_retry(client, next_index_url)
                    idx_resp.raise_for_status()
                    ct = idx_resp.headers.get("content-type", "")
                    urls.extend(discover_bulk_urls(next_index_url, idx_resp.content, ct))
                    next_index_url = self._next_stac_page_url(next_index_url, idx_resp.content, ct)
                urls = list(dict.fromkeys(urls))
                if not urls:
                    raise AdapterError(
                        f"Bulk index at {layer_cfg.url} returned 0 archive URLs "
                        f"for {land_code}/{layer}"
                    )
                if self.max_archives is not None:
                    urls = urls[: self.max_archives]

                archive_entries: list[tuple[Path, str]] = []
                archive_tokens: list[str] = []
                cached_paths: list[Path] = []

                def _dl_one(archive_url: str) -> tuple[str, Path, Path | None, str, str]:
                    suffix = Path(archive_url.split("?", 1)[0]).suffix.lower() or ".zip"
                    c_path, m_path, token = download_to_cache(
                        client, archive_url, cache_dir=work_cache_dir
                    )
                    if c_path is None:
                        raise AdapterError(
                            f"Unexpected HTTP 304 without cached file for {archive_url}"
                        )
                    return archive_url, c_path, m_path, suffix, token

                # Keep injected test MockTransports deterministic; parallelize real HTTP downloads.
                http_workers = (
                    1
                    if self.transport is not None
                    else min(self.max_http_workers, len(urls))
                )
                if http_workers > 1:
                    with ThreadPoolExecutor(max_workers=http_workers) as pool:
                        dl_results = list(pool.map(_dl_one, urls))
                else:
                    dl_results = [_dl_one(u) for u in urls]

                for archive_url, c_path, m_path, suffix, token in dl_results:
                    archive_entries.append((c_path, suffix))
                    archive_tokens.append(f"{archive_url}={token}")
                    if self.cache_dir is not None:
                        cached_paths.append(c_path)
                        if m_path is not None:
                            cached_paths.append(m_path)

                combined_etag = (
                    "sha256:"
                    + hashlib.sha256("\n".join(archive_tokens).encode("utf-8")).hexdigest()
                )
                if previous_etag and combined_etag == normalize_version_token(previous_etag):
                    if ephemeral_dir is not None:
                        ephemeral_dir.cleanup()
                    return FetchStream(
                        features=iter(()),
                        skipped_unchanged=True,
                        etag_or_hash=combined_etag,
                        cached_paths=cached_paths,
                    )

                return FetchStream(
                    features=self._iter_entries(
                        archive_entries,
                        layer=layer,
                        native_crs=state_cfg.native_crs,
                        cleanup_dir=ephemeral_dir,
                    ),
                    etag_or_hash=combined_etag,
                    cached_paths=cached_paths,
                )
        except Exception:
            if ephemeral_dir is not None:
                ephemeral_dir.cleanup()
            raise

    def _iter_entries(
        self,
        archive_entries: list[tuple[Path, str]],
        *,
        layer: LayerName,
        native_crs: str,
        cleanup_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> Iterator[RawFeature]:
        emitted = 0
        try:
            for c_path, suffix in archive_entries:
                remaining = (
                    (self.max_features - emitted) if self.max_features is not None else None
                )
                if remaining is not None and remaining <= 0:
                    return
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
                for feat in stream:
                    yield feat
                    emitted += 1
                    if self.max_features is not None and emitted >= self.max_features:
                        return
        finally:
            if cleanup_dir is not None:
                cleanup_dir.cleanup()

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

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        stream = self.open_stream(
            land_code=land_code,
            layer=layer,
            state_cfg=state_cfg,
            layer_cfg=layer_cfg,
            previous_etag=previous_etag,
        )
        if not stream.skipped_unchanged:
            yield from stream.features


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
        max_http_workers: int = 4,
        timeout_s: float = 60.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_archives = max_archives
        self.max_features = max_features
        self.max_http_workers = max(1, max_http_workers)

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
            http_workers = 1 if self.transport is not None else self.max_http_workers

            if child_feeds:
                if self.max_archives is not None:
                    child_feeds = child_feeds[: self.max_archives]

                def _fetch_child_links(child_url: str) -> list[str]:
                    child_resp = get_with_retry(client, child_url)
                    child_resp.raise_for_status()
                    return self.parse_atom_links(
                        child_resp.content, layer=layer, strict_layer=True
                    )

                query_links: list[str] = []
                if http_workers > 1 and len(child_feeds) > 1:
                    with ThreadPoolExecutor(
                        max_workers=min(http_workers, len(child_feeds))
                    ) as pool:
                        for sub_links in pool.map(_fetch_child_links, child_feeds):
                            query_links.extend(sub_links)
                else:
                    for child_url in child_feeds:
                        query_links.extend(_fetch_child_links(child_url))
                links = list(dict.fromkeys(query_links))
            else:
                links = self.parse_atom_links(feed_resp.content, layer=layer)
                if self.max_archives is not None:
                    links = links[: self.max_archives]

            def _fetch_slice(link: str) -> list[RawFeature]:
                resp = get_with_retry(client, link)
                resp.raise_for_status()
                return parse_wfs_response(
                    resp.content,
                    default_crs=state_cfg.native_crs,
                    feature_type=layer_cfg.feature_type,
                    content_type=resp.headers.get("content-type", ""),
                ).features

            emitted = 0
            if http_workers > 1 and len(links) > 1:
                # Bounded chunked fan-out keeps RAM bounded and respects max_features early exit.
                chunk_n = http_workers * 4
                with ThreadPoolExecutor(max_workers=min(http_workers, len(links))) as pool:
                    for start in range(0, len(links), chunk_n):
                        batch_links = links[start : start + chunk_n]
                        for page_features in pool.map(_fetch_slice, batch_links):
                            for feat in page_features:
                                yield feat
                                emitted += 1
                                if self.max_features is not None and emitted >= self.max_features:
                                    return
            else:
                for link in links:
                    for feat in _fetch_slice(link):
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

    def __init__(
        self,
        *,
        max_features: int | None = None,
        timeout_s: float = 60.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
        self.max_features = max_features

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
                if p.is_file() and p.suffix.lower() in (*_VECTOR_SUFFIXES, ".zip")
            )
        )
        if not files:
            raise AdapterError(f"No supported OGR files found under {root}")

        emitted = 0
        for path in files:
            remaining = (self.max_features - emitted) if self.max_features is not None else None
            if remaining is not None and remaining <= 0:
                return
            stream = (
                read_zip_archive(
                    path,
                    target_layer=layer,
                    default_crs=state_cfg.native_crs,
                    max_features=remaining,
                )
                if path.suffix.lower() == ".zip"
                else read_ogr_path(
                    path,
                    target_layer=layer,
                    default_crs=state_cfg.native_crs,
                    max_features=remaining,
                )
            )
            for feat in stream:
                yield feat
                emitted += 1
                if self.max_features is not None and emitted >= self.max_features:
                    return

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        path = Path(layer_cfg.url) if layer_cfg.url else None
        ok = bool(path and path.exists())
        return {"ok": ok, "path": str(path) if path else None}
