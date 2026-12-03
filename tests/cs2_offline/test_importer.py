"""Application-boundary bridge: open a .cok save as if it were a map file."""
from __future__ import annotations

import numpy as np
import pytest

import csmodernmap.cs2_offline.document as document_module
from csmodernmap._paths import MAP_FILE_PATTERNS
from csmodernmap.cmm.model import Grid, Vec2
from csmodernmap.cs2_offline.issues import DomainResult
from csmodernmap.parser import parse_document


def _stub_terrain(save, catalog, names, options):
    grid = Grid(rows=2, cols=2, origin=Vec2(-7, -7), cell=3.5,
                _values=np.zeros((2, 2), dtype=np.float32)).to_dict()
    return DomainResult("terrain", {"sea_level": 40.0, "terrain": {
        "height": grid, "water_depth": grid, "origin": {"x": -7, "z": -7},
        "cell": 3.5, "rows": 2, "cols": 2, "source_subsampled": 1}})


@pytest.fixture
def stub_domains(monkeypatch):
    builders = {"terrain": _stub_terrain}
    monkeypatch.setattr(document_module, "_load_builder",
                        lambda name: builders.get(name))
    return builders


def test_cok_is_a_map_file_pattern():
    assert "*.cok" in MAP_FILE_PATTERNS


def test_parse_document_converts_cok_and_caches(save_path, tmp_path, monkeypatch, stub_domains):
    monkeypatch.setenv("CSLMM_USER_DATA_DIR", str(tmp_path / "UserData"))
    progress = []
    document = parse_document(save_path, progress=lambda f, m: progress.append((f, m)))
    assert document.schema_version == "cmm1.1"
    assert document.city_name == "昭平"
    assert document.terrain.rows == 2 and document.sea_level == 40.0
    assert any("缓存" not in message for _, message in progress)
    cache_files = list((tmp_path / "UserData" / "cache" / "cs2-imports").glob("*.cmm.gz"))
    assert len(cache_files) == 1
    first_mtime = cache_files[0].stat().st_mtime_ns

    def no_rebuild(*args, **kwargs):
        raise AssertionError("cached import must not rebuild the document")

    monkeypatch.setattr(document_module, "build_document", no_rebuild)
    again = parse_document(save_path, progress=lambda f, m: progress.append((f, m)))
    assert again.city_name == document.city_name
    assert cache_files[0].stat().st_mtime_ns == first_mtime
    assert any("缓存" in message for _, message in progress)


def test_import_cok_rejects_missing_file(tmp_path):
    from csmodernmap.cs2_offline import CS2OfflineError
    from csmodernmap.cs2_offline.importer import import_cok

    with pytest.raises(CS2OfflineError):
        import_cok(tmp_path / "missing.cok", cache_dir=tmp_path / "cache")
