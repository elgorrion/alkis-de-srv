# AGENTS.md — alkis-de-srv

## Overview

`alkis-de-srv` is an independent open-source (Apache-2.0) server stack providing a Germany-wide, schema-normalized, attribution-aware ALKIS cadastral base service strictly without personal owner data (*Eigentümer*) for QGIS Desktop and OGC clients.

## Stack & Versions

- **Runtime & Tooling:** Python 3.15 managed with `uv` (`pyproject.toml`); linting/formatting with `ruff` and type checking with `ty`.
- **Database:** PostgreSQL 19 + PostGIS 3.7 (`postgis/postgis:19-3.7-alpine`), `EPSG:25832` canonical storage, `LIST (land_code)` partitioning across `01`..`16`
- **Serving:** Caddy (`2.11.9-alpine`) edge gateway -> MapLibre Martin (MVT), pygeoapi (`0.25.0`, OAPIF Part 1 & Part 2 CRS), MapProxy (`8.1.1`, Bavaria raster fallback), FastAPI (`/v1/*` contract + `lite` live proxy)
- **Profiles:** `central` (default, full PostGIS-backed stack) and `lite` (zero-DB gateway + API + MapProxy)

## Repository Layout

- `config/` — `sources.yaml` (16-state + BKG VG250 declarative registry), `martin.yaml`, `pygeoapi.yaml`, `mapproxy.yaml`, `Caddyfile`
- `sql/` — Idempotent PostGIS migrations (`001`–`005`) for `meta`, 5 partitioned layers, MVT tile functions, and serving views
- `src/alkis_de_srv/` — `config.py`, `models.py`, `normalize/`, `adapters/`, `ingest/`, `api/`
- `styles/` — MapLibre GL `alkis-cadastre.style.json`, QGIS `.qml` styles, and Jinja2 `alkis-de.qlr.j2`
- `docker/` — `Dockerfile.api`, `Dockerfile.ingestor`, `Dockerfile.mapproxy`
- `tests/` — `unit/`, `contract/`, `integration/`, `live_canary/`

## Key Commands & Test Gates

```bash
uv sync --group dev
uv run ruff check src tests
uv run ty check src tests
uv run pytest tests/unit tests/contract
```

Docker Compose verification:

```bash
docker compose --profile central up -d --build
docker compose --profile lite up -d --build
```

## Non-Goals & Hard Invariants

- **Zero PII / No owner data:** Never store, map, or pass through *Eigentümer* / *Grundbuch* attributes. All ingestion enforces an explicit column allowlist (fail-closed).
- **No bundled upstream or proprietary geodata:** Keep Git clean of state extracts and private credentials. Operator overrides belong in gitignored `config/sources.local.yaml`.
- **Per-state honesty:** Bavaria (`09`) `flurstuecke` defaults to `open_raster_no_numbers` via cached `ALKIS®-Parzellarkarte` WMTS/WMS clipped to Bavaria's polygon.
- **Per-state isolation:** Ingestion stages into `staging.*`, runs quality gates, and atomically swaps one partition via `DETACH PARTITION CONCURRENTLY` + `ATTACH PARTITION`.
