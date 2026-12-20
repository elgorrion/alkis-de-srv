"""Base transport adapter interfaces and shared HTTP utilities."""

from __future__ import annotations

import os
import time
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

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
        transport if transport is not None else RetryingTransport(httpx.HTTPTransport(retries=1))
    )
    return httpx.Client(
        timeout=httpx.Timeout(timeout_s),
        headers={"User-Agent": user_agent},
        auth=auth,
        follow_redirects=True,
        transport=effective_transport,
    )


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
        features = list(
            self.iter_features(
                land_code=land_code,
                layer=layer,
                state_cfg=state_cfg,
                layer_cfg=layer_cfg,
                previous_etag=previous_etag,
            )
        )
        return FetchBatch(features=features)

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
