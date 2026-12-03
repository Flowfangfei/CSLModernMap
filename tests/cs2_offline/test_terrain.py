"""Terrain domain: TerrainSystem/WaterSystem segment parsing and CMM terrain output."""
from __future__ import annotations

import pytest

from csmodernmap.cmm.model import Grid, MapDocument, Terrain
from csmodernmap.cs2_offline.domains import terrain
from csmodernmap.cs2_offline.names import CustomNames
from csmodernmap.cs2_offline.prefabs import PrefabCatalog
from csmodernmap.cs2_offline.systems import terrain as terrain_systems


@pytest.fixture(scope="module")
def terrain_result(save_game):
    return terrain.build(save_game, PrefabCatalog(save_game), CustomNames(save_game),
                         {"city_name": "昭平", "include_outside_terrain": False})


def test_terrain_segment_parses_two_heightmaps(save_game):
    segment = terrain_systems.parse_terrain_segment(save_game)
    assert segment.world_heightmap.shape == (4096, 4096)
    assert segment.heightmap.shape == (4096, 4096)
    assert (segment.playable_area.x, segment.playable_area.y) == (14336.0, 14336.0)
    assert (segment.playable_offset.x, segment.playable_offset.y) == (-7168.0, -7168.0)
    assert (segment.world_offset.x, segment.world_offset.y) == (-28672.0, -28672.0)
    assert segment.cell == 3.5 and segment.has_backdrop
    # 主高度图换算成米后与研究报告的范围一致（数十米到两千米级）。
    meters = segment.to_meters(segment.heightmap)
    assert 0 < float(meters.min()) < float(meters.max()) <= 4096


def test_playable_terrain_matches_upstream_shape(terrain_result):
    payload = terrain_result.payload["terrain"]
    assert (payload["rows"], payload["cols"]) == (1024, 1024)
    assert payload["cell"] == 14.0 and payload["source_subsampled"] == 4
    assert payload["origin"] == {"x": -7166.25, "z": -7166.25}
    assert terrain_result.payload["sea_level"] == pytest.approx(93.0)
    height = Grid.from_dict(payload["height"])
    depth = Grid.from_dict(payload["water_depth"])
    assert height.values.shape == (1024, 1024) and depth.values.shape == (1024, 1024)
    assert height.values.min() >= 0
    assert depth.values.min() >= 0 and depth.values.max() > 10


def test_outside_terrain_covers_whole_world(save_game):
    result = terrain.build(save_game, PrefabCatalog(save_game), CustomNames(save_game),
                           {"city_name": "昭平", "include_outside_terrain": True})
    payload = result.payload["terrain"]
    assert (payload["rows"], payload["cols"]) == (4096, 4096)
    assert payload["origin"] == {"x": -28672.0, "z": -28672.0}
    assert payload["cell"] == 14.0 and payload["source_subsampled"] == 1


def test_terrain_loads_through_model(terrain_result):
    terrain_model = Terrain.from_dict(terrain_result.payload["terrain"])
    assert terrain_model.cell == 14.0 and terrain_model.rows == 1024
    document = MapDocument.from_dict({
        "schema_version": "cmm1.1", "metadata": {"origin": {"game": "cs2", "exporter": "t", "source_name": "t"}},
        "sea_level": terrain_result.payload["sea_level"], "terrain": terrain_result.payload["terrain"],
        "nodes": [], "networks": [], "buildings": [], "districts": [], "stops": [], "transit_lines": [],
        "routes": [], "derived": {},
    })
    assert document.terrain.height.values.shape == (1024, 1024)
