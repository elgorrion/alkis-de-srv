# alkis-de-srv

Standalone, containerized, open-source server stack exposing a single Germany-wide, schema-normalized, **Zero-PII** ALKIS cadastral base service for QGIS Desktop and OGC clients.

## Features

- **Unified Germany-wide contract:** Normalizes all 16 *Bundesländer* (`EPSG:25832` and `EPSG:25833`, `ave:*`, `nora:*`, `alkis:*`, `adv:AX_*`, ArcGIS WFS, and Bavaria Open Data) into canonical `EPSG:25832` tables and uniform QGIS styling.
- **Zero personal owner data (*Eigentümer*):** Excluded permanently at mapper, allowlist, DDL, and API layers.
- **5 canonical layers + honesty metadata:** `flurstuecke`, `gebaeude`, `nutzung`, `katasterbezirke`, `verwaltungseinheiten`, plus `coverage_status`.
- **Honest Bavaria handling:** Open vector layers for buildings, land use, cadastral districts, and administrative units; cached `ALKIS®-Parzellarkarte` WMTS/WMS clipped to Bavaria's border for `flurstuecke` (`open_raster_no_numbers`) with a gitignored BYO licensed override hook (`config/sources.local.yaml`).
- **Two deployment profiles:**
  - `central` (default): PostGIS 19 (`LIST`-partitioned by `land_code`) + MapLibre Martin (MVT) + pygeoapi (OGC API - Features Part 1 & Part 2 CRS) + MapProxy (Bavaria WMTS/WMS) + FastAPI (`/v1/*`) + Caddy gateway.
  - `lite`: Zero-DB edge profile (Caddy + FastAPI bounded live proxy + MapProxy Bavaria raster).

## Public Endpoints

| Path | Service | Purpose |
|---|---|---|
| `/tiles/mvt_alkis/{z}/{x}/{y}` | MapLibre Martin | Multi-layer MVT vector tiles (`central` only) |
| `/ogc/collections/{layer}/items` | pygeoapi | Exact unclipped OGC API - Features Part 1 & Part 2 (`EPSG:25832`, `EPSG:25833`, `CRS84`) |
| `/raster/wmts/1.0.0/WMTSCapabilities.xml` | MapProxy | Bavaria `ALKIS®-Parzellarkarte` WMTS/WMS fallback clipped to Bavaria |
| `/v1/qgis/alkis-de.qlr` | FastAPI | Profile-aware one-click QGIS Layer Definition |
| `/v1/coverage`, `/v1/status` | FastAPI | Per-state × per-layer capability matrix and ingestion run history |
| `/v1/attributions?bbox=...` | FastAPI | Exact legal *Quellenvermerk* for any map extent |
| `/v1/search/parcels` | FastAPI | Germany-wide parcel lookup (`flstkennz`, `gemarkung`, `zaehler`/`nenner`) |
| `/v1/live/features/{layer}` | FastAPI | Bounded-bbox live proxy (`lite` profile, rejects oversized extents) |

## Quickstart

```bash
cp .env.example .env

# Full central stack:
docker compose --profile central up -d --build

# Or zero-DB lite stack:
docker compose --profile lite up -d --build
```

Download the ready-to-drop QGIS Layer Definition from:

```text
http://localhost:8080/v1/qgis/alkis-de.qlr
```

### Ingesting Data (`central` Profile)

```bash
# Seed 16-state capability and attribution metadata:
docker compose --profile ingest run --rm ingestor seed-meta

# Probe upstream state endpoints (read-only):
docker compose --profile ingest run --rm ingestor probe --all

# Ingest one or more states (isolated staging -> quality gates -> atomic partition swap):
docker compose --profile ingest run --rm ingestor run --state 05 --state 11
```

## Documentation

- [Architecture & Update Isolation](docs/architecture.md)
- [QGIS Desktop Setup Guide](docs/qgis-guide.md)
- [Data Sources, Licenses & Zero-PII Policy](docs/sources-and-licenses.md)

## Development & Tests

```bash
uv sync --group dev
uv run ruff check src tests
uv run ty check src tests
uv run pytest tests/unit tests/contract
```

## License & Data Attribution

- **Code, schemas, styles, and configuration:** Apache License 2.0 (see [LICENSE](LICENSE) and [NOTICE](NOTICE)).
- **Runtime geodata:** Not bundled. Downstream outputs remain subject to the upstream federal and state data licenses (`dl-de/by-2-0`, `dl-de/zero-2-0`, `CC BY 4.0`, HVGG) exposed at `/v1/attributions`.
