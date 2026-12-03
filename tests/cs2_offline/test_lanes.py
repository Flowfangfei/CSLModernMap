"""Lane index: EdgeLane variable-length decoding and lane facts per edge."""
from __future__ import annotations

import pytest

from csmodernmap.cs2_offline import CokPackage, SaveGameData
from csmodernmap.cs2_offline.lanes import (
    EDGE_DELTA_CODES, LaneIndex, decode_edge_lane_block, edge_delta_is_usable,
)
from csmodernmap.cs2_offline.prefabs import PrefabCatalog
from csmodernmap.cs2_offline.savegame import ComponentBlock, ComponentType


def _block(data: bytes, *, decoded: bool, record_size: int = 0):
    block = ComponentBlock(ComponentType(0, 2, "Game.Net.EdgeLane"), len(data))
    if decoded:
        block.decoded = True
        block.record_size = record_size
        block.data = data
    else:
        block.decoded = False
        block.reason = "variable"
        block.raw = data
    return block


def test_edge_lane_codes_follow_il_pattern():
    assert EDGE_DELTA_CODES == {1: (0.0, 0.5), 2: (0.5, 1.0), 3: (0.0, 1.0),
                                4: (1.0, 0.5), 5: (0.5, 0.0), 6: (1.0, 0.0)}


def test_decode_standard_only_block():
    assert decode_edge_lane_block(_block(bytes([3, 1, 6]), decoded=True, record_size=1), 3) == [
        (0.0, 1.0), (0.0, 0.5), (1.0, 0.0)]


def test_decode_variable_block_with_custom_delta():
    import struct

    raw = bytes([2, 0]) + struct.pack("<ff", 0.25, 0.75) + bytes([5])
    assert decode_edge_lane_block(_block(raw, decoded=False), 3) == [
        (0.5, 1.0), (0.25, 0.75), (0.5, 0.0)]


def test_decode_rejects_truncated_or_trailing_bytes():
    with pytest.raises(ValueError):
        decode_edge_lane_block(_block(bytes([0, 1, 2]), decoded=False), 1)
    with pytest.raises(ValueError):
        decode_edge_lane_block(_block(bytes([1, 9]), decoded=False), 1)
    with pytest.raises(ValueError):
        decode_edge_lane_block(_block(bytes([0, 0]), decoded=True, record_size=1), 2)


def test_edge_delta_is_usable_matches_upstream_rule():
    assert edge_delta_is_usable((0.0, 1.0)) and edge_delta_is_usable((1.0, 0.5))
    assert not edge_delta_is_usable((0.5, 0.0))      # cmax <= 0.5 → 上游同样排除
    assert not edge_delta_is_usable((0.5, 0.5))      # cmin > 0.5 不成立，但 cmax <= 0.5 → 不可用
    assert not edge_delta_is_usable((0.75, 0.9))     # cmin > 0.5
    assert not edge_delta_is_usable((0.25, 0.5))     # cmax <= 0.5
    assert not edge_delta_is_usable((float("nan"), 1.0))


@pytest.fixture(scope="module")
def lane_index(save_game):
    return LaneIndex(save_game)


def test_lane_index_counts_and_facts(lane_index, save_game):
    lanes = [lane for group in lane_index._lanes.values() for lane in group]
    assert len(lanes) == 267246 and len(lane_index) == 40753
    assert sum(1 for lane in lanes if lane.car_flags is not None) == 49845
    assert sum(1 for lane in lanes if lane.delta is not None) == 67980
    # 自定义 delta（编码 0 + float2）：1.6.4f1 存档中有 2606 条
    standard = set(EDGE_DELTA_CODES.values())
    assert sum(1 for lane in lanes if lane.delta is not None and lane.delta not in standard) == 2606
    assert all(lane.owner >= 0 for lane in lanes)


def test_small_road_lanes_carry_direction_speed_and_flow(lane_index, save_game):
    catalog = PrefabCatalog(save_game)
    roads = []
    for archetype in save_game.archetypes_with("Game.Net.Edge", "Game.Net.Curve", "Game.Net.Road"):
        arch = save_game.archetypes[archetype]
        refs = save_game.archetype_block(archetype, "Game.Prefabs.PrefabRef").records("<i4")
        for row in range(arch.entity_count):
            prefab_id = catalog.prefab_id_of(int(refs[row]))
            if prefab_id is not None and 0 <= prefab_id < len(catalog) and catalog.entry(prefab_id).name == "Small Road":
                roads.append(arch.entity_start + row)
    assert roads
    checked = 0
    for edge in roads:
        drive = [lane for lane in lane_index.of_edge(edge)
                 if lane.is_edge_sub_lane and lane.car_flags is not None and lane.delta is not None
                 and (lane_index.prefab_id(catalog, lane) is not None
                      and catalog.entry(lane_index.prefab_id(catalog, lane)).name == "Car Drive Lane 3")]
        if len(drive) < 2:
            continue
        # 路口附近车道被拆成半段，全部命中 6 种标准编码之一
        assert set(lane.delta for lane in drive) <= set(EDGE_DELTA_CODES.values())
        assert all(lane.curve is not None and lane.curve.shape == (4, 3) for lane in drive)
        assert all(abs(lane.speed_limit - 22.22) < 0.01 for lane in drive)
        assert all(lane.duration is not None and lane.distance is not None for lane in drive)
        checked += 1
        if checked >= 20:
            break
    assert checked >= 20
