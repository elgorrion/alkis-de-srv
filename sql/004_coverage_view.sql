-- 004_coverage_view.sql
-- Read-only serving views with single-column deterministic fid keys for OGC API - Features (pygeoapi).

CREATE OR REPLACE VIEW public.v_flurstuecke AS
SELECT
    land_code || ':' || flstkennz || ':' || source_oid AS fid,
    land_code,
    flstkennz,
    land_name,
    gemarkung_code,
    gemarkung_name,
    flur_code,
    zaehler,
    nenner,
    flurstueck_label,
    amtliche_flaeche,
    gemeinde_code,
    gemeinde_name,
    lagebezeichnung,
    nutzungsart_text,
    source_oid,
    source_updated_at,
    ingested_at,
    geom
FROM public.flurstuecke;

CREATE OR REPLACE VIEW public.v_gebaeude AS
SELECT
    land_code || ':' || source_oid AS fid,
    land_code,
    source_oid,
    gebaeude_funktion,
    nutzung_text,
    geschosse,
    gemeinde_code,
    gemeinde_name,
    lagebezeichnung,
    source_updated_at,
    ingested_at,
    geom
FROM public.gebaeude;

CREATE OR REPLACE VIEW public.v_nutzung AS
SELECT
    land_code || ':' || source_oid AS fid,
    land_code,
    source_oid,
    nutzungsart_gruppe,
    nutzungsart,
    bezeichnung,
    name,
    source_updated_at,
    ingested_at,
    geom
FROM public.nutzung;

CREATE OR REPLACE VIEW public.v_katasterbezirke AS
SELECT
    land_code || ':' || bezirk_typ || ':' || schluessel || ':' || source_oid AS fid,
    land_code,
    bezirk_typ,
    schluessel,
    name,
    gemeinde_code,
    gemeinde_name,
    source_oid,
    source_updated_at,
    ingested_at,
    geom
FROM public.katasterbezirke;

CREATE OR REPLACE VIEW public.v_verwaltungseinheiten AS
SELECT
    land_code || ':' || ebene || ':' || schluessel || ':' || source_oid AS fid,
    land_code,
    ebene,
    schluessel,
    name,
    source_oid,
    source_updated_at,
    ingested_at,
    geom
FROM public.verwaltungseinheiten;

CREATE OR REPLACE VIEW public.v_coverage_status AS
SELECT
    sb.land_code || ':' || COALESCE(sls.layer_name, 'flurstuecke') AS fid,
    sb.land_code,
    sb.land_name,
    sb.iso_code,
    COALESCE(sls.layer_name, 'flurstuecke') AS layer_name,
    COALESCE(sls.capability_class::text, 'unavailable') AS capability_class,
    COALESCE(sls.source_mode, 'unavailable') AS source_mode,
    sls.source_stand_date,
    sls.last_success_at,
    sls.last_status,
    COALESCE(sls.feature_count, 0) AS feature_count,
    sls.license_id,
    sls.license_url,
    sls.attribution_text,
    sb.geom
FROM meta.state_boundaries sb
LEFT JOIN meta.state_layer_status sls
    ON sls.land_code = sb.land_code;
