"""SQL-derived adapter (e.g. Sachsen-Anhalt '15' katasterbezirke from flurstuecke union)."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from psycopg import sql

from alkis_de_srv.adapters.base import SourceAdapter
from alkis_de_srv.config import LayerSourceConfig, StateSourceConfig
from alkis_de_srv.models import LayerName, RawFeature


class SqlDerivedAdapter(SourceAdapter):
    """Builds SQL statements to synthesize a derived staging table directly inside PostGIS."""

    @staticmethod
    def build_katasterbezirke_union_sql(*, land_code: str, staging_name: str) -> sql.Composed:
        """Return safe Composed SQL populating staging.<staging_name> from flurstuecke_<land>."""
        if len(land_code) != 2 or not land_code.isdigit():
            raise ValueError(f"Invalid land_code: {land_code!r}")
        source_partition = sql.Identifier("public", f"flurstuecke_{land_code}")
        target_staging = sql.Identifier("staging", staging_name)
        return sql.SQL(
            """
INSERT INTO {target} (
    land_code, bezirk_typ, schluessel, name, gemeinde_code, gemeinde_name,
    source_oid, source_updated_at, ingested_at, geom, label_pt
)
WITH base_groups AS (
    SELECT
        land_code,
        gemarkung_code,
        flur_code,
        MAX(gemarkung_name) AS gemarkung_name,
        MAX(gemeinde_code) AS gemeinde_code,
        MAX(gemeinde_name) AS gemeinde_name,
        MAX(source_updated_at) AS source_updated_at,
        ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_UnaryUnion(ST_Collect(geom))), 3)) AS geom
    FROM {source}
    WHERE gemarkung_code IS NOT NULL
    GROUP BY land_code, gemarkung_code, flur_code
),
fluren AS (
    SELECT
        land_code,
        'flur'::text AS bezirk_typ,
        gemarkung_code || '-' || flur_code AS schluessel,
        COALESCE(gemarkung_name, gemarkung_code) || ' Flur ' || flur_code AS name,
        gemeinde_code,
        gemeinde_name,
        'derived:flur:' || gemarkung_code || '-' || flur_code AS source_oid,
        source_updated_at,
        geom
    FROM base_groups
    WHERE flur_code IS NOT NULL
),
gemarkungen AS (
    SELECT
        land_code,
        'gemarkung'::text AS bezirk_typ,
        gemarkung_code AS schluessel,
        MAX(gemarkung_name) AS name,
        MAX(gemeinde_code) AS gemeinde_code,
        MAX(gemeinde_name) AS gemeinde_name,
        'derived:gemarkung:' || gemarkung_code AS source_oid,
        MAX(source_updated_at) AS source_updated_at,
        ST_Multi(ST_CollectionExtract(ST_MakeValid(ST_UnaryUnion(ST_Collect(geom))), 3)) AS geom
    FROM base_groups
    GROUP BY land_code, gemarkung_code
),
combined AS (
    SELECT * FROM gemarkungen
    UNION ALL
    SELECT * FROM fluren
)
SELECT
    land_code,
    bezirk_typ,
    schluessel,
    name,
    gemeinde_code,
    gemeinde_name,
    source_oid,
    source_updated_at,
    now() AS ingested_at,
    geom,
    ST_PointOnSurface(geom) AS label_pt
FROM combined;
"""
        ).format(target=target_staging, source=source_partition)

    def iter_features(
        self,
        *,
        land_code: str,
        layer: LayerName,
        state_cfg: StateSourceConfig,
        layer_cfg: LayerSourceConfig,
        previous_etag: str | None = None,
    ) -> Iterator[RawFeature]:
        return iter(())

    def probe(self, *, layer_cfg: LayerSourceConfig) -> dict[str, Any]:
        return {"ok": True, "derived_from": layer_cfg.derived_from}
