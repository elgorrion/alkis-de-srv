"""Bootstrap Bavaria clipping GeoPackage if official VG250 extract is not yet mounted."""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pyogrio
from shapely import to_wkb
from shapely.geometry import Polygon

TARGET_GPKG = Path(os.environ.get("BAVARIA_CLIP_GPKG", "/data/vg250/vg250_by.gpkg"))

# Approximate simplified Bavaria boundary in EPSG:25832 (used only until official
# BKG VG250 vg250_lan land_code='09' extract is mounted/generated into /data/vg250/).
_FALLBACK_BAVARIA_RING_25832 = [
    (500000.0, 5545000.0),
    (575000.0, 5585000.0),
    (685000.0, 5590000.0),
    (745000.0, 5560000.0),
    (835000.0, 5430000.0),
    (855000.0, 5385000.0),
    (800000.0, 5280000.0),
    (730000.0, 5260000.0),
    (590000.0, 5240000.0),
    (545000.0, 5265000.0),
    (570000.0, 5365000.0),
    (580000.0, 5440000.0),
    (500000.0, 5500000.0),
    (500000.0, 5545000.0),
]


def ensure_bavaria_gpkg() -> None:
    if TARGET_GPKG.exists() and TARGET_GPKG.stat().st_size > 0:
        return
    TARGET_GPKG.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = TARGET_GPKG.with_suffix(f".{os.getpid()}.tmp.gpkg")
    poly = Polygon(_FALLBACK_BAVARIA_RING_25832)
    try:
        pyogrio.raw.write(
            str(tmp_path),
            layer="vg250_by",
            driver="GPKG",
            geometry=np.array([to_wkb(poly)], dtype=object),
            field_data=[np.array(["09"], dtype=object), np.array(["Bayern"], dtype=object)],
            fields=["land_code", "land_name"],
            geometry_type="Polygon",
            crs="EPSG:25832",
        )
        os.replace(tmp_path, TARGET_GPKG)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


if __name__ == "__main__":
    ensure_bavaria_gpkg()
