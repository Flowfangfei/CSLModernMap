"""Network domain: classification, cross-section derivation and geometry."""
from __future__ import annotations

from collections import Counter

import numpy as np
import pytest

from csmodernmap.cmm.model import MapDocument, NetworkNode, NetworkSegment
from csmodernmap.cs2_offline.domains import network
from csmodernmap.cs2_offline.names import CustomNames
from csmodernmap.cs2_offline.prefabs import PrefabCatalog

PLAYABLE_HALF = 7168.0
WORLD_TOLERANCE = 256.0


@pytest.fixture(scope="module")
def network_result(save_game):
    catalog = PrefabCatalog(save_game)
    return network.build(save_game, catalog, CustomNames(save_game), {"city_name": "昭平"})


def _minimal_document(payload: dict) -> MapDocument:
    return MapDocument.from_dict({
        "schema_version": "cmm1.1",
        "metadata": {"origin": {"game": "cs2", "exporter": "test", "source_name": "t"}},
        "sea_level": 0, "terrain": {}, "buildings": [], "districts": [], "stops": [],
        "transit_lines": [], "routes": [], "derived": {},
        "nodes": payload["nodes"], "networks": payload["networks"],
    })


def test_nodes_and_edges_counts(network_result):
    counters = network_result.counters
    assert counters["nodes"] == 13512
    kinds = counters["network_kinds"]
    assert kinds["ROAD"] == 3416 and kinds["RAIL"] == 606 and kinds["METRO"] == 50
    assert kinds["BEAUTIFICATION"] >= 1000
    assert counters["networks"] == sum(kinds.values())
    assert counters["networks_skipped_airspace"] == 0


def test_road_levels_and_modes(network_result):
    roads = [n for n in network_result.payload["networks"] if n["kind"] == "ROAD"]
    levels = Counter(n["level"] for n in roads)
    assert levels["HIGHWAY"] == 1763 and levels["MAIN"] == 166 and levels["BRANCH"] == 1487
    modes = Counter(n["mode"] for n in network_result.payload["networks"])
    assert modes["GROUND"] == 3789 and modes["ELEVATED"] == 1000 and modes["TUNNEL"] == 434
    hints = Counter(n["mode_hint"] for n in network_result.payload["nodes"])
    assert hints["ELEVATED"] == 808 and hints["TUNNEL"] == 698


def test_known_prefabs_match_game_widths_and_lanes(network_result):
    seen = {}
    for n in network_result.payload["networks"]:
        if n["kind"] == "ROAD":
            seen.setdefault((n["name"], n["mode"]), n)
    small = seen[("Small Road", "GROUND")]
    assert (small["width"], small["level"]) == (16.0, "BRANCH")
    assert small["lane_summary"] == {"car_lane_count": 2, "direction": 0}
    medium = seen[("Medium Road", "GROUND")]
    assert (medium["width"], medium["level"], medium["lane_summary"]["car_lane_count"]) == (24.0, "MAIN", 6)
    oneway = seen[("Highway Oneway - 2 lanes", "GROUND")]
    assert oneway["lane_summary"]["direction"] == 1 and oneway["level"] == "HIGHWAY"
    elevated = seen[("Highway Oneway - 2 lanes", "ELEVATED")]
    assert elevated["width"] == 13.0  # m_ElevatedWidth
    train = next(n for n in network_result.payload["networks"] if n["name"] == "Twoway Train Track")
    assert train["kind"] == "RAIL" and train["width"] == 8.0 and train["lane_summary"]["direction"] == 0


def test_car_navigation_facts_come_from_native_lanes(network_result):
    roads = [n for n in network_result.payload["networks"] if n["kind"] == "ROAD"]
    assert all(n["car_access"]["source"] == "cs2-native-lanes-v1" for n in roads)
    assert all(n["car_speed"]["unit"] == "m/s" and n["car_speed"]["source"] == "cs2-effective-car-lanes-v1"
               for n in roads)
    by_name = {}
    for n in roads:
        by_name.setdefault(n["name"], n)
    small = by_name["Small Road"]
    assert small["car_access"] == {"forward": "allowed", "backward": "allowed", "source": "cs2-native-lanes-v1"}
    assert small["car_speed"]["forward"] == pytest.approx(22.222, abs=1e-2)
    assert small["car_speed"]["backward"] == pytest.approx(22.222, abs=1e-2)
    oneway = by_name["Highway Oneway - 2 lanes"]
    assert oneway["car_access"]["forward"] == "allowed" and oneway["car_access"]["backward"] == "forbidden"
    assert oneway["car_speed"]["forward"] == pytest.approx(66.667, abs=1e-2) and oneway["car_speed"]["backward"] is None
    alley = by_name["Alley Oneway"]
    assert alley["car_access"]["backward"] == "forbidden" and alley["car_speed"]["forward"] == pytest.approx(16.667, abs=1e-2)
    # 非道路网络（轨道、步道）不带通行事实
    assert all("car_access" not in n for n in network_result.payload["networks"] if n["kind"] != "ROAD")
    codes = {issue.code for issue in network_result.issues._items}
    assert not codes & {"CAR_DIRECTION_ASSUMED", "CAR_DIRECTION_UNAVAILABLE", "CAR_SPEED_UNAVAILABLE"}


