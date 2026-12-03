"""Document assembly, validation and writing tests (with stub domain builders)."""
from __future__ import annotations

import gzip
import json

import numpy as np
import pytest

from csmodernmap.cmm.model import Grid, MapDocument
from csmodernmap.cs2_offline import CS2OfflineError
from csmodernmap.cs2_offline import document as document_module
from csmodernmap.cs2_offline.document import ImportOptions, build_document, write_document
from csmodernmap.cs2_offline.issues import DomainResult, IssueCollector


def _grid(rows: int, cols: int) -> dict:
    return Grid(rows=rows, cols=cols, origin=__import__("csmodernmap.cmm.model", fromlist=["Vec2"]).Vec2(-7, -7),
                cell=3.5, _values=np.zeros((rows, cols), dtype=np.float32)).to_dict()


def _stub_terrain(save, catalog, names, options):
    return DomainResult("terrain", {"sea_level": 40.0, "terrain": {
        "height": _grid(4, 4), "water_depth": _grid(4, 4), "origin": {"x": -7, "z": -7},
        "cell": 3.5, "rows": 4, "cols": 4, "source_subsampled": 1}}, {"terrain_cells": 16})


def _stub_network(save, catalog, names, options):
    node = {"id": 10, "pos": {"x": 0, "y": 40, "z": 0}, "mode_hint": "GROUND",
            "station_service": None, "source_raw": ""}
    segment = {"id": 11, "kind": "ROAD", "start_id": 10, "end_id": 10,
               "geometry": {"points": [{"x": 0, "y": 40, "z": 0}, {"x": 10, "y": 40, "z": 0}]},
               "mode": "GROUND", "width": 8, "level": "BRANCH", "lane_summary": None,
               "transit_for": None, "path_segment_ids": [], "platform": False,
               "name": "Small Road", "display_name": "", "game_name": "", "source_raw": "Small Road"}
    return DomainResult("network", {"nodes": [node], "networks": [segment]}, {"nodes": 1, "networks": 1})


def _stub_transit(save, catalog, names, options):
    node = {"id": 500, "pos": {"x": 20, "y": 40, "z": 20}, "mode_hint": "GROUND",
            "station_service": "METRO", "source_raw": ""}
    return DomainResult("transit", {"nodes": [node]}, {"stops": 0},
                        extensions={"transit_line_prefabs": {}})


def _metadata() -> dict:
    return {"cityName": "测试城市", "mapName": "Luzern"}


@pytest.fixture
def save_game_stub():
    class _Stub:
        version_version = 1
        version = 0
        version_extra = 0
    return _Stub()


def test_build_document_merges_domains_and_validates(monkeypatch, save_game_stub):
    builders = {"terrain": _stub_terrain, "network": _stub_network, "transit": _stub_transit,
                "buildings": None, "areas": None, "structures": None, "traffic": None}
    monkeypatch.setattr(document_module, "_load_builder", lambda name: builders[name])
    report = build_document(save_game_stub, _metadata(), catalog=object(), names=object())
    city = report.city_json
    assert city["schema_version"] == "cmm1.1"
    assert city["metadata"]["origin"] == {"game": "cs2", "exporter": "cs2-offline-import",
                                          "source_name": "测试城市"}
    assert [node["id"] for node in city["nodes"]] == [10, 500]
    assert len(city["networks"]) == 1 and city["sea_level"] == 40.0
    # nodes/networks 计数是合并后的最终总数（网络域 1 + 交通域追加 1）。
    assert city["metadata"]["counters"] == {"terrain_cells": 16, "nodes": 2, "networks": 1, "stops": 0}
    assert city["traffic"]["stats"]["source"] == "cs2-offline-unavailable"
    assert city["extensions"]["cs2"]["world"] == "Luzern"
    assert city["extensions"]["cs2"]["transit_line_prefabs"] == {}
    codes = {issue["code"] for issue in city["issues"]}
    assert {"DOMAIN_UNAVAILABLE", "TRAFFIC_SNAPSHOT_UNAVAILABLE", "SATELLITE_UNAVAILABLE"} <= codes
    document, errors = document_module.validate_document(city)
    assert errors == [] and document.node(10) is not None and document.node(500) is not None


def test_write_document_round_trips_cmm_gz_and_cmm(monkeypatch, save_game_stub, tmp_path):
    builders = {"terrain": _stub_terrain, "network": _stub_network, "transit": _stub_transit,
                "buildings": None, "areas": None, "structures": None, "traffic": None}
    monkeypatch.setattr(document_module, "_load_builder", lambda name: builders[name])
    city = build_document(save_game_stub, _metadata(), catalog=object(), names=object()).city_json
    gz_path = tmp_path / "city.cmm.gz"
    write_document(city, gz_path)
    with gzip.open(gz_path, "rt", encoding="utf-8") as stream:
        assert json.load(stream)["schema_version"] == "cmm1.1"
    reloaded = MapDocument.from_json(gz_path)
    assert len(reloaded.networks) == 1 and reloaded.sea_level == 40.0
    cmm_path = tmp_path / "city.cmm"
    write_document(city, cmm_path)
    assert cmm_path.read_bytes()[:2] == b"PK"
    assert len(MapDocument.from_json(cmm_path).nodes) == 2


def test_write_document_refuses_invalid_output_suffix(monkeypatch, save_game_stub, tmp_path):
    monkeypatch.setattr(document_module, "_load_builder", lambda name: _stub_terrain if name == "terrain" else None)
    options = ImportOptions(domains=("terrain",))
    city = build_document(save_game_stub, _metadata(), catalog=object(), names=object(), options=options).city_json
    with pytest.raises(CS2OfflineError):
        write_document(city, tmp_path / "city.txt")


def test_conflicting_payload_keys_are_rejected(monkeypatch, save_game_stub):
    def duplicate(save, catalog, names, options):
        return DomainResult("areas", {"sea_level": 1.0})

    builders = {"terrain": _stub_terrain, "areas": duplicate}
    monkeypatch.setattr(document_module, "_load_builder",
                        lambda name: builders.get(name, lambda *a: DomainResult(name)))
    options = ImportOptions(domains=("terrain", "areas"))
    with pytest.raises(CS2OfflineError):
        build_document(save_game_stub, _metadata(), catalog=object(), names=object(), options=options)
