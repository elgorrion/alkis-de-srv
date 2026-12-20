"""Adapter registry & factory covering all 7 canonical transport classes + sql_derived."""

from __future__ import annotations

from pathlib import Path

import httpx

from alkis_de_srv.adapters.base import (
    AdapterError,
    BBoxTooLargeError,
    FetchBatch,
    SourceAdapter,
)
from alkis_de_srv.adapters.bulk import (
    AtomStoredQueryAdapter,
    BulkGpkgIndexAdapter,
    BulkShpZipAdapter,
    LocalOgrAdapter,
)
from alkis_de_srv.adapters.derived import SqlDerivedAdapter
from alkis_de_srv.adapters.wfs import (
    LiveWfsProxyAdapter,
    PagedWfsAdapter,
    QuadtreeWfsAdapter,
    parse_wfs_response,
)
from alkis_de_srv.models import AdapterKind

__all__ = [
    "AdapterError",
    "AtomStoredQueryAdapter",
    "BBoxTooLargeError",
    "BulkGpkgIndexAdapter",
    "BulkShpZipAdapter",
    "FetchBatch",
    "LiveWfsProxyAdapter",
    "LocalOgrAdapter",
    "PagedWfsAdapter",
    "QuadtreeWfsAdapter",
    "SourceAdapter",
    "SqlDerivedAdapter",
    "create_adapter",
    "parse_wfs_response",
]


def create_adapter(
    kind: AdapterKind,
    *,
    timeout_s: float = 60.0,
    user_agent: str = "alkis-de-srv/0.1.0",
    transport: httpx.BaseTransport | None = None,
    max_bbox_km2: float = 25.0,
    max_archives: int | None = None,
    max_features: int | None = None,
    cache_dir: Path | None = None,
) -> SourceAdapter:
    """Instantiate the concrete adapter class for a configured AdapterKind."""
    if kind == AdapterKind.BULK_GPKG_INDEX:
        return BulkGpkgIndexAdapter(
            max_archives=max_archives,
            max_features=max_features,
            cache_dir=cache_dir,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.BULK_SHP_ZIP:
        return BulkShpZipAdapter(
            max_archives=max_archives,
            max_features=max_features,
            cache_dir=cache_dir,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.ATOM_STORED_QUERY:
        return AtomStoredQueryAdapter(
            max_archives=max_archives,
            max_features=max_features,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.PAGED_WFS:
        return PagedWfsAdapter(
            max_features=max_features,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.QUADTREE_WFS:
        return QuadtreeWfsAdapter(
            max_features=max_features,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.LOCAL_OGR:
        return LocalOgrAdapter(
            max_features=max_features,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.LIVE_WFS_PROXY:
        return LiveWfsProxyAdapter(
            max_bbox_km2=max_bbox_km2,
            timeout_s=timeout_s,
            user_agent=user_agent,
            transport=transport,
        )
    if kind == AdapterKind.SQL_DERIVED:
        return SqlDerivedAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
    raise AdapterError(f"Adapter kind {kind!r} is not a vector ingestion transport")
