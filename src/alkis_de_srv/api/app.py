"""FastAPI app exposing /v1/coverage, /v1/status, /v1/attributions, /v1/search, /v1/qgis/*."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx
import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape
from psycopg import sql
from psycopg_pool import ConnectionPool, PoolTimeout
from pyproj.exceptions import CRSError
from shapely.geometry import box, mapping

from alkis_de_srv import __version__
from alkis_de_srv.adapters import BBoxTooLargeError, LiveWfsProxyAdapter
from alkis_de_srv.config import AppSettings, SourcesRegistry, load_sources_registry
from alkis_de_srv.models import (
    ALL_LAYERS,
    ALL_STATE_CODES,
    AttributionItem,
    AttributionsResponse,
    CapabilityClass,
    CoverageLayerSummary,
    CoverageMatrixResponse,
    DeploymentProfile,
    IngestionRunStatus,
    LayerName,
    ParcelSearchHit,
    ParcelSearchResponse,
    SourceMode,
    StateCoverageResponse,
    StatusResponse,
    default_source_mode,
)
from alkis_de_srv.normalize import PIIViolationError, normalize_batch, reproject_geometry
from alkis_de_srv.normalize.crs import AxisOrderError, _get_transformer


def _parse_bbox_25832(bbox_str: str, crs: str) -> tuple[float, float, float, float]:
    parts = [p.strip() for p in bbox_str.split(",")]
    if len(parts) != 4:
        raise HTTPException(status_code=400, detail="bbox must have 4 comma-separated numbers")
    try:
        minx, miny, maxx, maxy = (float(p) for p in parts)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid bbox numbers: {exc}") from exc
    if maxx <= minx or maxy <= miny:
        raise HTTPException(status_code=400, detail="bbox must satisfy minx < maxx and miny < maxy")

    if crs.upper() in ("EPSG:25832", "25832"):
        return (minx, miny, maxx, maxy)
    try:
        # Run axis-order sanity guard on the input bbox before densified bounds transform.
        reproject_geometry(box(minx, miny, maxx, maxy), source_crs=crs, auto_fix_axis=False)
        b = _get_transformer(crs, "EPSG:25832").transform_bounds(
            minx, miny, maxx, maxy, densify_pts=8
        )
    except (CRSError, AxisOrderError, ValueError) as exc:
        raise HTTPException(
            status_code=400, detail=f"Invalid CRS or bbox axis order: {exc}"
        ) from exc
    return (float(b[0]), float(b[1]), float(b[2]), float(b[3]))


def _intersecting_states_from_bboxes(
    registry: SourcesRegistry, bbox_25832: tuple[float, float, float, float] | None
) -> list[str]:
    if bbox_25832 is None:
        return list(ALL_STATE_CODES)
    query_box = box(*bbox_25832)
    matched: list[str] = []
    for code in ALL_STATE_CODES:
        st = registry.states[code]
        if box(*st.bbox_25832).intersects(query_box):
            matched.append(code)
    return matched


@lru_cache(maxsize=16)
def _load_maplibre_style_cached(style_path_str: str, base_url: str) -> dict[str, Any]:
    raw_text = Path(style_path_str).read_text(encoding="utf-8")
    rendered = raw_text.replace("{{PUBLIC_BASE_URL}}", base_url)
    return dict(json.loads(rendered))


@lru_cache(maxsize=32)
def _load_qml_cached(qml_path_str: str) -> str:
    return Path(qml_path_str).read_text(encoding="utf-8")


def create_app(
    *,
    settings: AppSettings | None = None,
    registry: SourcesRegistry | None = None,
    live_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    cfg = settings or AppSettings()
    reg = registry or load_sources_registry(cfg.sources_path, cfg.local_sources_path)
    jinja_env = Environment(
        loader=FileSystemLoader(str(cfg.styles_dir)),
        autoescape=select_autoescape(["xml", "html", "j2"]),
    )

    pool: ConnectionPool[psycopg.Connection[Any]] | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        nonlocal pool
        if cfg.alkis_profile == DeploymentProfile.CENTRAL:
            pool = ConnectionPool(
                conninfo=cfg.database_url,
                min_size=1,
                max_size=16,
                open=False,
                timeout=3.0,
                kwargs={"connect_timeout": 3},
            )
            pool.open(wait=False)
        try:
            yield
        finally:
            if pool is not None:
                pool.close()
                pool = None

    @contextmanager
    def db_connection() -> Generator[psycopg.Connection[Any] | None]:
        if cfg.alkis_profile == DeploymentProfile.LITE:
            yield None
            return
        if pool is not None:
            with ExitStack() as stack:
                try:
                    conn = stack.enter_context(pool.connection(timeout=3.0))
                except (psycopg.OperationalError, PoolTimeout):
                    yield None
                    return
                yield conn
            return
        conn: psycopg.Connection[Any] | None = None
        try:
            conn = psycopg.connect(cfg.database_url, connect_timeout=3)
        except psycopg.OperationalError:
            yield None
            return
        try:
            yield conn
        finally:
            conn.close()

    app = FastAPI(
        title="alkis-de-srv",
        version=__version__,
        description="Germany-wide, schema-normalized, Zero-PII ALKIS cadastral service API.",
        lifespan=lifespan,
    )

    @app.get("/")
    def landing() -> dict[str, Any]:
        base = cfg.normalized_base_url
        links: dict[str, str] = {
            "health": f"{base}/v1/health",
            "coverage": f"{base}/v1/coverage",
            "status": f"{base}/v1/status",
            "attributions": f"{base}/v1/attributions",
            "search_parcels": f"{base}/v1/search/parcels",
            "qgis_qlr": f"{base}/v1/qgis/alkis-de.qlr",
            "bavaria_raster_wmts": f"{base}/raster/wmts/1.0.0/WMTSCapabilities.xml",
        }
        if cfg.alkis_profile == DeploymentProfile.CENTRAL:
            links["vector_tiles"] = f"{base}/tiles/mvt_alkis"
            links["maplibre_style"] = f"{base}/v1/styles/alkis-cadastre.style.json"
            links["ogc_api_features"] = f"{base}/ogc"
        else:
            links["live_features"] = f"{base}/v1/live/features/flurstuecke"
        return {
            "service": "alkis-de-srv",
            "version": __version__,
            "profile": cfg.alkis_profile.value,
            "zero_pii": True,
            "links": links,
        }

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "profile": cfg.alkis_profile.value,
        }

    @app.get("/v1/coverage", response_model=CoverageMatrixResponse)
    def get_coverage() -> CoverageMatrixResponse:
        db_rows: dict[tuple[str, str], dict[str, Any]] = {}
        with db_connection() as conn:
            if conn is not None:
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT land_code, layer_name, capability_class::text, source_mode,
                                   source_stand_date, last_success_at, last_status,
                                   feature_count, license_id, license_url, attribution_text
                            FROM meta.state_layer_status
                            """
                        )
                        for row in cur.fetchall():
                            db_rows[(row[0], row[1])] = {
                                "capability_class": row[2],
                                "source_mode": row[3],
                                "source_stand_date": row[4],
                                "last_success_at": row[5],
                                "last_status": row[6],
                                "feature_count": int(row[7] or 0),
                                "license_id": row[8],
                                "license_url": row[9],
                                "attribution_text": row[10],
                            }
                    conn.commit()
                except psycopg.Error:
                    conn.rollback()
                    db_rows = {}

        lite_mode = cfg.alkis_profile == DeploymentProfile.LITE
        states_out: list[StateCoverageResponse] = []
        for code in ALL_STATE_CODES:
            st = reg.states[code]
            layers_map: dict[LayerName, CoverageLayerSummary] = {}
            for lyr in ALL_LAYERS:
                lcfg = st.layers[lyr]
                row_data = db_rows.get((code, str(lyr)))
                if row_data:
                    layers_map[lyr] = CoverageLayerSummary(
                        layer_name=lyr,
                        capability_class=CapabilityClass(row_data["capability_class"]),
                        source_mode=SourceMode(row_data["source_mode"]),
                        source_stand_date=row_data["source_stand_date"],
                        last_success_at=row_data["last_success_at"],
                        last_status=row_data["last_status"],
                        feature_count=row_data["feature_count"],
                        license_id=row_data["license_id"],
                        license_url=row_data["license_url"],
                        attribution_text=row_data["attribution_text"],
                    )
                else:
                    layers_map[lyr] = CoverageLayerSummary(
                        layer_name=lyr,
                        capability_class=lcfg.capability,
                        source_mode=default_source_mode(lcfg.capability, lite_mode=lite_mode),
                        last_status="live" if lite_mode else "pending",
                        feature_count=0,
                        license_id=st.license_id,
                        license_url=reg.license_url_for(st.license_id),
                        attribution_text=st.rendered_attribution(),
                    )
            states_out.append(
                StateCoverageResponse(
                    land_code=code,
                    land_name=st.name,
                    iso_code=st.iso_code,
                    native_crs=st.native_crs,
                    layers=layers_map,
                )
            )
        return CoverageMatrixResponse(
            profile=cfg.alkis_profile,
            generated_at=datetime.now(UTC),
            states=states_out,
        )

    @app.get("/v1/status", response_model=StatusResponse)
    def get_status() -> StatusResponse:
        if cfg.alkis_profile == DeploymentProfile.LITE:
            return StatusResponse(
                profile=cfg.alkis_profile,
                healthy=True,
                database_connected=False,
                state_layer_counts={},
                recent_runs=[],
            )
        counts: dict[str, int] = {}
        runs: list[IngestionRunStatus] = []
        with db_connection() as conn:
            if conn is None:
                return StatusResponse(
                    profile=cfg.alkis_profile,
                    healthy=False,
                    database_connected=False,
                )
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT layer_name, COALESCE(SUM(feature_count), 0)
                        FROM meta.state_layer_status
                        GROUP BY layer_name
                        """
                    )
                    for lyr_name, total in cur.fetchall():
                        counts[str(lyr_name)] = int(total)

                    cur.execute(
                        """
                        SELECT run_id::text, land_code, layer_name, started_at, finished_at,
                               status, rows_staged, rows_invalid_fixed, duration_s, error_detail
                        FROM meta.ingestion_runs
                        ORDER BY started_at DESC
                        LIMIT 50
                        """
                    )
                    for r in cur.fetchall():
                        runs.append(
                            IngestionRunStatus(
                                run_id=r[0],
                                land_code=r[1],
                                layer_name=r[2],
                                started_at=r[3],
                                finished_at=r[4],
                                status=r[5],
                                rows_staged=int(r[6] or 0),
                                rows_invalid_fixed=int(r[7] or 0),
                                duration_s=r[8],
                                error_detail=r[9],
                            )
                        )
                conn.commit()
            except psycopg.Error:
                conn.rollback()
                return StatusResponse(
                    profile=cfg.alkis_profile,
                    healthy=False,
                    database_connected=True,
                )

        return StatusResponse(
            profile=cfg.alkis_profile,
            healthy=True,
            database_connected=True,
            state_layer_counts=counts,
            recent_runs=runs,
        )

    @app.get("/v1/attributions", response_model=AttributionsResponse)
    def get_attributions(
        bbox: str | None = Query(None, description="minx,miny,maxx,maxy"),
        crs: str = Query("EPSG:25832", description="CRS of bbox parameter"),
    ) -> AttributionsResponse:
        bbox_25832 = _parse_bbox_25832(bbox, crs) if bbox else None
        matched_codes: list[str] = []

        if bbox_25832 is not None:
            with db_connection() as conn:
                if conn is not None:
                    try:
                        with conn.cursor() as cur:
                            cur.execute(
                                """
                                SELECT land_code
                                FROM meta.state_boundaries
                                WHERE geom && ST_MakeEnvelope(%s, %s, %s, %s, 25832)
                                  AND ST_Intersects(geom, ST_MakeEnvelope(%s, %s, %s, %s, 25832))
                                ORDER BY land_code
                                """,
                                (*bbox_25832, *bbox_25832),
                            )
                            matched_codes = [str(r[0]) for r in cur.fetchall()]
                        conn.commit()
                    except psycopg.Error:
                        conn.rollback()
                        matched_codes = []

        if not matched_codes:
            matched_codes = _intersecting_states_from_bboxes(reg, bbox_25832)

        items: list[AttributionItem] = []
        for code in matched_codes:
            st = reg.states[code]
            items.append(
                AttributionItem(
                    land_code=code,
                    land_name=st.name,
                    iso_code=st.iso_code,
                    layers=list(ALL_LAYERS),
                    license_id=st.license_id,
                    license_url=reg.license_url_for(st.license_id),
                    attribution_text=st.rendered_attribution(),
                )
            )
        combined = " | ".join(item.attribution_text for item in items)
        return AttributionsResponse(
            bbox_25832=list(bbox_25832) if bbox_25832 else None,
            attributions=items,
            combined_notice=combined,
        )

    @app.get("/v1/search/parcels", response_model=ParcelSearchResponse)
    def search_parcels(
        flstkennz: str | None = Query(None),
        gemarkung: str | None = Query(None),
        zaehler: str | None = Query(None),
        nenner: str | None = Query(None),
        land_code: str | None = Query(None),
        limit: int = Query(20, ge=1, le=200),
    ) -> ParcelSearchResponse:
        if not any((flstkennz, gemarkung, zaehler)):
            raise HTTPException(
                status_code=400,
                detail="Provide at least one search filter: flstkennz, gemarkung, or zaehler",
            )

        query_echo = {
            "flstkennz": flstkennz,
            "gemarkung": gemarkung,
            "zaehler": zaehler,
            "nenner": nenner,
            "land_code": land_code,
        }

        if cfg.alkis_profile == DeploymentProfile.LITE:
            return ParcelSearchResponse(
                query=query_echo,
                source_mode=SourceMode.LIVE_UPSTREAM,
                total=0,
                results=[],
            )

        clauses: list[sql.SQL] = []
        params: list[Any] = []
        effective_land_code = land_code.strip().zfill(2) if land_code else None
        if flstkennz:
            fk = flstkennz.strip()
            clauses.append(sql.SQL("flstkennz = %s"))
            params.append(fk)
            if effective_land_code is None and len(fk) >= 2 and fk[:2] in ALL_STATE_CODES:
                effective_land_code = fk[:2]
        if gemarkung:
            gmk = gemarkung.strip()
            if gmk.isdigit():
                # Numeric Gemarkung key uses the composite B-tree index directly (avoids Seq Scan).
                clauses.append(sql.SQL("gemarkung_code = %s"))
                params.append(gmk)
                if effective_land_code is None and len(gmk) == 6 and gmk[:2] in ALL_STATE_CODES:
                    effective_land_code = gmk[:2]
            else:
                clauses.append(sql.SQL("gemarkung_name ILIKE %s"))
                params.append(f"%{gmk}%")
        if effective_land_code:
            clauses.append(sql.SQL("land_code = %s"))
            params.append(effective_land_code)
        if zaehler:
            clauses.append(sql.SQL("zaehler = %s"))
            params.append(zaehler.strip())
        if nenner:
            clauses.append(sql.SQL("nenner = %s"))
            params.append(nenner.strip())

        where_sql = sql.SQL(" AND ").join(clauses)
        params.append(limit)

        # Use `ORDER BY flstkennz || ''` so PostgreSQL does not hijack the plan with a full
        # flstkennz index scan + filter when searching by gemarkung_code on 50M+ parcels.
        query = sql.SQL(
            """
            WITH matched AS (
                SELECT land_code, land_name, flstkennz, gemarkung_code, gemarkung_name,
                       flur_code, zaehler, nenner, flurstueck_label, amtliche_flaeche,
                       gemeinde_name, lagebezeichnung, label_pt, geom
                FROM public.flurstuecke
                WHERE {where}
                ORDER BY flstkennz || ''
                LIMIT %s
            )
            SELECT land_code, land_name, flstkennz, gemarkung_code, gemarkung_name,
                   flur_code, zaehler, nenner, flurstueck_label, amtliche_flaeche,
                   gemeinde_name, lagebezeichnung,
                   ST_X(label_pt), ST_Y(label_pt),
                   ST_XMin(geom), ST_YMin(geom), ST_XMax(geom), ST_YMax(geom)
            FROM matched
            """
        ).format(where=where_sql)

        hits: list[ParcelSearchHit] = []
        with db_connection() as conn:
            if conn is None:
                raise HTTPException(status_code=503, detail="PostGIS database is unavailable")
            with conn.cursor() as cur:
                cur.execute(query, params)
                for r in cur.fetchall():
                    hits.append(
                        ParcelSearchHit(
                            land_code=r[0],
                            land_name=r[1],
                            flstkennz=r[2],
                            gemarkung_code=r[3],
                            gemarkung_name=r[4],
                            flur_code=r[5],
                            zaehler=r[6],
                            nenner=r[7],
                            flurstueck_label=r[8],
                            amtliche_flaeche=r[9],
                            gemeinde_name=r[10],
                            lagebezeichnung=r[11],
                            source_mode=SourceMode.CENTRAL_POSTGIS,
                            centroid_25832=[float(r[12]), float(r[13])],
                            bbox_25832=[float(r[14]), float(r[15]), float(r[16]), float(r[17])],
                        )
                    )
            conn.commit()

        return ParcelSearchResponse(
            query=query_echo,
            source_mode=SourceMode.CENTRAL_POSTGIS,
            total=len(hits),
            results=hits,
        )

    @app.get("/v1/live/features/{layer}")
    def live_features(
        layer: LayerName,
        bbox: str = Query(..., description="minx,miny,maxx,maxy"),
        crs: str = Query("EPSG:25832"),
        land_code: str | None = Query(None, description="Optional 2-digit Bundesland code"),
        limit: int = Query(200, ge=1, le=1000),
    ) -> JSONResponse:
        bbox_25832 = _parse_bbox_25832(bbox, crs)
        area_km2 = ((bbox_25832[2] - bbox_25832[0]) * (bbox_25832[3] - bbox_25832[1])) / 1_000_000.0
        if area_km2 > cfg.live_proxy_max_bbox_km2:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Requested bbox area {area_km2:.2f} km² exceeds live proxy cap "
                    f"of {cfg.live_proxy_max_bbox_km2:.2f} km² "
                    "(zoom in to avoid upstream WFS truncation)."
                ),
            )
        codes = (
            [land_code.zfill(2)] if land_code else _intersecting_states_from_bboxes(reg, bbox_25832)
        )
        if not codes:
            raise HTTPException(status_code=404, detail="No German federal state matches bbox")
        for code in codes:
            if code not in reg.states:
                raise HTTPException(status_code=400, detail=f"Unknown land_code: {code}")

        proxy = LiveWfsProxyAdapter(
            max_bbox_km2=cfg.live_proxy_max_bbox_km2,
            timeout_s=cfg.http_timeout_s,
            user_agent=cfg.user_agent,
            transport=live_transport,
        )
        skipped_raster_states: list[str] = []
        skipped_derived_states: list[str] = []
        vector_codes: list[str] = []
        for code in codes:
            lcfg = reg.states[code].layers[layer]
            if lcfg.capability == CapabilityClass.OPEN_RASTER_NO_NUMBERS:
                skipped_raster_states.append(code)
            elif lcfg.capability == CapabilityClass.OPEN_VECTOR_DERIVED:
                skipped_derived_states.append(code)
            else:
                vector_codes.append(code)

        def _fetch_and_normalize(code: str) -> list[dict[str, Any]]:
            st_cfg = reg.states[code]
            lcfg = st_cfg.layers[layer]
            try:
                raw_feats = proxy.fetch_bbox(
                    bbox_25832=bbox_25832,
                    land_code=code,
                    layer=layer,
                    state_cfg=st_cfg,
                    layer_cfg=lcfg,
                    limit=limit,
                )
            except BBoxTooLargeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except PIIViolationError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Zero-PII gate blocked upstream payload ({code})",
                ) from exc
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"Upstream WFS error ({code}): {exc}"
                ) from exc

            try:
                norm = normalize_batch(
                    raw_feats,
                    layer=layer,
                    land_code=code,
                    state_cfg=st_cfg,
                    enforce_state_bounds=False,
                )
            except PIIViolationError as exc:
                raise HTTPException(
                    status_code=502,
                    detail=f"Zero-PII gate blocked upstream payload ({code})",
                ) from exc

            out: list[dict[str, Any]] = []
            for row in norm.rows:
                geom = row.pop("geom")
                row.pop("label_pt", None)
                clean_props = {
                    k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()
                }
                clean_props["source_mode"] = SourceMode.LIVE_UPSTREAM.value
                out.append(
                    {
                        "type": "Feature",
                        "geometry": mapping(geom),
                        "properties": clean_props,
                    }
                )
            return out

        geojson_features: list[dict[str, Any]] = []
        if len(vector_codes) > 1 and live_transport is None:
            with ThreadPoolExecutor(max_workers=min(4, len(vector_codes))) as exec_pool:
                for state_feats in exec_pool.map(_fetch_and_normalize, vector_codes):
                    geojson_features.extend(state_feats)
        else:
            for code in vector_codes:
                geojson_features.extend(_fetch_and_normalize(code))

        return JSONResponse(
            content={
                "type": "FeatureCollection",
                "source_mode": SourceMode.LIVE_UPSTREAM.value,
                "crs": "EPSG:25832",
                "skipped_raster_only_states": skipped_raster_states,
                "skipped_derived_only_states": skipped_derived_states,
                "numberReturned": len(geojson_features),
                "features": geojson_features,
            },
            headers={"X-ALKIS-Source-Mode": SourceMode.LIVE_UPSTREAM.value},
        )

    @app.get("/v1/qgis/alkis-de.qlr")
    def get_qgis_qlr(
        crs: str = Query(
            "EPSG:25832",
            description="Geodetic ETRS89 UTM CRS for exact OAPIF layers: EPSG:25832 or EPSG:25833",
        ),
    ) -> Response:
        normalized_crs = crs.strip().upper()
        if normalized_crs not in ("EPSG:25832", "EPSG:25833"):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported geodetic CRS {crs!r}. Use EPSG:25832 (west/center/south) "
                    "or EPSG:25833 (BE, BB, MV, SN) to avoid ETRS89/WGS84 datum drift and "
                    "Web Mercator distortion."
                ),
            )
        template = jinja_env.get_template("alkis-de.qlr.j2")
        rendered = template.render(
            base_url=cfg.normalized_base_url,
            profile=cfg.alkis_profile.value,
            vector_crs=normalized_crs,
            generated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        return Response(
            content=rendered,
            media_type="application/xml; charset=utf-8",
            headers={
                "Content-Disposition": 'inline; filename="alkis-de.qlr"',
                "X-ALKIS-Geodetic-Datum": "ETRS89",
            },
        )

    @app.get("/v1/styles/alkis-cadastre.style.json")
    def get_maplibre_style() -> JSONResponse:
        style_path = cfg.styles_dir / "alkis-cadastre.style.json"
        if not style_path.exists():
            raise HTTPException(status_code=404, detail="MapLibre style not found")
        return JSONResponse(
            content=_load_maplibre_style_cached(str(style_path), cfg.normalized_base_url)
        )

    @app.get("/v1/styles/{style_name}.qml")
    def get_qml_style(style_name: str) -> PlainTextResponse:
        safe_name = Path(style_name).name
        qml_path = cfg.styles_dir / f"{safe_name}.qml"
        if not qml_path.exists():
            raise HTTPException(status_code=404, detail=f"QML style '{safe_name}.qml' not found")
        return PlainTextResponse(
            content=_load_qml_cached(str(qml_path)),
            media_type="application/xml; charset=utf-8",
        )

    return app


def main() -> None:
    uvicorn.run(
        "alkis_de_srv.api.app:create_app",
        factory=True,
        host="0.0.0.0",
        port=8000,
    )


if __name__ == "__main__":
    main()
