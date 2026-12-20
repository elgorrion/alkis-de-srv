# QGIS Desktop Guide

`alkis-de-srv` works natively in QGIS Desktop with **zero custom plugins**.

## One-Click Setup (`.qlr`)

1. Download the live QGIS Layer Definition from your server:
   ```text
   http://localhost:8080/v1/qgis/alkis-de.qlr
   ```
2. Drag and drop `alkis-de.qlr` onto the QGIS Layers panel (or use **Layer → Add from Layer Definition File…**).

In the `central` profile, this adds a single group containing:

- **ALKIS DE — Vector Tiles (All 5 Layers):** Smooth cartographic rendering across all of Germany (`flurstuecke`, deduplicated `flurstuecke_labels`, `gebaeude`, `nutzung`, `katasterbezirke`, `verwaltungseinheiten`, `coverage_status`) styled via `/v1/styles/alkis-cadastre.style.json`.
- **ALKIS DE — Flurstücke Exact (OAPIF ≤ 1:5000):** Exact unclipped `EPSG:25832` parcel geometries for Identify, Snapping, Selection, and Attribute Table queries, scale-gated to ≤ 1:5,000.
- **ALKIS DE — Coverage & Attribution Status:** Per-state coverage polygons distinguishing full open vectors, derived layers, and Bavaria's raster fallback.
- **ALKIS BY — Parzellarkarte Raster Fallback (No Parcel Numbers):** Cached WMTS layer clipped strictly to Bavaria's boundary.

In the `lite` profile, `.qlr` includes Bavaria's WMTS fallback and `/v1/coverage` without broken `/tiles` or `/ogc` URLs.

## Attribution for Prints & Exports

Before publishing a map export covering a specific extent, query:

```text
GET /v1/attributions?bbox=<minx>,<miny>,<maxx>,<maxy>&crs=EPSG:25832
```

Copy `combined_notice` into your QGIS Print Layout copyright label to satisfy all applicable state *Quellenvermerk* requirements.
