# Architecture

`alkis-de-srv` exposes a single HTTP origin behind Caddy (`2.11.9-alpine`) covering all 16 German federal states (*Bundesländer*) in one normalized, Zero-PII schema (`EPSG:25832`).

## Deployment Profiles

### `central` (Default)

```text
QGIS Desktop / OGC Clients
          │
          ▼  Single Public Origin (Caddy)
  ┌───────┼────────┬──────────┐
  │       │        │          │
/tiles   /ogc   /raster      /v1
  │       │        │          │
  ▼       ▼        ▼          ▼
Martin  pygeoapi MapProxy  FastAPI
(2.1.0) (0.25.0) (8.1.1)   (Python 3.15)
  │       │        │          │
  └───┬───┘        │          │
      ▼            ▼          │
  PostGIS 19   Bavaria Open   │
 (5×16 LIST    Parzellarkarte │
 partitions)   WMS (clipped)  │
      ▲                       │
      └─────── alkis-ingest ──┘
```

- **PostgreSQL 19 + PostGIS 3.7** stores 5 canonical layers (`flurstuecke`, `gebaeude`, `nutzung`, `katasterbezirke`, `verwaltungseinheiten`) partitioned by `LIST (land_code)` across `01`..`16`, plus `meta.state_layer_status`, `meta.ingestion_runs`, and `meta.state_boundaries`.
- **MapLibre Martin (`2.1.0`)** serves dynamic `ST_AsMVT` tiles (`/tiles/mvt_alkis/{z}/{x}/{y}`) using `--route-prefix /tiles`, including a dedicated `flurstuecke_labels` point layer (`ST_PointOnSurface`) to prevent duplicate labels across tile edges.
- **pygeoapi (`0.25.0`)** serves OGC API - Features Part 1 & Part 2 (CRS by Reference) over `public.v_*` views with `storage_crs: EPSG:25832` and outputs in `CRS84`, `EPSG:25832`, and `EPSG:25833`.
- **MapProxy (`8.1.1`)** caches Bavaria's open `ALKIS®-Parzellarkarte` WMS (`CC BY 4.0`) and clips it strictly to Bavaria's polygon (`clip: true`), returning transparent PNG tiles outside Bavaria.
- **FastAPI (`/v1/*`)** serves `/v1/coverage`, `/v1/status`, `/v1/attributions`, `/v1/search/parcels`, `/v1/qgis/alkis-de.qlr`, and `/v1/styles/*`.

### `lite` (Zero-DB Edge Profile)

Runs only `gateway-lite`, `api-lite`, and `mapproxy`. `/v1/live/features/{layer}` proxies bounded bounding boxes (`<= LIVE_PROXY_MAX_BBOX_KM2`, default `25 km²`) through the same canonical schema mappers and rejects oversized extents with `HTTP 400` so upstream WFS `CountDefault` caps never silently truncate results.

## Isolated Per-State Updates

Every ingestion run (`alkis-ingest run`) follows a fail-closed, zero-downtime swap:

1. Fetch via one of the declarative transport adapters (`bulk_gpkg_index`, `bulk_shp_zip`, `atom_stored_query`, `paged_wfs`, `quadtree_wfs`, `local_ogr`, or `sql_derived`).
2. Normalize to canonical `EPSG:25832` (preserving upstream `amtliche_flaeche` verbatim) and enforce the Zero-PII column allowlist.
3. Stage into `staging.<layer>_<land_code>_<run_id>`, run all 4 quality gates (Zero-PII allowlist, `flstkennz` regex & PK uniqueness, geometry validity & state bbox containment, and non-regression retention `>= 0.90`), and build `PRIMARY KEY` + `GIST` indexes before swapping.
4. Detach the live partition with `DETACH PARTITION ... CONCURRENTLY`, promote and attach the staged table in one short transaction, update `meta.*`, and drop the detached old table.
5. On any failure, drop the staging table, record `last_status = 'failed'` in `meta.*`, and leave the existing live partition untouched.
