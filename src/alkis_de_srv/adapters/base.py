"""Base transport adapter interfaces and shared HTTP utilities."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
import uuid
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections.abc import Generator, Iterator, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows fallback
    _fcntl = None

from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.models import LayerName, RawFeature


class AdapterError(RuntimeError):
    """Base error for upstream fetch or parsing failures."""


class BBoxTooLargeError(AdapterError):
    """Raised in live-proxy mode when requested bbox exceeds the safe anti-truncation cap."""


@dataclass(slots=True)
class FetchBatch:
    """Container for fetched raw features and optional upstream change token."""

    features: list[RawFeature] = field(default_factory=list)
    etag_or_hash: str | None = None
    skipped_unchanged: bool = False
    warnings: list[str] = field(default_factory=list)
    cached_paths: list[Path] = field(default_factory=list)


@dataclass(slots=True)
class FetchStream:
    """Streaming container yielding RawFeature items without buffering an entire state in RAM."""

    features: Iterator[RawFeature]
    etag_or_hash: str | None = None
    skipped_unchanged: bool = False
    warnings: list[str] = field(default_factory=list)
    cached_paths: list[Path] = field(default_factory=list)


def resolve_basic_auth(env_pair: tuple[str, str] | None) -> tuple[str, str] | None:
    """Resolve optional (USER_ENV, PASS_ENV) credentials from environment variables."""
    if not env_pair:
        return None
    user_var, pass_var = env_pair
    user = os.environ.get(user_var)
    password = os.environ.get(pass_var)
    if not user or not password:
        raise AdapterError(
            f"Missing required environment credentials for BYO source: {user_var} / {pass_var}"
        )
    return user, password


def is_ogc_capabilities_ok(resp: httpx.Response) -> bool:
    """Return True iff OGC GetCapabilities is HTTP 200 XML without an ExceptionReport root."""
    if resp.status_code != 200:
        return False
    try:
        root = ET.fromstring(resp.content)
    except ET.ParseError:
        return False
    root_local = root.tag.split("}", 1)[-1].lower()
    return root_local not in ("exceptionreport", "serviceexceptionreport")


_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 502, 503, 504})
_RETRYABLE_TRANSPORT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.WriteError,
)


class RetryingTransport(httpx.BaseTransport):
    """Retries idempotent GET/HEAD requests on transient transport errors and 429/502/503/504."""

    def __init__(
        self,
        wrapped: httpx.BaseTransport,
        *,
        max_retries: int = 3,
        backoff_s: float = 0.25,
    ) -> None:
        self._wrapped = wrapped
        self.max_retries = max_retries
        self.backoff_s = backoff_s

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method.upper() not in ("GET", "HEAD"):
            return self._wrapped.handle_request(request)

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = self._wrapped.handle_request(request)
            except _RETRYABLE_TRANSPORT_ERRORS as exc:
                last_exc = exc
                if attempt >= self.max_retries:
                    raise
                time.sleep(self.backoff_s * (2**attempt))
                continue

            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                response.close()
                time.sleep(self.backoff_s * (2**attempt))
                continue
            return response

        assert last_exc is not None
        raise last_exc

    def close(self) -> None:
        self._wrapped.close()


def get_with_retry(
    client: httpx.Client,
    url: str,
    *,
    params: Mapping[str, str | int] | None = None,
    max_retries: int = 2,
    backoff_s: float = 0.25,
) -> httpx.Response:
    """Run client.get() retrying mid-body RemoteProtocolError, ReadError, or ReadTimeout."""
    for attempt in range(max_retries + 1):
        try:
            return client.get(url, params=params)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ReadTimeout):
            if attempt >= max_retries:
                raise
            time.sleep(backoff_s * (2**attempt))
    raise AssertionError("unreachable")


def build_http_client(
    *,
    timeout_s: float = 30.0,
    user_agent: str = "alkis-de-srv/0.1.0",
    auth: tuple[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> httpx.Client:
    effective_transport = (
        transport if transport is not None else RetryingTransport(httpx.HTTPTransport(retries=0))
    )
    return httpx.Client(
        timeout=httpx.Timeout(timeout_s),
        headers={"User-Agent": user_agent},
        auth=auth,
        follow_redirects=True,
        transport=effective_transport,
    )


_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def normalize_version_token(token: str | None) -> str | None:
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


def conditional_headers_for_token(token: str | None) -> dict[str, str]:
    norm = normalize_version_token(token)
    if not norm:
        return {}
    if norm.startswith("etag:"):
        return {"If-None-Match": norm[5:]}
    if norm.startswith("lm:"):
        return {"If-Modified-Since": norm[3:]}
    return {}


def response_version_token(resp: httpx.Response, *, content_sha256: str | None = None) -> str:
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


@contextlib.contextmanager
def _cache_file_lock(lock_path: Path) -> Generator[None]:
    """Serialize read/publish of a (data, meta.json) cache pair across concurrent workers."""
    if _fcntl is None:
        yield
        return
    with lock_path.open("a+b") as fh:
        _fcntl.flock(fh.fileno(), _fcntl.LOCK_EX)
        try:
            yield
        finally:
            _fcntl.flock(fh.fileno(), _fcntl.LOCK_UN)


def _read_cache_meta(meta_path: Path) -> dict[str, str] | None:
    """Read cache validator JSON, returning None when missing or structurally invalid."""
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    return {str(k): v for k, v in raw.items() if isinstance(v, str)}


def _token_from_cache_meta(meta: Mapping[str, str]) -> str | None:
    if meta.get("etag"):
        return f"etag:{meta['etag']}"
    if meta.get("last_modified"):
        return f"lm:{meta['last_modified']}"
    if meta.get("sha256"):
        return f"sha256:{meta['sha256']}"
    return None


def download_to_cache(
    client: httpx.Client,
    url: str,
    *,
    cache_dir: Path,
    filename: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[Path | None, Path | None, str]:
    """Stream url into cache_dir with ETag/Last-Modified revalidation and atomic writes.

    Uses PID+UUID unique temp filenames and a per-entry advisory lock around metadata/data
    publication so concurrent workers sharing a cache directory never pair data B with
    validators A.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    if filename is not None:
        data_path = cache_dir / filename
        meta_path = data_path.with_suffix(".meta.json")
        lock_path = data_path.with_suffix(".lock")
    else:
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        suffix = Path(url.split("?", 1)[0]).suffix.lower() or ".zip"
        data_path = cache_dir / f"{url_hash}{suffix}"
        meta_path = cache_dir / f"{url_hash}.meta.json"
        lock_path = cache_dir / f"{url_hash}.lock"

    req_headers: dict[str, str] = dict(extra_headers or {})
    with _cache_file_lock(lock_path):
        if data_path.exists() and meta_path.exists():
            cached_meta = _read_cache_meta(meta_path) or {}
            if cached_meta.get("etag") and "If-None-Match" not in req_headers:
                req_headers["If-None-Match"] = cached_meta["etag"]
            if cached_meta.get("last_modified") and "If-Modified-Since" not in req_headers:
                req_headers["If-Modified-Since"] = cached_meta["last_modified"]

    with client.stream("GET", url, headers=req_headers) as resp:
        if resp.status_code == 304:
            with _cache_file_lock(lock_path):
                if data_path.exists() and meta_path.exists():
                    current_meta = _read_cache_meta(meta_path)
                    token = _token_from_cache_meta(current_meta) if current_meta else None
                    if token is not None:
                        return data_path, meta_path, token
            return None, None, ""

        resp.raise_for_status()
        uniq = f"{os.getpid()}.{uuid.uuid4().hex[:6]}"
        tmp_path = data_path.with_name(f"{data_path.name}.{uniq}.tmp")
        tmp_meta = meta_path.with_name(f"{meta_path.name}.{uniq}.tmp")
        hasher = hashlib.sha256()
        try:
            with tmp_path.open("wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                    fh.write(chunk)
                    hasher.update(chunk)
            content_hash = hasher.hexdigest()
            new_meta = {
                "url": url,
                "etag": resp.headers.get("etag", ""),
                "last_modified": resp.headers.get("last-modified", ""),
                "sha256": content_hash,
            }
            tmp_meta.write_text(json.dumps(new_meta), encoding="utf-8")
            with _cache_file_lock(lock_path):
                os.replace(tmp_path, data_path)
                os.replace(tmp_meta, meta_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            tmp_meta.unlink(missing_ok=True)
            raise

        token = response_version_token(resp, content_sha256=content_hash)
        return data_path, meta_path, token


class SourceAdapter(ABC):
    """Abstract base class for all alkis-de-srv ingestion transport adapters."""

    def __init__(
        self,
        *,
        timeout_s: float = 30.0,
        user_agent: str = "alkis-de-srv/0.1.0",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.timeout_s = timeout_s
        self.user_agent = user_agent
        self.transport = transport

    @abstractmethod
    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        """Yield RawFeature instances for one state x layer."""

    def open_stream(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> FetchStream:
        """Open a lazy feature stream for bounded-memory ingestion."""
        return FetchStream(
            features=self.iter_features(
                land_code=land_code,
                layer=layer,
                state_cfg=state_cfg,
                layer_cfg=layer_cfg,
                previous_etag=previous_etag,
            )
        )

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
                warnings=stream.warnings,
                cached_paths=stream.cached_paths,
            )
        return FetchBatch(
            features=list(stream.features),
            etag_or_hash=stream.etag_or_hash,
            warnings=stream.warnings,
            cached_paths=stream.cached_paths,
        )

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        """Lightweight read-only reachability check (HTTP HEAD/GET Capabilities)."""
        if not layer_cfg.url:
            return {"ok": False, "detail": "No URL configured"}
        auth = resolve_basic_auth(layer_cfg.env_basic_auth) if layer_cfg.env_basic_auth else None
        with build_http_client(
            timeout_s=self.timeout_s,
            user_agent=self.user_agent,
            auth=auth,
            transport=self.transport,
        ) as client:
            resp = client.head(layer_cfg.url)
            if resp.status_code >= 400:
                resp = client.get(layer_cfg.url)
            return {
                "ok": resp.status_code < 400,
                "status_code": resp.status_code,
                "url": layer_cfg.url,
            }