def test_car_navigation_rules_mirror_upstream():
    from csmodernmap.cs2_offline.domains.network import CarNavigationFacts, car_navigation
    from csmodernmap.cs2_offline.issues import IssueCollector
    from csmodernmap.cs2_offline.lanes import LaneRecord

    import numpy as np

    class _Block:
        decoded = True
        record_size = 4

        def __init__(self, road_types, restricted):
            self._rows = np.array([(road_types, 0, restricted)],
                                  dtype=[("m_RoadTypes", "u1"), ("m_MaxSize", "u1"), ("m_RestrictedCarTypes", "<u2")])

        def records(self, dtype):
            return self._rows

    class _Catalog:
        """只实现 car_navigation 用到的目录接口。"""

        def __init__(self, road_types=1, restricted=0):
            self._block = _Block(road_types, restricted)

        def component(self, prefab_id, name):
            return self._block

        def row_of(self, prefab_id):
            return 0

    class _Lanes:
        def prefab_id(self, catalog, lane):
            return 7

    class _Blocks(dict):
        pass

    issues = IssueCollector()

    def lane(entity, delta, flags=0, speed=10.0, **kw):
        return LaneRecord(entity=entity, owner=1, prefab_ref=entity, master=kw.get("master", False),
                          secondary=False, node_lane=kw.get("node_lane", False), deleted=False, temp=False,
                          delta=delta, curve=None, car_flags=flags, speed_limit=speed, duration=None, distance=None)

    # 节点车道与主车道被忽略 → 没有可用车道 → 两个方向都禁止（上游语义，无警告）
    facts = car_navigation([lane(1, None, node_lane=True), lane(2, (0.0, 1.0), master=True)], _Catalog(), _Lanes(), 1, issues)
    assert (facts.forward, facts.backward) == (False, False)
    assert facts.access() == {"forward": "forbidden", "backward": "forbidden", "source": "cs2-native-lanes-v1"}
    assert "CAR_DIRECTION_ASSUMED" not in {i.code for i in issues._items}

    # 完全没有车道 → 方向未知 → 默认允许并给出 CAR_DIRECTION_ASSUMED
    issues = IssueCollector()
    facts = car_navigation([], _Catalog(), _Lanes(), 1, issues)
    assert facts.forward is None and facts.backward is None
    assert facts.access() == {"forward": "allowed", "backward": "allowed", "source": "cs2-default-allow-v1"}
    assert "CAR_DIRECTION_ASSUMED" in {i.code for i in issues._items}

    # 正向全段 + 反向全段 → 双向；各方向限速取该方向车道的最大值
    issues = IssueCollector()
    facts = car_navigation([lane(1, (0.0, 1.0), speed=10.0), lane(2, (1.0, 0.0), speed=16.0),
                            lane(3, (0.0, 1.0), speed=12.0)], _Catalog(), _Lanes(), 1, issues)
    assert (facts.forward, facts.backward) == (True, True)
    assert facts.speed() == {"forward": 12.0, "backward": 16.0, "unit": "m/s", "source": "cs2-effective-car-lanes-v1"}
    assert facts.access() == {"forward": "allowed", "backward": "allowed", "source": "cs2-native-lanes-v1"}

    # 公交专用 / 禁行 / 跑道车道不参与：没有可用车道时两个方向都禁止（上游语义）
    for catalog, kwargs in ((_Catalog(), {"flags": 0x8000}), (_Catalog(restricted=1), {}), (_Catalog(road_types=16), {})):
        issues = IssueCollector()
        facts = car_navigation([lane(1, (0.0, 1.0), **kwargs)], catalog, _Lanes(), 1, issues)
        assert (facts.forward, facts.backward) == (False, False)
        assert facts.access() == {"forward": "forbidden", "backward": "forbidden", "source": "cs2-native-lanes-v1"}
        assert facts.speed()["forward"] is None and facts.speed()["backward"] is None

    # 缺少方向信息 → 标记未知并给出 CAR_DIRECTION_UNAVAILABLE
    issues = IssueCollector()
    facts = car_navigation([lane(1, None)], _Catalog(), _Lanes(), 1, issues)
    assert facts.forward is None and facts.backward_speed_incomplete
    assert "CAR_DIRECTION_UNAVAILABLE" in {i.code for i in issues._items}

    # 无效限速 → 该方向限速省略
    issues = IssueCollector()
    facts = car_navigation([lane(1, (0.0, 1.0), speed=0.0)], _Catalog(), _Lanes(), 1, issues)
    assert facts.forward is True and facts.forward_speed is None
    assert "CAR_SPEED_UNAVAILABLE" in {i.code for i in issues._items}
    assert CarNavigationFacts(1).access()["source"] == "cs2-default-allow-v1"


