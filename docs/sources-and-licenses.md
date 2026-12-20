# Data Sources, Licenses & Zero-PII Policy

## Single Source of Truth

All 16 federal states (*Bundesländer*) plus BKG `VG250` are declared in [config/sources.yaml](../config/sources.yaml). Runtime attribution notices for any map extent are served dynamically from:

```text
GET /v1/attributions?bbox=<minx>,<miny>,<maxx>,<maxy>&crs=EPSG:25832
```

This repository ships code, SQL schemas, configuration, styles, and synthetic test fixtures only (Apache-2.0). No official German geodata is bundled in Git or Docker images.

## Summary of Configured Sources (16 States + BKG VG250)

All entries default to `quarterly` updates with conditional `ETag` / `Last-Modified` caching. Canonical URLs, feature types, and exact attribution templates live in [config/sources.yaml](../config/sources.yaml).

| Code | State | Native CRS | `flurstuecke` Transport | Schema Mapper | Data License |
|---|---|---|---|---|---|
| `01` | Schleswig-Holstein | `EPSG:25832` | `atom_stored_query` (2-level INSPIRE ATOM; `katasterbezirke` via `sql_derived`) | `ave` | `CC BY 4.0` |
| `02` | Hamburg | `EPSG:25832` | `quadtree_wfs` | `ave` | `dl-de/by-2-0` |
| `03` | Niedersachsen | `EPSG:25832` | `bulk_gpkg_index` (STAC, 45 counties) | `ave` | `CC BY 4.0` |
| `04` | Bremen | `EPSG:25832` | `quadtree_wfs` (`katasterbezirke` via `sql_derived`) | `hb_ax` | `CC BY 4.0` |
| `05` | Nordrhein-Westfalen | `EPSG:25832` | `bulk_gpkg_index` (53 county ZIPs) | `ave` | `dl-de/zero-2-0` |
| `06` | Hessen | `EPSG:25832` | `quadtree_wfs` | `ave` | `HVGG Open (zero-equivalent)` |
| `07` | Rheinland-Pfalz | `EPSG:25832` | `paged_wfs` | `ave` | `dl-de/by-2-0` |
| `08` | Baden-Württemberg | `EPSG:25832` | `paged_wfs` | `bw_nora` | `dl-de/by-2-0` |
| `09` | Bayern | `EPSG:25832` | `raster_proxy` (`open_raster_no_numbers`; 4 other layers open vector) | `by_opendata` | `CC BY 4.0` |
| `10` | Saarland | `EPSG:25832` | `paged_wfs` | `sl_arcgis` | `dl-de/by-2-0` |
| `11` | Berlin | `EPSG:25833` | `paged_wfs` | `be_alkis` | `dl-de/zero-2-0` |
| `12` | Brandenburg | `EPSG:25833` | `bulk_shp_zip` (18 county ZIPs) | `ave` | `dl-de/by-2-0` |
| `13` | Mecklenburg-Vorpommern | `EPSG:25833` | `quadtree_wfs` | `ave` | `dl-de/by-2-0` |
| `14` | Sachsen | `EPSG:25833` | `quadtree_wfs` | `ave` | `dl-de/by-2-0` |
| `15` | Sachsen-Anhalt | `EPSG:25832` | `quadtree_wfs` (`katasterbezirke` via `sql_derived`) | `ave` | `dl-de/by-2-0` |
| `16` | Thüringen | `EPSG:25832` | `quadtree_wfs` | `ave` | `CC BY 4.0` |
| — | BKG `VG250` | `EPSG:25832` | `bulk_gpkg_index` (base boundaries & Bavaria clip) | `bkg_vg250` | `dl-de/by-2-0` |

## Bavaria (`09`) Honesty & BYO Licensed Override

- **Open Data vector layers (`CC BY 4.0`):** `gebaeude` (*Hausumringe*), `nutzung` (*Tatsächliche Nutzung*), `katasterbezirke`, and `verwaltungseinheiten` are ingested directly from official Bavarian Open Data downloads.
- **Parcels (`flurstuecke`):** Official Bavarian vector parcels remain restricted (`HTTP 401`). By default, `alkis-de-srv` marks Bavaria `flurstuecke` as `open_raster_no_numbers` and serves Bavaria's open `ALKIS®-Parzellarkarte` WMS (`CC BY 4.0`, no parcel numbers) through MapProxy clipped to Bavaria's border.
- **BYO Licensed Extension:** Operators with an official LDBV agreement or purchased extract can create a gitignored `config/sources.local.yaml` overriding `"09".layers.flurstuecke` to `adapter: quadtree_wfs` (or `paged_wfs`) with `env_basic_auth: [ALKIS_BY_WFS_USER, ALKIS_BY_WFS_PASS]`, or `adapter: local_ogr` pointing to `/data/licensed/by/`. The ingestion pipeline automatically switches Bavaria's coverage class to `licensed_vector_configured`.

## Zero-PII Policy & Operator Response Path

Personal owner (*Eigentümer*) and land register (*Grundbuch* / *Buchungsblatt*) attributes are strictly excluded across all layers:

- Input normalization fails closed (`PIIViolationError`) if any upstream attribute matches forbidden owner/personal column patterns.
- Output rows fail closed if any key is outside the canonical DDL allowlist (`CANONICAL_COLUMNS`).
- PostGIS DDL contains zero owner or personal columns.

**Operator response if an upstream schema change triggers `PIIViolationError`:**

1. Inspect the failed run detail in `/v1/status` or `meta.ingestion_runs` (live data remains unaffected).
2. Confirm whether the upstream feed unexpectedly started emitting personal/owner columns (if so, report to the state geodata agency and keep ingestion paused for that state).
3. If the upstream renamed a benign cadastral field that falsely triggered a pattern, update the relevant mapper in `src/alkis_de_srv/normalize/mappers.py` with a regression test in `tests/contract/`.
