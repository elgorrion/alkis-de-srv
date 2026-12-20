-- 002_flurstuecke.sql
-- Canonical Zero-PII cadastral parcel table partitioned by LIST (land_code).
-- Strictly excludes personal owner (Eigentuemer / Grundbuch) attributes.

CREATE TABLE IF NOT EXISTS public.flurstuecke (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    flstkennz           text NOT NULL CHECK (flstkennz ~ '^[0-9]{18}[0-9_]{2}$'),
    land_name           text NOT NULL,
    gemarkung_code      text NOT NULL,
    gemarkung_name      text,
    flur_code           text,
    zaehler             text,
    nenner              text,
    flurstueck_label    text,
    amtliche_flaeche    double precision,
    gemeinde_code       text,
    gemeinde_name       text,
    lagebezeichnung     text,
    nutzungsart_text    text,
    source_oid          text NOT NULL,
    source_updated_at   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL,
    label_pt            geometry(Point, 25832) NOT NULL,
    PRIMARY KEY (land_code, flstkennz, source_oid)
) PARTITION BY LIST (land_code);

CREATE INDEX IF NOT EXISTS idx_flurstuecke_geom
    ON public.flurstuecke USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_flurstuecke_label_pt
    ON public.flurstuecke USING GIST (label_pt);

CREATE INDEX IF NOT EXISTS idx_flurstuecke_flstkennz
    ON public.flurstuecke (flstkennz);

CREATE INDEX IF NOT EXISTS idx_flurstuecke_gemarkung_zae_nen
    ON public.flurstuecke (gemarkung_code, zaehler, nenner);

DO $$
DECLARE
    code text;
BEGIN
    FOREACH code IN ARRAY ARRAY[
        '01','02','03','04','05','06','07','08',
        '09','10','11','12','13','14','15','16'
    ]
    LOOP
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS public.flurstuecke_%s PARTITION OF public.flurstuecke FOR VALUES IN (%L);',
            code, code
        );
    END LOOP;
END
$$;
