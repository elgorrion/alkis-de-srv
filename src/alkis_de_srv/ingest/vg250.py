"""BKG VG250 base boundary ingestion (meta.state_boundaries + official Bavaria MapProxy clip)."""

from __future__ import annotations

import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import psycopg
import pyogrio
from shapely import from_wkb, to_wkb
from shapely.geometry import MultiPolygon
from shapely.ops import unary_union

from alkis_de_srv.adapters.base import build_http_client
from alkis_de_srv.config import SourcesRegistry
from alkis_de_srv.models import ALL_STATE_CODES
from alkis_de_srv.normalize.crs import normalize_geometry


@dataclass(slots=True)
class Vg250IngestReport:
    states_loaded: int
    bavaria_clip_path: Path
    archive_size_mb: float
    duration_s: float


def _find_lan_layer(gpkg_path: Path) -> str:
    layers = [str(row[0]) for row in pyogrio.list_layers(gpkg_path)]
    for name in layers:
        if "vg250_lan" in name.lower():
            return name
    raise RuntimeError(f"Could not find vg250_lan layer in {gpkg_path}: available={layers}")


def download_vg250_zip(
    *,
    url: str,
    cache_dir: Path,
    timeout_s: float = 120.0,
    user_agent: str = "alkis-de-srv/0.1.0",
    transport: httpx.BaseTransport | None = None,
) -> Path:
    """Download BKG VG250 ZIP into cache_dir using ETag/Last-Modified conditional revalidation."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / "vg250_01-01.utm32s.gpkg.ebenen.zip"
    meta_path = target.with_suffix(".meta.json")
    req_headers: dict[str, str] = {}
    if target.exists() and meta_path.exists():
        import json

        try:
            cached = json.loads(meta_path.read_text(encoding="utf-8"))
        except OSError, ValueError:
            cached = {}
        if cached.get("etag"):
            req_headers["If-None-Match"] = cached["etag"]
        if cached.get("last_modified"):
            req_headers["If-Modified-Since"] = cached["last_modified"]

    with (
        build_http_client(
            timeout_s=timeout_s, user_agent=user_agent, transport=transport
        ) as client,
        client.stream("GET", url, headers=req_headers) as resp,
    ):
        if resp.status_code == 304 and target.exists():
            return target
        resp.raise_for_status()
        tmp = target.with_suffix(".tmp")
        with tmp.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                fh.write(chunk)
        tmp.replace(target)
        import json

        meta_path.write_text(
            json.dumps(
                {
                    "url": url,
                    "etag": resp.headers.get("etag", ""),
                    "last_modified": resp.headers.get("last-modified", ""),
                }
            ),
            encoding="utf-8",
        )
    return target


def extract_state_polygons_from_vg250(
    zip_path: Path,
) -> dict[str, MultiPolygon]:
    """Extract all 16 federal state MultiPolygons (EPSG:25832) from BKG VG250 vg250_lan."""
    with tempfile.TemporaryDirectory(prefix="alkis_vg250_") as tmpdir:
        tmp = Path(tmpdir)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp)
        gpkg_files = sorted(tmp.rglob("*.gpkg"))
        if not gpkg_files:
            raise RuntimeError(f"No .gpkg found inside {zip_path}")
        gpkg_path = gpkg_files[0]
        lan_layer = _find_lan_layer(gpkg_path)

        meta, _fids, geoms_wkb, field_data = pyogrio.raw.read(str(gpkg_path), layer=lan_layer)
        fields_lower = [str(f).lower() for f in meta.get("fields", [])]
        crs_str = str(meta.get("crs") or "EPSG:25832")

        sn_l_idx = (
            fields_lower.index("sn_l") if "sn_l" in fields_lower else fields_lower.index("ags")
        )
        gf_idx = fields_lower.index("gf") if "gf" in fields_lower else None

        grouped: dict[str, list[Any]] = {code: [] for code in ALL_STATE_CODES}
        fallback_all: dict[str, list[Any]] = {code: [] for code in ALL_STATE_CODES}

        for i in range(len(geoms_wkb)):
            raw_code = str(field_data[sn_l_idx][i]).strip()
            code = raw_code[:2].zfill(2)
            if code not in grouped:
                continue
            wkb = geoms_wkb[i]
            if wkb is None:
                continue
            geom = from_wkb(wkb)
            fallback_all[code].append(geom)
            # GF == 4 in BKG VG250 represents land + inland waters (excludes North/Baltic Sea)
            if gf_idx is not None:
                gf_val = field_data[gf_idx][i]
                if hasattr(gf_val, "item"):
                    gf_val = gf_val.item()
                if int(gf_val) != 4:
                    continue
            grouped[code].append(geom)

        result: dict[str, MultiPolygon] = {}
        for code in ALL_STATE_CODES:
            parts = grouped[code] or fallback_all[code]
            if not parts:
                raise RuntimeError(f"BKG VG250 missing state boundary for land_code={code}")
            merged = unary_union(parts)
            mp, _ = normalize_geometry(merged, source_crs=crs_str)
            if mp is None:
                raise RuntimeError(f"Failed to normalize VG250 MultiPolygon for land_code={code}")
            result[code] = mp
        return result


def write_bavaria_clip_gpkg(bavaria_geom: MultiPolygon, target_path: Path) -> Path:
    """Write official Bavaria EPSG:25832 MultiPolygon to target_path for MapProxy clip: true."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".tmp.gpkg")
    if tmp_path.exists():
        tmp_path.unlink()
    pyogrio.raw.write(
        str(tmp_path),
        layer="vg250_by",
        driver="GPKG",
        geometry=np.array([to_wkb(bavaria_geom)], dtype=object),
        field_data=[np.array(["09"], dtype=object), np.array(["Bayern"], dtype=object)],
        fields=["land_code", "land_name"],
        geometry_type="MultiPolygon",
        crs="EPSG:25832",
    )
    tmp_path.replace(target_path)
    return target_path


