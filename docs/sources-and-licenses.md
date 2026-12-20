# Data Sources, Licenses & Zero-PII Policy

## Single Source of Truth

All 16 federal states (*Bundesländer*) plus BKG `VG250` are declared in [config/sources.yaml](../config/sources.yaml). Runtime attribution notices for any map extent are served dynamically from:

```text
GET /v1/attributions?bbox=<minx>,<miny>,<maxx>,<maxy>&crs=EPSG:25832
```

This repository ships code, SQL schemas, configuration, styles, and synthetic test fixtures only (Apache-2.0). No official German geodata is bundled in Git or Docker images.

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
