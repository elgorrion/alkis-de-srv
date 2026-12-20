-- 005_mvt_functions.sql
-- PostGIS ST_AsMVT tile functions for MapLibre Martin (2.1.0).
-- Canonical storage is EPSG:25832; tiles are emitted in Web Mercator (EPSG:3857).

-- Clamp Web Mercator tile envelope (with buffer margin) to Germany's padded EPSG:3857
-- extent before reprojecting to EPSG:25832 so world/edge tiles never trigger PROJ errors
-- or scan tables outside Germany.
CREATE OR REPLACE FUNCTION public._mvt_bounds_25832(z integer, x integer, y integer)
RETURNS geometry(Geometry, 25832)
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
SELECT CASE
    WHEN geom_clamped IS NULL OR ST_IsEmpty(geom_clamped) THEN NULL
    ELSE ST_Transform(geom_clamped, 25832)
END
FROM (
    SELECT ST_Intersection(
        ST_TileEnvelope(z, x, y, margin => 0.015625),
        ST_MakeEnvelope(500000.0, 5850000.0, 1900000.0, 7600000.0, 3857)
    ) AS geom_clamped
) AS clipped;
$$;

-- EPSG:25832 simplification tolerance in metres for administrative/district boundary outlines.
CREATE OR REPLACE FUNCTION public._mvt_simplify_tol_m(z integer)
RETURNS double precision
LANGUAGE sql
IMMUTABLE
PARALLEL SAFE
AS $$
SELECT CASE
    WHEN z >= 15 THEN 0.0
    ELSE 320.0 / power(2.0, GREATEST(z, 4) - 5)
END;
$$;

-- Progressive parcel LOD:
--   z < 14:     empty (sub-pixel parcels suppressed)
--   z 14..15:   geometry-only (0 attributes; cuts MVT payload ~3x)
--   z >= 16:    3 lightweight Identify fields (flstkennz, flurstueck_label, amtliche_flaeche)
CREATE OR REPLACE FUNCTION public.mvt_flurstuecke(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
SELECT CASE
    WHEN z < 14 THEN ''::bytea
    WHEN z < 16 THEN (
        WITH
            bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
            bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
            mvtgeom AS (
                SELECT
                    ST_AsMVTGeom(ST_Transform(f.geom, 3857), b3857.geom, 4096, 64, true) AS geom
                FROM public.flurstuecke f, bounds_3857 b3857, bounds_25832 b25832
                WHERE b25832.geom IS NOT NULL
                  AND f.geom && b25832.geom
            )
        SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'flurstuecke', 4096, 'geom'), ''::bytea)
        FROM mvtgeom
        WHERE geom IS NOT NULL
    )
    ELSE (
        WITH
            bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
            bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
            mvtgeom AS (
                SELECT
                    f.flstkennz,
                    f.flurstueck_label,
                    f.amtliche_flaeche,
                    ST_AsMVTGeom(ST_Transform(f.geom, 3857), b3857.geom, 4096, 64, true) AS geom
                FROM public.flurstuecke f, bounds_3857 b3857, bounds_25832 b25832
                WHERE b25832.geom IS NOT NULL
                  AND f.geom && b25832.geom
            )
        SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'flurstuecke', 4096, 'geom'), ''::bytea)
        FROM mvtgeom
        WHERE geom IS NOT NULL
    )
END;
$$;

