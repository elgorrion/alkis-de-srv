-- 003_additional_layers.sql
-- Remaining 4 canonical Zero-PII layers, each LIST-partitioned across all 16 federal states.

-- 1. Building footprints (gebaeude)
CREATE TABLE IF NOT EXISTS public.gebaeude (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    source_oid          text NOT NULL,
    gebaeude_funktion   text,
    nutzung_text        text,
    geschosse           integer,
    gemeinde_code       text,
    gemeinde_name       text,
    lagebezeichnung     text,
    source_updated_at   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL,
    PRIMARY KEY (land_code, source_oid)
) PARTITION BY LIST (land_code);

CREATE INDEX IF NOT EXISTS idx_gebaeude_geom
    ON public.gebaeude USING GIST (geom);

-- 2. Actual land use (nutzung / Tatsaechliche Nutzung)
CREATE TABLE IF NOT EXISTS public.nutzung (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    source_oid          text NOT NULL,
    nutzungsart_gruppe  text,
    nutzungsart         text,
    bezeichnung         text,
    name                text,
    source_updated_at   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL,
    PRIMARY KEY (land_code, source_oid)
) PARTITION BY LIST (land_code);

CREATE INDEX IF NOT EXISTS idx_nutzung_geom
    ON public.nutzung USING GIST (geom);

-- 3. Cadastral districts (katasterbezirke: Gemarkungen & Fluren)
CREATE TABLE IF NOT EXISTS public.katasterbezirke (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    bezirk_typ          text NOT NULL CHECK (bezirk_typ IN ('gemarkung', 'flur')),
    schluessel          text NOT NULL,
    name                text,
    gemeinde_code       text,
    gemeinde_name       text,
    source_oid          text NOT NULL,
    source_updated_at   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL,
    label_pt            geometry(Point, 25832) NOT NULL,
    PRIMARY KEY (land_code, bezirk_typ, schluessel, source_oid)
) PARTITION BY LIST (land_code);

CREATE INDEX IF NOT EXISTS idx_katasterbezirke_geom
    ON public.katasterbezirke USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_katasterbezirke_label_pt
    ON public.katasterbezirke USING GIST (label_pt);

-- 4. Administrative units (verwaltungseinheiten)
CREATE TABLE IF NOT EXISTS public.verwaltungseinheiten (
    land_code           char(2) NOT NULL CHECK (land_code ~ '^(0[1-9]|1[0-6])$'),
    ebene               text NOT NULL CHECK (ebene IN ('land', 'regbez', 'kreis', 'gemeinde')),
    schluessel          text NOT NULL,
    name                text NOT NULL,
    source_oid          text NOT NULL,
    source_updated_at   date,
    ingested_at         timestamptz NOT NULL DEFAULT now(),
    geom                geometry(MultiPolygon, 25832) NOT NULL,
    label_pt            geometry(Point, 25832) NOT NULL,
    PRIMARY KEY (land_code, ebene, schluessel, source_oid)
) PARTITION BY LIST (land_code);

CREATE INDEX IF NOT EXISTS idx_verwaltungseinheiten_geom
    ON public.verwaltungseinheiten USING GIST (geom);

CREATE INDEX IF NOT EXISTS idx_verwaltungseinheiten_label_pt
    ON public.verwaltungseinheiten USING GIST (label_pt);

DO $$
DECLARE
    tbl text;
    code text;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'gebaeude',
        'nutzung',
        'katasterbezirke',
        'verwaltungseinheiten'
    ]
    LOOP
        FOREACH code IN ARRAY ARRAY[
            '01','02','03','04','05','06','07','08',
            '09','10','11','12','13','14','15','16'
        ]
        LOOP
            EXECUTE format(
                'CREATE TABLE IF NOT EXISTS public.%I PARTITION OF public.%I FOR VALUES IN (%L);',
                tbl || '_' || code, tbl, code
            );
        END LOOP;
    END LOOP;
END
$$;
