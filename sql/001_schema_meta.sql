-- 001_schema_meta.sql
-- Core PostGIS extension, schemas, capability enum, metadata tables, and state boundaries.
-- Idempotent: safe to re-run on an existing database.

CREATE EXTENSION IF NOT EXISTS postgis;

CREATE SCHEMA IF NOT EXISTS meta;
CREATE SCHEMA IF NOT EXISTS staging;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_type t
        JOIN pg_namespace n ON n.oid = t.typnamespace
        WHERE n.nspname = 'meta' AND t.typname = 'capability_class'
    ) THEN
        CREATE TYPE meta.capability_class AS ENUM (
            'open_vector_full',
            'open_vector_partial',
            'open_vector_derived',
            'open_raster_no_numbers',
            'licensed_vector_configured',
            'unavailable'
        );
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS meta.state_layer_status (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    layer_name          text NOT NULL CHECK (
                            layer_name IN (
                                'flurstuecke',
                                'gebaeude',
                                'nutzung',
                                'katasterbezirke',
                                'verwaltungseinheiten'
                            )
                        ),
    capability_class    meta.capability_class NOT NULL,
    source_mode         text NOT NULL DEFAULT 'central_postgis'
                        CHECK (source_mode IN ('central_postgis', 'raster_proxy', 'live_upstream', 'derived_sql', 'unavailable')),
    source_stand_date   date,
    last_success_at     timestamptz,
    last_attempt_at     timestamptz,
    last_status         text NOT NULL DEFAULT 'pending'
                        CHECK (last_status IN ('pending', 'ok', 'failed', 'skipped')),
    last_error          text,
    feature_count       bigint NOT NULL DEFAULT 0 CHECK (feature_count >= 0),
    source_url          text,
    license_id          text NOT NULL,
    license_url         text,
    attribution_text    text NOT NULL,
    PRIMARY KEY (land_code, layer_name)
);

CREATE TABLE IF NOT EXISTS meta.ingestion_runs (
    run_id              uuid PRIMARY KEY,
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6]|DE)$'),
    layer_name          text NOT NULL,
    started_at          timestamptz NOT NULL DEFAULT now(),
    finished_at         timestamptz,
    status              text NOT NULL CHECK (status IN ('running', 'ok', 'failed', 'skipped')),
    rows_staged         bigint NOT NULL DEFAULT 0 CHECK (rows_staged >= 0),
    rows_invalid_fixed  bigint NOT NULL DEFAULT 0 CHECK (rows_invalid_fixed >= 0),
    duration_s          double precision,
    error_detail        text,
    etag_or_hash        text
);

CREATE INDEX IF NOT EXISTS idx_ingestion_runs_land_layer_started
    ON meta.ingestion_runs (land_code, layer_name, started_at DESC);

CREATE TABLE IF NOT EXISTS meta.state_boundaries (
    land_code           char(2) PRIMARY KEY CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    land_name           text NOT NULL,
    iso_code            text NOT NULL,
    source_stand_date   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_state_boundaries_geom
    ON meta.state_boundaries USING GIST (geom);
