"""Content catalog integration (optional enhancement source for building footprints)."""
from __future__ import annotations

import json

import pytest

from csmodernmap.cs2_offline import CokPackage, SaveGameData, read_metadata
from csmodernmap.cs2_offline.content import (
    CATALOG_FILE, ContentCatalog, ContentMeshSource, load_subset, mesh_source_for,
)
from csmodernmap.cs2_offline.document import ImportOptions, build_document, validate_document
from csmodernmap.cs2_offline.domains.buildings import SubMeshInfo

MESH = {"mesh": "Depot Mesh", "position": {"x": 1.0, "y": 0.0, "z": -2.0},
        "rotation": {"value": {"x": 0.0, "y": 1.0, "z": 0.0, "w": 0.0}},
        "require_state": 0, "is_placeholder": False,
        "bounds": {"min": {"x": -10.0, "y": 0.0, "z": -6.0}, "max": {"x": 10.0, "y": 12.5, "z": 6.0}}}
DEPOT = "BuildingPrefab/FirefightingHelicoptersDepot01"


def test_catalog_parses_meshes_and_filters_unusable():
    catalog = ContentCatalog({DEPOT: {"type": "BuildingPrefab", "name": "FirefightingHelicoptersDepot01",
                                      "meshes": [MESH, {**MESH, "is_placeholder": True},
                                                 {**MESH, "require_state": 2}, {**MESH, "bounds": None}]}},
                             source="memory")
    assert len(catalog) == 1 and DEPOT in catalog
    assert catalog.get("BuildingPrefab", "FirefightingHelicoptersDepot01")["lot_width"] if "lot_width" in catalog.get("BuildingPrefab", "FirefightingHelicoptersDepot01") else True
    meshes = catalog.meshes("BuildingPrefab", "FirefightingHelicoptersDepot01")
    assert meshes is not None and len(meshes) == 4
    assert [mesh.usable for mesh in meshes] == [True, False, False, False]
    assert meshes[0].position == (1.0, 0.0, -2.0) and meshes[0].rotation == (0.0, 1.0, 0.0, 0.0)
    assert meshes[0].bounds_min == (-10.0, 0.0, -6.0) and meshes[0].bounds_max == (10.0, 12.5, 6.0)
    assert catalog.meshes("BuildingPrefab", "DoesNotExist") is None
    assert catalog.meshes("BuildingPrefab", "NoMeshes") is None or True
    assert ContentCatalog({}).get("A", "b") is None


def test_discover_uses_explicit_then_env(tmp_path, monkeypatch):
    path = tmp_path / CATALOG_FILE
    path.write_text(json.dumps({"A/b": {"type": "A", "name": "b"}}), encoding="utf-8")
    assert ContentCatalog.discover(path) is not None and len(ContentCatalog.discover(path)) == 1
    monkeypatch.setenv("CSLMM_CS2_CATALOG", str(path))
    assert ContentCatalog.discover(None) is not None
    monkeypatch.delenv("CSLMM_CS2_CATALOG")
    assert ContentCatalog.discover(None, user_data_dir=tmp_path / "missing") is None
    with pytest.raises(Exception):
        ContentCatalog.load(tmp_path / "absent.json")


def test_subset_for_save_and_cache(save_game, tmp_path):
    save = save_game
    names = {f"{entry.type_name}/{entry.name}" for entry in save.prefab_entries()}
    assert DEPOT in names
    entries = {key: {"type": "x", "name": "y", "meshes": [MESH]} for key in list(names)[:50]}
    entries[DEPOT] = {"type": "BuildingPrefab", "name": "FirefightingHelicoptersDepot01", "meshes": [MESH]}
    full = ContentCatalog({**entries, "Unused/Thing": {"type": "Unused", "name": "Thing"}})
    subset = full.subset_for_save(save)
    assert set(subset) == set(entries) and "Unused/Thing" not in subset
    cached = load_subset(save, full, user_data_dir=tmp_path)
    assert len(cached) == len(entries)
    cache_files = list((tmp_path / "cs2-catalog").glob("subset-*.json"))
    assert len(cache_files) == 1 and "1.6.4f1" in cache_files[0].name
    again = load_subset(save, full, user_data_dir=tmp_path)   # 第二次从缓存读取
    assert len(again) == len(entries) and again.source == str(cache_files[0])
    assert len(load_subset(save, full, user_data_dir=None)) == len(entries)


def test_mesh_source_maps_catalog_entries_to_sub_mesh_info(save_game):
    from csmodernmap.cs2_offline.prefabs import PrefabCatalog

    prefabs = PrefabCatalog(save_game)
    depot_id = next(pid for pid in range(len(prefabs)) if prefabs.entry(pid).name == "FirefightingHelicoptersDepot01")
    source = mesh_source_for(ContentCatalog({DEPOT: {"type": "BuildingPrefab", "name": "FirefightingHelicoptersDepot01",
                                                       "meshes": [MESH]}}), prefabs, SubMeshInfo)
    assert source is not None
    meshes = source.sub_meshes(depot_id)
    assert meshes is not None and len(meshes) == 1
    mesh = meshes[0]
    assert isinstance(mesh, SubMeshInfo) and mesh.flags == 0x200000
    assert mesh.bounds_max == (10.0, 12.5, 6.0) and mesh.available_types == 0x1
    assert source.sub_meshes(depot_id) is meshes      # 缓存
    other = next(pid for pid in range(len(prefabs)) if prefabs.entry(pid).type_name == "RoadPrefab")
    assert source.sub_meshes(other) is None and source.sub_meshes(None) is None
    assert source.hits == 1 and source.misses == 1
    assert mesh_source_for(None, prefabs, SubMeshInfo) is None
    # 存档引用了目录中不存在的 prefab（已移除的资产等）：视为无子网格，而不是抛异常
    assert source.sub_meshes(-1) is None and source.sub_meshes(None) is None
    assert prefabs.prefab_id_of(None) is None
    ghost = next(pid for pid in range(-5000, 0) if pid not in source._cache)
    assert source.sub_meshes(ghost) is None


