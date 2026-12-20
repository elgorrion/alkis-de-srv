"""Canonical domain models, enums, and allowlists for alkis-de-srv."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class LayerName(StrEnum):
    FLURSTUECKE = "flurstuecke"
    GEBAEUDE = "gebaeude"
    NUTZUNG = "nutzung"
    KATASTERBEZIRKE = "katasterbezirke"
    VERWALTUNGSEINHEITEN = "verwaltungseinheiten"


ALL_LAYERS: tuple[LayerName, ...] = (
    LayerName.FLURSTUECKE,
    LayerName.GEBAEUDE,
    LayerName.NUTZUNG,
    LayerName.KATASTERBEZIRKE,
    LayerName.VERWALTUNGSEINHEITEN,
)

ALL_STATE_CODES: tuple[str, ...] = tuple(f"{i:02d}" for i in range(1, 17))


class CapabilityClass(StrEnum):
    OPEN_VECTOR_FULL = "open_vector_full"
    OPEN_VECTOR_PARTIAL = "open_vector_partial"
    OPEN_VECTOR_DERIVED = "open_vector_derived"
    OPEN_RASTER_NO_NUMBERS = "open_raster_no_numbers"
    LICENSED_VECTOR_CONFIGURED = "licensed_vector_configured"
    UNAVAILABLE = "unavailable"


class AdapterKind(StrEnum):
    BULK_GPKG_INDEX = "bulk_gpkg_index"
    BULK_SHP_ZIP = "bulk_shp_zip"
    ATOM_STORED_QUERY = "atom_stored_query"
    PAGED_WFS = "paged_wfs"
    QUADTREE_WFS = "quadtree_wfs"
    LOCAL_OGR = "local_ogr"
    LIVE_WFS_PROXY = "live_wfs_proxy"
    SQL_DERIVED = "sql_derived"
    RASTER_PROXY = "raster_proxy"


class SchemaMapperKind(StrEnum):
    AVE = "ave"
    BW_NORA = "bw_nora"
    BE_ALKIS = "be_alkis"
    HB_AX = "hb_ax"
    SL_ARCGIS = "sl_arcgis"
    BY_OPENDATA = "by_opendata"
    BKG_VG250 = "bkg_vg250"


class SourceMode(StrEnum):
    CENTRAL_POSTGIS = "central_postgis"
    RASTER_PROXY = "raster_proxy"
    LIVE_UPSTREAM = "live_upstream"
    DERIVED_SQL = "derived_sql"
    UNAVAILABLE = "unavailable"


def default_source_mode(capability: CapabilityClass, *, lite_mode: bool = False) -> SourceMode:
    """Single canonical mapping from layer capability class to runtime serving mode."""
    if capability == CapabilityClass.OPEN_RASTER_NO_NUMBERS:
        return SourceMode.RASTER_PROXY
    if capability == CapabilityClass.UNAVAILABLE:
        return SourceMode.UNAVAILABLE
    if lite_mode:
        if capability == CapabilityClass.OPEN_VECTOR_DERIVED:
            return SourceMode.UNAVAILABLE
        return SourceMode.LIVE_UPSTREAM
    if capability == CapabilityClass.OPEN_VECTOR_DERIVED:
        return SourceMode.DERIVED_SQL
    return SourceMode.CENTRAL_POSTGIS


# Canonical schema column order and primary-key columns (Single Source of Truth
# shared by PII allowlists, staging COPY, quality gates, and DDL verification).
LAYER_COLUMN_ORDER: dict[LayerName, tuple[str, ...]] = {
    LayerName.FLURSTUECKE: (
        "land_code",
        "flstkennz",
        "land_name",
        "gemarkung_code",
        "gemarkung_name",
        "flur_code",
        "zaehler",
        "nenner",
        "flurstueck_label",
        "amtliche_flaeche",
        "gemeinde_code",
        "gemeinde_name",
        "lagebezeichnung",
        "nutzungsart_text",
        "source_oid",
        "source_updated_at",
        "ingested_at",
        "geom",
        "label_pt",
    ),
    LayerName.GEBAEUDE: (
        "land_code",
        "source_oid",
        "gebaeude_funktion",
        "nutzung_text",
        "geschosse",
        "gemeinde_code",
        "gemeinde_name",
        "lagebezeichnung",
        "source_updated_at",
        "ingested_at",
        "geom",
    ),
    LayerName.NUTZUNG: (
        "land_code",
        "source_oid",
        "nutzungsart_gruppe",
        "nutzungsart",
        "bezeichnung",
        "name",
        "source_updated_at",
        "ingested_at",
        "geom",
    ),
    LayerName.KATASTERBEZIRKE: (
        "land_code",
        "bezirk_typ",
        "schluessel",
        "name",
        "gemeinde_code",
        "gemeinde_name",
        "source_oid",
        "source_updated_at",
        "ingested_at",
        "geom",
        "label_pt",
    ),
    LayerName.VERWALTUNGSEINHEITEN: (
        "land_code",
        "ebene",
        "schluessel",
        "name",
        "source_oid",
        "source_updated_at",
        "ingested_at",
        "geom",
        "label_pt",
    ),
}

LAYER_PK_COLUMNS: dict[LayerName, tuple[str, ...]] = {
    LayerName.FLURSTUECKE: ("land_code", "flstkennz", "source_oid"),
    LayerName.GEBAEUDE: ("land_code", "source_oid"),
    LayerName.NUTZUNG: ("land_code", "source_oid"),
    LayerName.KATASTERBEZIRKE: ("land_code", "bezirk_typ", "schluessel", "source_oid"),
    LayerName.VERWALTUNGSEINHEITEN: ("land_code", "ebene", "schluessel", "source_oid"),
}


class DeploymentProfile(StrEnum):
    CENTRAL = "central"
    LITE = "lite"


@dataclass(slots=True)
class RawFeature:
    """Unnormalized upstream feature yielded by transport adapters."""

    properties: dict[str, Any]
    geometry: Any  # shapely BaseGeometry or GeoJSON-like dict
    source_crs: str = "EPSG:25832"
    feature_type: str | None = None
    source_oid_hint: str | None = None


@dataclass(slots=True)
class NormalizationResult:
    """Outcome of normalizing a batch of raw features for one state x layer."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    rows_invalid_fixed: int = 0
    rows_skipped_empty: int = 0


