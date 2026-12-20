"""CRS reprojection to canonical EPSG:25832, axis-order guard, and geometry repair."""

from __future__ import annotations

from functools import lru_cache
from typing import Any

import numpy as np
from pyproj import CRS, Transformer
from shapely import make_valid, prepare
from shapely import transform as shapely_transform
from shapely.geometry import (
    GeometryCollection,
    MultiPolygon,
    Point,
    Polygon,
    shape,
)
from shapely.geometry.base import BaseGeometry

CANONICAL_CRS = "EPSG:25832"
GERMANY_BBOX_25832 = (250_000.0, 5_200_000.0, 980_000.0, 6_150_000.0)


class AxisOrderError(ValueError):
    """Raised when geometry coordinates fall outside Germany / state bounds due to axis swap."""


_CANONICAL_CRS_OBJ = CRS.from_user_input(CANONICAL_CRS)


@lru_cache(maxsize=64)
def _crs_flags(source_crs: str) -> tuple[bool, bool]:
    """Return (is_geographic, is_canonical_25832) cached per CRS string/WKT."""
    src = CRS.from_user_input(source_crs)
    return (bool(src.is_geographic), bool(src == _CANONICAL_CRS_OBJ))


@lru_cache(maxsize=32)
def _get_transformer(source_crs: str, target_crs: str = CANONICAL_CRS) -> Transformer:
    src = CRS.from_user_input(source_crs)
    dst = _CANONICAL_CRS_OBJ if target_crs == CANONICAL_CRS else CRS.from_user_input(target_crs)
    return Transformer.from_crs(src, dst, always_xy=True)


def _swap_xy(geom: BaseGeometry) -> BaseGeometry:
    return shapely_transform(geom, lambda coords: coords[:, [1, 0]])


def _coerce_shapely(geometry: Any) -> BaseGeometry:
    if isinstance(geometry, BaseGeometry):
        return geometry
    if isinstance(geometry, dict):
        return shape(geometry)
    raise TypeError(f"Unsupported geometry type: {type(geometry)!r}")


def _is_swapped_projected(geom: BaseGeometry) -> bool:
    minx, _miny, _maxx, maxy = geom.bounds
    # German UTM Easting is ~250k..980k; Northing is ~5.2M..6.15M
    return bool(minx > 4_500_000.0 and maxy < 1_500_000.0)


def _is_swapped_geographic(geom: BaseGeometry) -> bool:
    minx, _miny, _maxx, maxy = geom.bounds
    # Germany: lon ~5..16, lat ~47..56 -> swapped has x in 46..56 and y in 5..16
    return bool(45.0 <= minx <= 57.0 and 4.0 <= maxy <= 17.0)


def reproject_geometry(
    geometry: Any,
    source_crs: str = CANONICAL_CRS,
    *,
    auto_fix_axis: bool = False,
) -> BaseGeometry:
    """Reproject a geometry from source_crs to EPSG:25832 with axis-order detection."""
    geom = _coerce_shapely(geometry)
    if geom.is_empty:
        return geom

    is_geographic, is_canonical = _crs_flags(source_crs)
    if is_geographic:
        if _is_swapped_geographic(geom):
            if auto_fix_axis:
                geom = _swap_xy(geom)
            else:
                raise AxisOrderError(
                    f"Detected swapped geographic (lat/lon) axis order for {source_crs}: "
                    f"bounds={geom.bounds}"
                )
    elif _is_swapped_projected(geom):
        if auto_fix_axis:
            geom = _swap_xy(geom)
        else:
            raise AxisOrderError(
                f"Detected swapped projected (N/E) axis order for {source_crs}: "
                f"bounds={geom.bounds}"
            )

    if is_canonical:
        return geom

    transformer = _get_transformer(source_crs, CANONICAL_CRS)

    def _apply(coords: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
        xs, ys = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack((xs, ys))

    return shapely_transform(geom, _apply)


def _extract_polygons(geom: BaseGeometry) -> list[Polygon]:
    if geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom] if not geom.is_empty and geom.area > 0 else []
    if isinstance(geom, MultiPolygon):
        return [p for p in geom.geoms if not p.is_empty and p.area > 0]
    if isinstance(geom, GeometryCollection):
        polys: list[Polygon] = []
        for sub in geom.geoms:
            polys.extend(_extract_polygons(sub))
        return polys
    return []


def normalize_geometry(
    geometry: Any,
    source_crs: str = CANONICAL_CRS,
    *,
    auto_fix_axis: bool = False,
) -> tuple[MultiPolygon | None, bool]:
    """Reproject to EPSG:25832, repair invalid rings, and force MultiPolygon.

    Returns (multipolygon_or_none, was_repaired).
    """
    reprojected = reproject_geometry(geometry, source_crs, auto_fix_axis=auto_fix_axis)
    if reprojected.is_empty:
        return None, False

    was_repaired = False
    if not reprojected.is_valid:
        reprojected = make_valid(reprojected)
        was_repaired = True

    polys = _extract_polygons(reprojected)
    if not polys:
        return None, was_repaired

    return MultiPolygon(polys), was_repaired


def compute_label_point(geom: MultiPolygon) -> Point:
    """Return an interior point guaranteed inside the polygon (ST_PointOnSurface equivalent)."""
    return geom.representative_point()


def prepare_buffered_boundary(
    reference_boundary: BaseGeometry | None, tolerance_m: float = 2000.0
) -> BaseGeometry | None:
    """Buffer and spatially index a reference state polygon once for fast per-feature checks."""
    if reference_boundary is None or reference_boundary.is_empty:
        return None
    buffered = reference_boundary.buffer(tolerance_m)
    prepare(buffered)
    return buffered


def check_within_state_bounds(
    geom: BaseGeometry,
    bbox_25832: tuple[float, float, float, float],
    *,
    tolerance_m: float = 2000.0,
    reference_boundary: BaseGeometry | None = None,
    prepared_boundary: BaseGeometry | None = None,
) -> bool:
    """Assert that a canonical EPSG:25832 geometry stays inside the state's bounds.

    Every geometry must fit within ``bbox_25832`` (± ``tolerance_m``). When an official
    BKG VG250 ``reference_boundary`` (or pre-buffered ``prepared_boundary``) is provided,
    the geometry must also intersect the buffered state polygon — rejecting detached
    misplaced features in bbox corners while allowing legitimate coastal/estuary polygons
    (such as ALKIS tidal flats / ``AX_Meer``) anchored on the coastline.
    """
    if geom.is_empty:
        return False
    minx, miny, maxx, maxy = bbox_25832
    g_minx, g_miny, g_maxx, g_maxy = geom.bounds
    if (
        g_minx < minx - tolerance_m
        or g_miny < miny - tolerance_m
        or g_maxx > maxx + tolerance_m
        or g_maxy > maxy + tolerance_m
    ):
        return False
    if prepared_boundary is not None:
        return bool(prepared_boundary.intersects(geom))
    if reference_boundary is not None and not reference_boundary.is_empty:
        return bool(reference_boundary.buffer(tolerance_m).intersects(geom))
    return True