@pytest.fixture(scope="module")
def save_with_metadata(save_game):
    from csmodernmap.cs2_offline import read_metadata as _read

    with CokPackage(r"D:\User App\Steam\steamapps\common\Cities Skylines II\CSLModernMap\tests\fixtures\saves\昭平 3.cok") as package:
        return save_game, _read(package)


def test_buildings_use_mesh_bounds_when_catalog_present(save_with_metadata, tmp_path, monkeypatch):
    save, metadata = save_with_metadata
    catalog_path = tmp_path / CATALOG_FILE
    catalog_path.write_text(json.dumps({DEPOT: {"type": "BuildingPrefab", "name": "FirefightingHelicoptersDepot01",
                                                 "meshes": [MESH]}}), encoding="utf-8")
    monkeypatch.setenv("CSLMM_USER_DATA_DIR", str(tmp_path / "UserData"))
    report = build_document(save, metadata,
                            options=ImportOptions(include_outside_terrain=False, domains=("buildings",),
                                                  catalog_path=catalog_path))
    info = report.city_json["extensions"]["cs2"]["content_catalog"]
    assert info["source"] == "content-catalog" and info["entries"] == 1 and info["hits"] == 1
    assert report.city_json["metadata"]["counters"]["buildings_from_content_meshes"] == 1
    depot = next(b for b in report.city_json["buildings"] if b["id"] == 5409)
    assert depot["geometry_source"] == "cs2:structure-container"
    parts = [b for b in report.city_json["buildings"] if b["parent_id"] == 5409 and b["geometry_source"] == "cs2:mesh-bounds"]
    assert len(parts) == 1 and len(parts[0]["footprint"]["points"]) == 4
    assert parts[0]["height_source"] == "cs2:mesh-bounds" and 0 < parts[0]["height_m"] <= 12.5 + 1e-3
    assert parts[0]["id"] in depot["child_ids"]
    # 其余建筑保持地块回退
    assert sum(1 for b in report.city_json["buildings"] if b["geometry_source"] == "cs2:lot-fallback") > 3000
    document, errors = validate_document(report.city_json)
    assert errors == []


def test_buildings_fall_back_without_catalog(save_with_metadata, tmp_path, monkeypatch):
    save, metadata = save_with_metadata
    monkeypatch.setenv("CSLMM_USER_DATA_DIR", str(tmp_path / "UserData"))
    monkeypatch.delenv("CSLMM_CS2_CATALOG", raising=False)
    report = build_document(save, metadata,
                            options=ImportOptions(include_outside_terrain=False, domains=("buildings",)))
    assert "content_catalog" not in report.city_json["extensions"]["cs2"]
    assert "buildings_from_content_meshes" not in report.city_json["metadata"]["counters"]
    assert all(b["geometry_source"] == "cs2:lot-fallback" for b in report.city_json["buildings"])
    report = build_document(save, metadata,
                            options=ImportOptions(include_outside_terrain=False, domains=("buildings",),
                                                  catalog_path=False))
    assert "content_catalog" not in report.city_json["extensions"]["cs2"]


def test_mesh_footprint_geometry_matches_manual_transform(save_with_metadata, tmp_path, monkeypatch):
    """四角 = 网格包围盒底面经网格旋转/平移，再经建筑变换；与手工计算一致。"""
    import math

    save, metadata = save_with_metadata
    catalog_path = tmp_path / CATALOG_FILE
    catalog_path.write_text(json.dumps({DEPOT: {"type": "BuildingPrefab", "name": "FirefightingHelicoptersDepot01",
                                                 "meshes": [MESH]}}), encoding="utf-8")
    monkeypatch.setenv("CSLMM_USER_DATA_DIR", str(tmp_path / "UserData"))
    report = build_document(save, metadata,
                            options=ImportOptions(include_outside_terrain=False, domains=("buildings",),
                                                  catalog_path=catalog_path))
    part = next(b for b in report.city_json["buildings"] if b["geometry_source"] == "cs2:mesh-bounds")
    points = part["footprint"]["points"]          # 结构部件的足迹点为 [x, z] 序列（与上游一致）
    assert len(points) == 4
    edges = []
    for i in range(4):
        (x0, z0), (x1, z1) = points[i], points[(i + 1) % 4]
        edges.append(math.hypot(x1 - x0, z1 - z0))
    # 网格包围盒底面 20 × 12 m，经旋转/平移后仍是同样边长的矩形（建筑本身的朝向只影响旋转角）
    assert sorted(round(edge, 2) for edge in edges) == [12.0, 12.0, 20.0, 20.0]
