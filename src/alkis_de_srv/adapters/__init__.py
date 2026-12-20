"""Adapter registry & factory covering all 7 canonical transport classes + sql_derived."""

from __future__ import annotations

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
) -> SourceAdapter:
    """Instantiate the concrete adapter class for a configured AdapterKind."""
    if kind == AdapterKind.BULK_GPKG_INDEX:
        return BulkGpkgIndexAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
    if kind == AdapterKind.BULK_SHP_ZIP:
        return BulkShpZipAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
    if kind == AdapterKind.ATOM_STORED_QUERY:
        return AtomStoredQueryAdapter(
            timeout_s=timeout_s, user_agent=user_agent, transport=transport
        )
    if kind == AdapterKind.PAGED_WFS:
        return PagedWfsAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
    if kind == AdapterKind.QUADTREE_WFS:
        return QuadtreeWfsAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
    if kind == AdapterKind.LOCAL_OGR:
        return LocalOgrAdapter(timeout_s=timeout_s, user_agent=user_agent, transport=transport)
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