class CoverageLayerSummary(BaseModel):
    layer_name: LayerName
    capability_class: CapabilityClass
    source_mode: SourceMode
    source_stand_date: date | None = None
    last_success_at: datetime | None = None
    last_status: str = "pending"
    feature_count: int = 0
    license_id: str
    license_url: str | None = None
    attribution_text: str


class StateCoverageResponse(BaseModel):
    land_code: str
    land_name: str
    iso_code: str
    native_crs: str
    layers: dict[LayerName, CoverageLayerSummary]


class CoverageMatrixResponse(BaseModel):
    profile: DeploymentProfile
    generated_at: datetime
    states: list[StateCoverageResponse]


class AttributionItem(BaseModel):
    land_code: str
    land_name: str
    iso_code: str
    layers: list[LayerName]
    license_id: str
    license_url: str | None = None
    attribution_text: str


class AttributionsResponse(BaseModel):
    bbox_25832: list[float] | None = None
    attributions: list[AttributionItem]
    combined_notice: str


class IngestionRunStatus(BaseModel):
    run_id: str
    land_code: str
    layer_name: str
    started_at: datetime
    finished_at: datetime | None = None
    status: str
    rows_staged: int = 0
    rows_invalid_fixed: int = 0
    duration_s: float | None = None
    error_detail: str | None = None


class StatusResponse(BaseModel):
    profile: DeploymentProfile
    healthy: bool
    database_connected: bool
    state_layer_counts: dict[str, int] = Field(default_factory=dict)
    recent_runs: list[IngestionRunStatus] = Field(default_factory=list)


class ParcelSearchHit(BaseModel):
    land_code: str
    land_name: str
    flstkennz: str
    gemarkung_code: str
    gemarkung_name: str | None = None
    flur_code: str | None = None
    zaehler: str | None = None
    nenner: str | None = None
    flurstueck_label: str | None = None
    amtliche_flaeche: float | None = None
    gemeinde_name: str | None = None
    lagebezeichnung: str | None = None
    source_mode: SourceMode
    centroid_25832: list[float] | None = None
    bbox_25832: list[float] | None = None


class ParcelSearchResponse(BaseModel):
    query: dict[str, str | None]
    source_mode: SourceMode
    total: int
    results: list[ParcelSearchHit]
