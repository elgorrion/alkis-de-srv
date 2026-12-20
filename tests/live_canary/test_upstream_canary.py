"""Opt-in read-only upstream health canary (`uv run pytest -m live`)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from alkis_de_srv.config import load_sources_registry
from alkis_de_srv.models import AdapterKind, LayerName

pytestmark = pytest.mark.live


def test_all_15_open_states_plus_bavaria_wms_and_vg250_are_reachable() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    checked_urls: set[str] = set()
    failures: list[str] = []

    with httpx.Client(
        timeout=25.0,
        follow_redirects=True,
        headers={"User-Agent": "alkis-de-srv/0.1.0 (+https://github.com/ElGorrion/alkis-de-srv)"},
    ) as client:
        # 1. BKG VG250
        vg_url = registry.base_boundaries["bkg_vg250"].url
        resp = client.head(vg_url)
        if resp.status_code >= 400:
            failures.append(f"BKG VG250 HEAD {resp.status_code}: {vg_url}")

        # 2. All 16 states primary flurstuecke endpoints (15 open WFS/bulk + BY open WMS)
        for code, st in registry.states.items():
            lcfg = st.layers[LayerName.FLURSTUECKE]
            url = lcfg.url
            if not url or url in checked_urls:
                continue
            checked_urls.add(url)
            try:
                if lcfg.adapter in (
                    AdapterKind.PAGED_WFS,
                    AdapterKind.QUADTREE_WFS,
                    AdapterKind.ATOM_STORED_QUERY,
                ):
                    r = client.get(
                        url,
                        params={"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetCapabilities"},
                    )
                elif lcfg.adapter == AdapterKind.RASTER_PROXY:
                    r = client.get(
                        url,
                        params={"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetCapabilities"},
                    )
                else:
                    r = client.head(url)
                    if r.status_code >= 400:
                        r = client.get(url)
                if r.status_code >= 400:
                    failures.append(f"{code} ({st.iso_code}) HTTP {r.status_code}: {url}")
            except Exception as exc:
                failures.append(f"{code} ({st.iso_code}) ERROR {exc}: {url}")

    assert not failures, "Upstream canary failures:\n" + "\n".join(failures)
