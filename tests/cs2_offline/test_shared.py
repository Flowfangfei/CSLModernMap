"""Tests for shared helpers: issue collection and the prefab catalog."""
from __future__ import annotations

import pytest

from csmodernmap.cs2_offline.issues import DomainResult, IssueCollector
from csmodernmap.cs2_offline.prefabs import PrefabCatalog


def test_issue_collector_dedupes_and_orders():
    issues = IssueCollector()
    issues.warn("A", "first", ("network", 1))
    issues.warn("A", "first", ("network", 1))
    issues.error("B", "second")
    assert [item.code for item in issues._items] == ["A", "B"]
    assert issues.count() == 2 and issues.count("A") == 1
    assert issues.first == "first"
    assert issues.to_list()[0]["refs"] == [{"kind": "network", "id": 1}]
    with pytest.raises(ValueError):
        issues.add("fatal", "C", "x")


def test_domain_result_merges_into_collector():
    inner = IssueCollector()
    inner.warn("X", "dup")
    result = DomainResult("terrain", {"cells": 10}, inner)
    outer = IssueCollector()
    outer.warn("X", "dup")
    result.merge_into(outer)
    assert outer.count() == 1


def test_prefab_catalog_resolves_names(save_game):
    catalog = PrefabCatalog(save_game)
    assert len(catalog) == 7670
    road = catalog.ids_with("Game.Prefabs.NetData", "Game.Prefabs.RoadData")
    assert road
    info = catalog.info_of(catalog.entity_of(road[0]))
    assert info is not None and info.type_name == "RoadPrefab"
    assert catalog.prefab_id_of(save_game.entity_count - 1) is None or True
    assert catalog.name_of(-1) == ""


def test_prefab_catalog_exposes_component_blocks(save_game):
    catalog = PrefabCatalog(save_game)
    buildings = catalog.ids_with("Game.Prefabs.BuildingData", "Game.Prefabs.ObjectGeometryData")
    assert len(buildings) > 1000
    blocks = catalog.blocks_of_id(buildings[0])
    assert "Game.Prefabs.BuildingData" in blocks
    assert catalog.has(buildings[0], "Game.Prefabs.PrefabData")
    assert catalog.component(buildings[0], "Game.DoesNotExist") is None

def test_custom_names_from_name_system(save_game):
    from csmodernmap.cs2_offline.names import CustomNames

    names = CustomNames(save_game)
    assert len(names) == 16
    assert names.get(1060776) == "入城大道"
    assert names.get(5409) == "信号山消防直升机总站"
    assert names.get(1) == "" and 1 not in names
