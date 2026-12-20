# QGIS Desktop Guide

`alkis-de-srv` works natively in QGIS Desktop with **zero custom plugins**.

## One-Click Setup (`.qlr`)

Download the live QGIS Layer Definition matching your project's ETRS89 UTM zone:

```text
# West / Center / South Germany (EPSG:25832 — default):
http://localhost:8080/v1/qgis/alkis-de.qlr?crs=EPSG:25832

# Eastern Germany: BE, BB, MV, SN (EPSG:25833):
http://localhost:8080/v1/qgis/alkis-de.qlr?crs=EPSG:25833
```

Drag and drop `alkis-de.qlr` onto the QGIS Layers panel (or use **Layer → Add from Layer Definition File…**).

In the `central` profile, this adds a single group containing:

- **ALKIS DE — Vector Tiles (Visual Overview, EPSG:3857):** Fast cartographic rendering across Germany (`flurstuecke`, deduplicated `flurstuecke_labels`, `gebaeude`, `nutzung`, `katasterbezirke`, `verwaltungseinheiten`, `coverage_status`) styled via `/v1/styles/alkis-cadastre.style.json`.
- **ALKIS DE — Flurstücke Exact (`EPSG:25832` / `EPSG:25833`, ≤ 1:5000):** Exact unclipped ETRS89 parcel geometries for Identify, Snapping, Selection, and Attribute Table queries, scale-gated to ≤ 1:5,000.
- **ALKIS DE — Coverage & Attribution Status:** Per-state coverage polygons distinguishing full open vectors, derived layers, and Bavaria's raster fallback.
- **ALKIS BY — Parzellarkarte Raster Fallback (`EPSG:25832`, No Parcel Numbers):** Cached WMTS layer in native `EPSG:25832` (`utm32n`, no double raster resampling). On initial cold boot MapProxy clips to an approximate bootstrap polygon until you run `docker compose --profile ingest run --rm ingestor ingest-vg250 --cache-dir /data/vg250 --bavaria-clip-path /data/vg250/vg250_by.gpkg` (which also matches the container default `VG250_GPKG_PATH=/data/vg250/vg250_by.gpkg`), installing the official BKG `VG250` Bavaria boundary into the shared `vg250_data` volume (restart `mapproxy` to load it).

In the `lite` profile, `.qlr` binds the Bavaria WMTS fallback cleanly (with `/v1/coverage` and `/v1/attributions` recorded as group custom properties) without broken `/tiles` or `/ogc` URLs.

## Geodetic Accuracy & CRS Discipline

- **Project CRS:** Set your QGIS project CRS to `EPSG:25832` (west/center/south, 12 states) or `EPSG:25833` (Berlin, Brandenburg, Mecklenburg-Vorpommern, Saxony). Both share the **ETRS89 (GRS 1980)** datum, so `EPSG:25832 ↔ EPSG:25833` reprojection in `/ogc` is sub-millimetre reversible without datum shift.
- **Ellipsoidal measurements:** Enable ellipsoidal distance/area measurements on **`GRS 1980 (EPSG:7019)`** under *Project → Properties → General → Measurements* so measurements remain unaffected by UTM zone scale factors.
- **Official parcel area:** Always read the **`amtliche_flaeche`** attribute (verbatim official cadastral area in m²), never planar `$area`.
- **Snapping and coordinate readout:** Use the **OAPIF Exact** layer (`EPSG:25832`/`EPSG:25833`), never the `EPSG:3857` Vector Tiles layer and never `CRS84` / `EPSG:4326` (ETRS89↔WGS84 plate drift is ~0.7–0.9 m; MVT tiles quantize vertices to ~0.3 m at z=15).

## Attribution for Prints & Exports

Before publishing a map export covering a specific extent, query:

```text
GET /v1/attributions?bbox=<minx>,<miny>,<maxx>,<maxy>&crs=EPSG:25832
```

Copy `combined_notice` into your QGIS Print Layout copyright label to satisfy all applicable state *Quellenvermerk* requirements.
