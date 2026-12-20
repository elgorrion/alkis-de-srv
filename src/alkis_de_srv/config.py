"""Application settings and declarative config/sources.yaml loader."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from alkis_de_srv.models import (
    ALL_LAYERS,
    ALL_STATE_CODES,
    AdapterKind,
    CapabilityClass,
    DeploymentProfile,
    LayerName,
    SchemaMapperKind,
)


class LayerSourceConfig(BaseModel):
    capability: CapabilityClass
    adapter: AdapterKind
    url: str | None = None
    derived_from: str | None = None
    fallback_source: str | None = None
    feature_type: str | None = None
    schema_mapper: SchemaMapperKind | None = None
    paging: bool | None = None
    count_default: int | None = None
    env_basic_auth: tuple[str, str] | None = None
    verification_note: str | None = None
    min_retention_ratio: float = 0.90

    def feature_types_list(self) -> list[str]:
        if not self.feature_type:
            return []
        return [part.strip() for part in self.feature_type.split(",") if part.strip()]


class StateSourceConfig(BaseModel):
    name: str
    iso_code: str
    native_crs: str = "EPSG:25832"
    schedule: str = "quarterly"
    license_id: str
    attribution: str
    schema_mapper: SchemaMapperKind
    bbox_25832: tuple[float, float, float, float]
    verification_note: str | None = None
    layers: dict[LayerName, LayerSourceConfig]

    @field_validator("layers")
    @classmethod
    def _ensure_all_layers(
        cls, value: dict[LayerName, LayerSourceConfig]
    ) -> dict[LayerName, LayerSourceConfig]:
        missing = [layer for layer in ALL_LAYERS if layer not in value]
        if missing:
            raise ValueError(f"State config missing required layers: {missing}")
        return value

    def effective_mapper(self, layer: LayerName) -> SchemaMapperKind:
        layer_cfg = self.layers[layer]
        return layer_cfg.schema_mapper or self.schema_mapper

    def rendered_attribution(self, year: int | None = None) -> str:
        resolved_year = year or datetime.now(UTC).year
        return self.attribution.replace("<YYYY>", str(resolved_year))


class BaseBoundaryConfig(BaseModel):
    name: str
    native_crs: str = "EPSG:25832"
    schedule: str = "quarterly"
    adapter: AdapterKind
    schema_mapper: SchemaMapperKind
    url: str
    size_mb: float | None = None
    updated: str | None = None
    feature_types: list[str] = Field(default_factory=list)
    license_id: str
    attribution: str


class SourcesRegistry(BaseModel):
    schema_version: int = 1
    default_schedule: str = "quarterly"
    license_urls: dict[str, str] = Field(default_factory=dict)
    base_boundaries: dict[str, BaseBoundaryConfig] = Field(default_factory=dict)
    states: dict[str, StateSourceConfig]

    @field_validator("states")
    @classmethod
    def _ensure_all_16_states(
        cls, value: dict[str, StateSourceConfig]
    ) -> dict[str, StateSourceConfig]:
        missing = [code for code in ALL_STATE_CODES if code not in value]
        if missing:
            raise ValueError(f"sources.yaml missing state codes: {missing}")
        return value

    def license_url_for(self, license_id: str) -> str | None:
        return self.license_urls.get(license_id)

    def enabled_state_codes(self, enabled_states_setting: str) -> list[str]:
        raw = enabled_states_setting.strip().lower()
        if raw in ("", "all", "*"):
            return list(ALL_STATE_CODES)
        codes = [c.strip().zfill(2) for c in enabled_states_setting.split(",") if c.strip()]
        invalid = [c for c in codes if c not in self.states]
        if invalid:
            raise ValueError(f"Unknown ENABLED_STATES codes: {invalid}")
        return codes


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    public_base_url: str = "http://localhost:8080"
    alkis_profile: DeploymentProfile = DeploymentProfile.CENTRAL
    enabled_states: str = "all"
    database_url: str = "postgresql://alkis:alkis_change_me@db:5432/alkis"
    sources_path: Path = Path("config/sources.yaml")
    local_sources_path: Path = Path("config/sources.local.yaml")
    vg250_gpkg_path: Path = Path("/data/vg250/vg250_by.gpkg")
    download_cache_dir: Path | None = None
    styles_dir: Path = Path("styles")
    live_proxy_max_bbox_km2: float = 25.0
    http_timeout_s: float = 30.0
    user_agent: str = "alkis-de-srv/0.1.0 (+https://github.com/ElGorrion/alkis-de-srv)"

    @property
    def normalized_base_url(self) -> str:
        return self.public_base_url.rstrip("/")


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def load_sources_registry(
    sources_path: Path = Path("config/sources.yaml"),
    local_override_path: Path | None = Path("config/sources.local.yaml"),
) -> SourcesRegistry:
    """Load config/sources.yaml and optionally deep-merge gitignored local overrides."""
    with sources_path.open("r", encoding="utf-8") as fh:
        raw_data = yaml.safe_load(fh)
    if not isinstance(raw_data, dict):
        raise ValueError(f"Invalid YAML root in {sources_path}")

    if local_override_path and local_override_path.exists():
        with local_override_path.open("r", encoding="utf-8") as fh:
            override_data = yaml.safe_load(fh) or {}
        if not isinstance(override_data, dict):
            raise ValueError(f"Invalid YAML root in {local_override_path}")
        raw_data = _deep_merge(raw_data, override_data)

    return SourcesRegistry.model_validate(raw_data)