CREATE OR REPLACE FUNCTION public.mvt_flurstuecke_labels(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    mvtgeom AS (
        SELECT
            f.flurstueck_label,
            ST_AsMVTGeom(ST_Transform(f.label_pt, 3857), b3857.geom, 4096, 64, true) AS geom
        FROM public.flurstuecke f, bounds_3857 b3857, bounds_25832 b25832
        WHERE z >= 15
          AND b25832.geom IS NOT NULL
          AND f.flurstueck_label IS NOT NULL
          AND f.label_pt && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'flurstuecke_labels', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

CREATE OR REPLACE FUNCTION public.mvt_gebaeude(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    mvtgeom AS (
        SELECT
            ST_AsMVTGeom(ST_Transform(g.geom, 3857), b3857.geom, 4096, 64, true) AS geom
        FROM public.gebaeude g, bounds_3857 b3857, bounds_25832 b25832
        WHERE z >= 14
          AND b25832.geom IS NOT NULL
          AND g.geom && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'gebaeude', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

-- Standalone optional land-use tile source (published separately as /tiles/mvt_nutzung;
-- excluded from the default mvt_alkis composite so overview zooms stay fast).
CREATE OR REPLACE FUNCTION public.mvt_nutzung(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    mvtgeom AS (
        SELECT
            n.nutzungsart_gruppe,
            ST_AsMVTGeom(ST_Transform(n.geom, 3857), b3857.geom, 4096, 64, true) AS geom
        FROM public.nutzung n, bounds_3857 b3857, bounds_25832 b25832
        WHERE z >= 13
          AND b25832.geom IS NOT NULL
          AND n.geom && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'nutzung', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

CREATE OR REPLACE FUNCTION public.mvt_katasterbezirke(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    tol AS (SELECT public._mvt_simplify_tol_m(z) AS m),
    mvtgeom AS (
        SELECT
            k.bezirk_typ,
            k.name,
            ST_AsMVTGeom(
                ST_Transform(
                    CASE
                        WHEN tol.m > 0 THEN ST_Simplify(ST_Boundary(k.geom), tol.m)
                        ELSE ST_Boundary(k.geom)
                    END,
                    3857
                ),
                b3857.geom,
                4096,
                64,
                true
            ) AS geom
        FROM public.katasterbezirke k, bounds_3857 b3857, bounds_25832 b25832, tol
        WHERE z >= 9
          AND b25832.geom IS NOT NULL
          AND (k.bezirk_typ = 'gemarkung' OR z >= 12)
          AND k.geom && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'katasterbezirke', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

CREATE OR REPLACE FUNCTION public.mvt_verwaltungseinheiten(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    tol AS (SELECT public._mvt_simplify_tol_m(z) AS m),
    mvtgeom AS (
        SELECT
            v.ebene,
            v.name,
            ST_AsMVTGeom(
                ST_Transform(
                    CASE
                        WHEN tol.m > 0 THEN ST_Simplify(ST_Boundary(v.geom), tol.m)
                        ELSE ST_Boundary(v.geom)
                    END,
                    3857
                ),
                b3857.geom,
                4096,
                64,
                true
            ) AS geom
        FROM public.verwaltungseinheiten v, bounds_3857 b3857, bounds_25832 b25832, tol
        WHERE z >= 5
          AND b25832.geom IS NOT NULL
          AND (
              v.ebene = 'land'
              OR (v.ebene IN ('regbez', 'kreis') AND z >= 8)
              OR (v.ebene = 'gemeinde' AND z >= 10)
          )
          AND v.geom && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'verwaltungseinheiten', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

CREATE OR REPLACE FUNCTION public.mvt_coverage_status(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
WITH
    bounds_3857 AS (SELECT ST_TileEnvelope(z, x, y) AS geom),
    bounds_25832 AS (SELECT public._mvt_bounds_25832(z, x, y) AS geom),
    tol AS (SELECT public._mvt_simplify_tol_m(z) AS m),
    mvtgeom AS (
        SELECT
            sb.land_code,
            sb.land_name,
            sb.iso_code,
            COALESCE(sls.capability_class::text, 'unavailable') AS flurstuecke_capability,
            COALESCE(sls.source_mode, 'unavailable') AS source_mode,
            sls.license_id,
            sls.attribution_text,
            ST_AsMVTGeom(
                ST_Transform(
                    CASE
                        WHEN tol.m > 0 THEN ST_Simplify(ST_Boundary(sb.geom), tol.m)
                        ELSE ST_Boundary(sb.geom)
                    END,
                    3857
                ),
                b3857.geom,
                4096,
                64,
                true
            ) AS geom
        FROM meta.state_boundaries sb
        LEFT JOIN meta.state_layer_status sls
            ON sls.land_code = sb.land_code AND sls.layer_name = 'flurstuecke',
            bounds_3857 b3857,
            bounds_25832 b25832,
            tol
        WHERE z BETWEEN 4 AND 12
          AND b25832.geom IS NOT NULL
          AND sb.geom && b25832.geom
    )
SELECT COALESCE(ST_AsMVT(mvtgeom.*, 'coverage_status', 4096, 'geom'), ''::bytea)
FROM mvtgeom
WHERE geom IS NOT NULL;
$$;

-- Composite Germany-wide multi-layer tile source for single-endpoint QGIS / MapLibre styling.
-- Excludes mvt_nutzung (published separately at /tiles/mvt_nutzung) to keep overview tiles lean.
CREATE OR REPLACE FUNCTION public.mvt_alkis(z integer, x integer, y integer)
RETURNS bytea
LANGUAGE sql
STABLE
PARALLEL SAFE
AS $$
SELECT
    (CASE WHEN z BETWEEN 4 AND 12 THEN public.mvt_coverage_status(z, x, y) ELSE ''::bytea END)
    || (CASE WHEN z >= 5 THEN public.mvt_verwaltungseinheiten(z, x, y) ELSE ''::bytea END)
    || (CASE WHEN z >= 9 THEN public.mvt_katasterbezirke(z, x, y) ELSE ''::bytea END)
    || (CASE WHEN z >= 14 THEN public.mvt_gebaeude(z, x, y) ELSE ''::bytea END)
    || (CASE WHEN z >= 14 THEN public.mvt_flurstuecke(z, x, y) ELSE ''::bytea END)
    || (CASE WHEN z >= 15 THEN public.mvt_flurstuecke_labels(z, x, y) ELSE ''::bytea END);
$$;