def test_geometry_is_within_map_and_models_load(network_result):
    payload = network_result.payload
    for node in payload["nodes"]:
        NetworkNode.from_dict(node)
        assert abs(node["pos"]["x"]) <= PLAYABLE_HALF + WORLD_TOLERANCE
        assert abs(node["pos"]["z"]) <= PLAYABLE_HALF + WORLD_TOLERANCE
    node_ids = {node["id"] for node in payload["nodes"]}
    for segment in payload["networks"]:
        record = NetworkSegment.from_dict(segment)
        assert segment["start_id"] in node_ids and segment["end_id"] in node_ids
        points = record.geometry.points
        assert len(points) >= 2
        for point in points:
            assert abs(point.x) <= PLAYABLE_HALF + WORLD_TOLERANCE
        if segment["kind"] in {"ROAD", "BEAUTIFICATION"}:
            assert segment["level"] is not None
            # 上游格式：footprint.points = [[x, z], ...]（移植 BuildRoadFootprint）。
            footprint = segment.get("footprint", {}).get("points", [])
            if segment["width"] > 0:
                assert len(footprint) >= 4
                assert footprint[0] == footprint[-1]
                assert all(isinstance(point, list) and len(point) == 2 for point in footprint)
                xs = [p[0] for p in footprint]
                assert max(xs) - min(xs) > 0
    document = _minimal_document(payload)
    errors = [issue for issue in document.validate() if issue.severity == "error"]
    assert errors == []


def test_extensions_follow_upstream_shape(network_result):
    modes = network_result.extensions["network_modes"]
    assert modes and all(set(value) == {"car", "bicycle", "bus", "tram", "train", "subway"} for value in modes.values())
    state = network_result.payload["_network_state"]
    assert set(state) == {"node_ids", "network_ids", "derived_node_keys", "next_node_id", "next_network_id"}
    assert len(state["node_ids"]) == 13512


# ---------------------------------------------------------------- 纯函数单元测试 --

def test_interpolate_straight_line_yields_endpoints():
    pts = np.array([[0, 0, 0], [10, 0, 0], [20, 0, 0], [30, 0, 0]], dtype=np.float64)
    points = network.build_centerline(pts)
    assert len(points) == 2 and np.array_equal(points[-1], pts[3])


def test_interpolate_curve_samples_by_gap():
    pts = np.array([[0, 0, 0], [0, 0, 100], [100, 0, 100], [100, 0, 0]], dtype=np.float64)
    points = network.build_centerline(pts)
    assert len(points) > 10
    assert np.array_equal(points[0], pts[0]) and np.array_equal(points[-1], pts[3])


def test_footprint_is_closed_and_offset_by_half_width():
    center = [np.array([0.0, 0, 0.0]), np.array([100.0, 0, 0.0])]
    polygon = network.build_footprint(center, 16.0)
    assert polygon[0] == polygon[-1]
    zs = {z for _, z in polygon}
    assert zs == {-8.0, 8.0}
    xs = sorted({x for x, _ in polygon})
    assert xs[0] == 0.0 and xs[-1] == 100.0
    assert network.build_footprint(center, 0) == []


def test_elevation_mode_follows_upstream_thresholds():
    assert network._elevation_mode(None) == "GROUND"
    assert network._elevation_mode((0.0, -4.0)) == "TUNNEL"
    assert network._elevation_mode((8.0, 8.0)) == "ELEVATED"
    assert network._elevation_mode((1.0, 1.0)) == "GROUND"


def test_road_level_rules_mirror_upstream():
    def info(name, width, flags):
        return network.NetPrefabInfo(1, "RoadPrefab", name, width, width, flags)

    assert network._road_level(info("Highway", 12, network.ROAD_FLAG_HIGHWAY_RULES), 2, False) == "HIGHWAY"
    assert network._road_level(info("Wide Path", 6, 0), 0, True) == "BEAUTIFICATION"
    assert network._road_level(info("Medium Road", 24, 0), 4, True) == "MAIN"
    assert network._road_level(info("Alley", 8, 0), 2, False) == "BRANCH"
    assert network._road_level(info("Custom 30m", 30, 0), 2, False) == "MAIN"


def test_lane_prefab_category_bits():
    info = network.LanePrefabInfo(1, network.LANE_FLAG_PUBLIC_ONLY | network.LANE_FLAG_PEDESTRIAN, 3, 17, 0)
    assert info.category == network.CAT_CAR | network.CAT_BUS | network.CAT_PED
    bike = network.LanePrefabInfo(2, 0, 1.5, network.ROAD_TYPE_BICYCLE, 0)
    assert bike.category == network.CAT_BIKE
    subway = network.LanePrefabInfo(3, 0x40, 4, 0, network.TRACK_TYPE_SUBWAY)
    assert subway.category == network.CAT_SUBWAY
