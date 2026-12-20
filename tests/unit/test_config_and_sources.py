"""Offline unit tests for config/sources.yaml and local BYO override deep-merge."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from alkis_de_srv.config import load_sources_registry
from alkis_de_srv.models import (
    ALL_LAYERS,
    ALL_STATE_CODES,
    AdapterKind,
    CapabilityClass,
    LayerName,
    SchemaMapperKind,
)

pytestmark = pytest.mark.unit


def test_sources_yaml_covers_all_16_states_and_5_layers() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    assert set(registry.states.keys()) == set(ALL_STATE_CODES)
    for code in ALL_STATE_CODES:
        st = registry.states[code]
        assert set(st.layers.keys()) == set(ALL_LAYERS)
        assert st.rendered_attribution(year=2026)
        assert "<YYYY>" not in st.rendered_attribution(year=2026)


def test_sachsen_anhalt_katasterbezirke_uses_sql_derived() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    st_kat = registry.states["15"].layers[LayerName.KATASTERBEZIRKE]
    assert st_kat.adapter == AdapterKind.SQL_DERIVED
    assert st_kat.capability == CapabilityClass.OPEN_VECTOR_DERIVED
    assert st_kat.derived_from == "flurstuecke"


def test_bavaria_default_honesty_and_byo_local_override(tmp_path: Path) -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    by = registry.states["09"]
    assert by.layers[LayerName.FLURSTUECKE].capability == CapabilityClass.OPEN_RASTER_NO_NUMBERS
    assert by.layers[LayerName.FLURSTUECKE].adapter == AdapterKind.RASTER_PROXY
    assert registry.default_schedule == "quarterly"
    assert all(registry.states[c].schedule == "quarterly" for c in ALL_STATE_CODES)
    for vec_layer in (
        LayerName.GEBAEUDE,
        LayerName.NUTZUNG,
        LayerName.KATASTERBEZIRKE,
        LayerName.VERWALTUNGSEINHEITEN,
    ):
        assert by.layers[vec_layer].capability == CapabilityClass.OPEN_VECTOR_FULL
        url = by.layers[vec_layer].url
        assert url is not None and url.startswith("https://")

    override_file = tmp_path / "sources.local.yaml"
    override_file.write_text(
        yaml.safe_dump(
            {
                "states": {
                    "09": {
                        "layers": {
                            "flurstuecke": {
                                "capability": "licensed_vector_configured",
                                "adapter": "quadtree_wfs",
                                "schema_mapper": "ave",
                                "url": "https://geoservices.bayern.de/wfs/v1/ogc_alkis_ave.cgi",
                                "feature_type": "ave:Flurstueck",
                                "env_basic_auth": ["ALKIS_BY_WFS_USER", "ALKIS_BY_WFS_PASS"],
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    merged = load_sources_registry(Path("config/sources.yaml"), local_override_path=override_file)
    by_flst = merged.states["09"].layers[LayerName.FLURSTUECKE]
    assert by_flst.capability == CapabilityClass.LICENSED_VECTOR_CONFIGURED
    assert by_flst.adapter == AdapterKind.QUADTREE_WFS
    assert merged.states["09"].effective_mapper(LayerName.FLURSTUECKE) == SchemaMapperKind.AVE
    # Untouched Bavaria layers remain intact
    assert (
        merged.states["09"].layers[LayerName.GEBAEUDE].capability
        == CapabilityClass.OPEN_VECTOR_FULL
    )


def test_enabled_states_filtering() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    assert len(registry.enabled_state_codes("all")) == 16
    assert registry.enabled_state_codes("5, 09, 11") == ["05", "09", "11"]
    with pytest.raises(ValueError, match="Unknown ENABLED_STATES"):
        registry.enabled_state_codes("99")


def test_sources_and_licenses_doc_table_matches_sources_yaml() -> None:
    registry = load_sources_registry(Path("config/sources.yaml"), local_override_path=None)
    doc_text = Path("docs/sources-and-licenses.md").read_text(encoding="utf-8")
    seen_codes: set[str] = set()
    for line in doc_text.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip().strip("`") for c in line.strip("|").split("|")]
        code = cells[0]
        if code not in registry.states:
            continue
        seen_codes.add(code)
        st = registry.states[code]
        assert cells[2] == st.native_crs
        assert cells[3].split(" ", 1)[0].strip("`") == str(st.layers[LayerName.FLURSTUECKE].adapter)
        assert cells[4] == str(st.schema_mapper)
        assert cells[5] == st.license_id
    assert seen_codes == set(ALL_STATE_CODES)