def ingest_vg250(
    conn: psycopg.Connection[Any],
    *,
    registry: SourcesRegistry,
    cache_dir: Path = Path("data/vg250"),
    bavaria_clip_path: Path = Path("data/vg250/vg250_by.gpkg"),
    timeout_s: float = 120.0,
    user_agent: str = "alkis-de-srv/0.1.0",
    transport: httpx.BaseTransport | None = None,
) -> Vg250IngestReport:
    """Download BKG VG250, populate meta.state_boundaries (16 states), and export Bavaria clip."""
    started = time.monotonic()
    vg_cfg = registry.base_boundaries["bkg_vg250"]
    zip_path = download_vg250_zip(
        url=vg_cfg.url,
        cache_dir=cache_dir,
        timeout_s=timeout_s,
        user_agent=user_agent,
        transport=transport,
    )
    polygons = extract_state_polygons_from_vg250(zip_path)
    stand_date = date.fromisoformat(vg_cfg.updated) if vg_cfg.updated else None
    now = datetime.now(UTC)

    with conn.cursor() as cur:
        for code, mp in polygons.items():
            st = registry.states[code]
            cur.execute(
                """
                INSERT INTO meta.state_boundaries (
                    land_code, land_name, iso_code, source_stand_date, ingested_at, geom
                ) VALUES (%s, %s, %s, %s, %s, ST_GeomFromText(%s, 25832))
                ON CONFLICT (land_code) DO UPDATE SET
                    land_name = EXCLUDED.land_name,
                    iso_code = EXCLUDED.iso_code,
                    source_stand_date = EXCLUDED.source_stand_date,
                    ingested_at = EXCLUDED.ingested_at,
                    geom = EXCLUDED.geom
                """,
                (code, st.name, st.iso_code, stand_date, now, mp.wkt),
            )
    conn.commit()

    write_bavaria_clip_gpkg(polygons["09"], bavaria_clip_path)
    return Vg250IngestReport(
        states_loaded=len(polygons),
        bavaria_clip_path=bavaria_clip_path,
        archive_size_mb=round(zip_path.stat().st_size / 1_000_000.0, 2),
        duration_s=round(time.monotonic() - started, 2),
    )
