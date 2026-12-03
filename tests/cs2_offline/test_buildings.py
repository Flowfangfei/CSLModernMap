"""建筑域测试：夹具（昭平 3.cok）上的端到端映射 + 合成数据的几何/分类/provider 路径。

夹具缺失时相关测试自动跳过；绝不读取用户目录中的其它存档。
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from csmodernmap.cs2_offline.domains import buildings as B
from csmodernmap.cs2_offline.layouts import buildings as L
from csmodernmap.cmm.model import Building, BuildingRole

PLAYABLE_HALF = 7168.0  # 标准地图可玩区域半宽（14336 / 2）


# ---------------------------------------------------------------------------
# 合成数据：分类规则
# ---------------------------------------------------------------------------

def test_tokens_split_camel_case_and_separators():
    # 数字不触发分词；上游 Tokens 对每个大写字母（当前 token 非空时）都另起一词，
    # 非字母数字字符只负责切分。
    assert B.tokens("FireHouse01") == ["fire", "house01"]
    assert B.tokens("EU_ResidentialMedium01_L1_2x4") == ["e", "u", "residential", "medium01", "l1", "2x4"]
    assert B.tokens("Parks & Recreation") == ["parks", "recreation"]
    assert B.tokens("XMSZInternationalHeadquarters") == ["x", "m", "s", "z", "international", "headquarters"]
    assert B.tokens("") == []
    assert B.tokens("北京丽泽Road") == ["北京丽泽", "road"]
    assert B.has_token("XMSZInternationalHeadquarters", "international")
    assert not B.has_token("FireHouse01", "hospital")
    assert not B.has_token("BicycleStop01", "bus")  # 前缀匹配，不是子串


def test_role_to_fields_matches_upstream_table():
    assert B.role_to_fields("AIRPORT", "x") == ("AIRPORT", "PublicTransport", "PublicTransportPlane")
    assert B.role_to_fields("TRANSIT_STATION", "MetroStation01") == (
        "TRANSIT_STATION", "PublicTransport", "PublicTransportMetro")
    assert B.role_to_fields("EMERGENCY", "PoliceStation01") == ("EMERGENCY", "PoliceDepartment", "")
    assert B.role_to_fields("EMERGENCY", "FireHouse01") == ("EMERGENCY", "FireDepartment", "")
    assert B.role_to_fields("PARK_SERVICE", "x") == ("PARK_SERVICE", "Beautification", "BeautificationParks")
    assert B.role_to_fields("LEISURE", "x") == ("LEISURE", "Beautification", "")
    assert B.role_to_fields("INFRASTRUCTURE", "SolarPowerPlantAdvanced01") == ("INFRASTRUCTURE", "Electricity", "")
    assert B.role_to_fields("INFRASTRUCTURE", "SewageOutlet01") == ("INFRASTRUCTURE", "Water", "")
    assert B.role_to_fields("INFRASTRUCTURE", "GarbageDepot01") == ("INFRASTRUCTURE", "Garbage", "")
    assert B.role_to_fields("INFRASTRUCTURE", "Landfill01") == ("INFRASTRUCTURE", "None", "")
    assert B.role_to_fields("INFRASTRUCTURE", "ParkingLot01") == ("INFRASTRUCTURE", "None", "")


def test_keyword_matching_and_transport_sub_service():
    assert B.match_role_by_keywords("FireHouse01", "") == "EMERGENCY"
    assert B.match_role_by_keywords("ElementarySchool01", "") == "EDUCATION"
    assert B.match_role_by_keywords("", "Fire & Rescue") == "EMERGENCY"
    assert B.match_role_by_keywords("", "Parks & Recreation") == "PARK_SERVICE"
    assert B.match_role_by_keywords("BicycleStop01", "Roads") is None
    # prefab 名优先于服务名：同一角色表内按 prefab 名命中
    assert B.match_role_by_keywords("TrainStation01", "Fire & Rescue") == "TRANSIT_STATION"
    assert B.transport_sub_service("EU_BusStopBicycle01") == "PublicTransportBus"
    assert B.transport_sub_service("MetroStation01") == "PublicTransportMetro"
    assert B.transport_sub_service("Harbour01") == "PublicTransportShip"
    assert B.transport_sub_service("PostOffice01") == "PublicTransportPost"
    assert B.transport_sub_service("Depot01") == ""


def test_extract_classification_and_placeholder():
    assert B.extract_classification("OreMine01") == ("PlayerIndustry", "PlayerIndustryOre")
    assert B.extract_classification("FarmBarn01") == ("PlayerIndustry", "PlayerIndustryFarming")
    assert B.extract_classification("Fishery01") == ("Fishing", "")
    assert B.extract_classification("TimberSawmill01") == ("PlayerIndustry", "PlayerIndustryForestry")
    assert B.extract_classification("OilDrill01") == ("PlayerIndustry", "PlayerIndustryOil")
    assert B.extract_classification("Sawmill01") == ("PlayerIndustry", "")
    assert B.is_industry_area_placeholder("IndustrialAreaPlaceholder01")
    assert not B.is_industry_area_placeholder("PlaceholderBuilding01")


def test_classify_by_zone_uses_area_type_and_office_flag():
    assert B.classify_by_zone(None) == (None, "", "")
    assert B.classify_by_zone((L.AREA_TYPE_RESIDENTIAL, 0)) == ("RESIDENTIAL", "Residential", "")
    assert B.classify_by_zone((L.AREA_TYPE_COMMERCIAL, 0)) == ("COMMERCIAL", "Commercial", "")
    assert B.classify_by_zone((L.AREA_TYPE_INDUSTRIAL, 0)) == ("INDUSTRIAL", "Industrial", "")
    assert B.classify_by_zone((L.AREA_TYPE_INDUSTRIAL, L.ZONE_FLAG_OFFICE)) == ("OFFICE", "Office", "")
    assert B.classify_by_zone((L.AREA_TYPE_NONE, 1)) == (None, "", "")


def test_add_child_link_first_parent_wins():
    children: dict[int, list[int]] = {}
    parents: dict[int, int] = {}
    assert B.add_child_link(children, parents, 1, 2)
    assert not B.add_child_link(children, parents, 3, 2)
    assert not B.add_child_link(children, parents, 4, 4)
    assert children == {1: [2]} and parents == {2: 1}


# ---------------------------------------------------------------------------
# 合成数据：几何
# ---------------------------------------------------------------------------

def _yaw(degrees: float) -> B.Quat:
    half = math.radians(degrees) / 2
    return (0.0, math.sin(half), 0.0, math.cos(half))


def _roll(degrees: float) -> B.Quat:
    half = math.radians(degrees) / 2
    return (0.0, 0.0, math.sin(half), math.cos(half))


def test_rotate_matches_rotation_matrix():
    rng = np.random.default_rng(7)
    for _ in range(50):
        q = rng.normal(size=4)
        q /= np.linalg.norm(q)
        x, y, z, w = q
        v = rng.normal(size=3)
        matrix = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
            [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
            [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
        ])
        expected = matrix @ v
        actual = B.rotate(tuple(q), tuple(v))
        assert np.allclose(actual, expected, atol=1e-9)


def test_building_footprint_axis_aligned_and_rotated():
    points = B.building_footprint((100.0, 0.0, 200.0), B.IDENTITY, (16.0, 8.0))
    assert [(p["x"], p["z"]) for p in points] == [(92.0, 196.0), (108.0, 196.0), (108.0, 204.0), (92.0, 204.0)]
    # 绕 Y 轴 90°：16×8 的地块变为 8×16，中心不变
    rotated = B.building_footprint((100.0, 0.0, 200.0), _yaw(90.0), (16.0, 8.0))
    xs = [p["x"] for p in rotated]
    zs = [p["z"] for p in rotated]
    assert (max(xs) - min(xs), max(zs) - min(zs)) == pytest.approx((8.0, 16.0))
    assert ((max(xs) + min(xs)) / 2, (max(zs) + min(zs)) / 2) == pytest.approx((100.0, 200.0))
    # 第一角 (-8, -4) 旋转到 (z, -x) = (-4, +8)
    assert (rotated[0]["x"], rotated[0]["z"]) == pytest.approx((96.0, 208.0))
    # 任意角度：边长保持（毫米取整误差以内）
    tilted = B.building_footprint((0.0, 0.0, 0.0), _yaw(37.0), (16.0, 8.0))
    edges = [math.dist((tilted[i]["x"], tilted[i]["z"]), (tilted[(i + 1) % 4]["x"], tilted[(i + 1) % 4]["z"]))
             for i in range(4)]
    assert sorted(edges) == pytest.approx([8.0, 8.0, 16.0, 16.0], abs=2e-3)


def test_try_measure_bounds_and_rotation():
    bmin, bmax = (-4.0, 0.0, -4.0), (4.0, 10.0, 4.0)
    ok, height, elevation = B.try_measure(bmin, bmax, (0.0, 0.0, 0.0), B.IDENTITY, (1.0, 1.0, 1.0),
                                          (100.0, 50.0, 200.0), B.IDENTITY)
    assert ok and height == pytest.approx(10.0) and elevation == pytest.approx(50.0)
    # 绕 Z 轴 90° 翻滚：x 方向的 8 m 变成高度，底部为 position.y + min(-x) = 46
    ok, height, elevation = B.try_measure(bmin, bmax, (0.0, 0.0, 0.0), B.IDENTITY, (1.0, 1.0, 1.0),
                                          (100.0, 50.0, 200.0), _roll(90.0))
    assert ok and height == pytest.approx(8.0) and elevation == pytest.approx(46.0)
    # 网格自身偏移参与变换
    ok, height, elevation = B.try_measure(bmin, bmax, (1.0, 2.0, 3.0), B.IDENTITY, (1.0, 1.0, 1.0),
                                          (0.0, 50.0, 0.0), B.IDENTITY)
    assert elevation == pytest.approx(52.0)
    assert not B.try_measure(bmax, bmin, (0.0, 0.0, 0.0), B.IDENTITY, (1.0, 1.0, 1.0),
                             (0.0, 0.0, 0.0), B.IDENTITY)[0]
    assert not B.try_measure((math.nan, 0.0, 0.0), bmax, (0.0, 0.0, 0.0), B.IDENTITY, (1.0, 1.0, 1.0),
                             (0.0, 0.0, 0.0), B.IDENTITY)[0]


# ---------------------------------------------------------------------------
# 合成数据：provider 路径（TryMeasureBuildingMesh / ReadBuildingStructure）
# ---------------------------------------------------------------------------

class _FakeReader:
    def __init__(self, components=(), records=None):
        self._components = set(components)
        self._records = records or {}

    def has(self, entity, name):
        return name in self._components

    def record(self, entity, name, dtype):
        value = self._records.get(name)
        if value is None:
            return None
        array = np.zeros((), dtype=dtype)
        for key, item in value.items():
            array[key] = item
        return array


class _FakeFacts:
    def __init__(self, bounds=((-8.0, 0.0, -8.0), (8.0, 20.0, 8.0)), components=(), direction=-1):
        self._geometry = None
        if bounds is not None:
            self._geometry = np.zeros((), dtype=L.OBJECT_GEOMETRY_DATA)
            self._geometry["m_Bounds_min"], self._geometry["m_Bounds_max"] = bounds
            self._geometry["m_Flags"] = 0
        self._components = set(components)
        self._direction = direction

    def has(self, prefab, name):
        return name in self._components

    def record(self, prefab, name, dtype):
        return None

    def geometry(self, prefab):
        return self._geometry

    def stack_direction(self, prefab):
        return self._direction


def _transform(position=(100.0, 50.0, 200.0), rotation=B.IDENTITY):
    transform = np.zeros((), dtype=L.TRANSFORM)
    transform["m_Position"] = position
    transform["m_Rotation"] = rotation
    return transform


def _mesh(**kwargs):
    defaults = dict(flags=L.SUB_MESH_HAS_TRANSFORM, bounds_min=(-4.0, 0.0, -4.0), bounds_max=(4.0, 10.0, 4.0))
    defaults.update(kwargs)
    return B.SubMeshInfo(**defaults)


def test_try_measure_building_mesh_regular_mesh():
    measure = B.try_measure_building_mesh(_FakeReader(), _FakeFacts(), 1, 10, _mesh(), _transform(), {})
    assert measure.measured and measure.participates
    assert (measure.height, measure.elevation, measure.source) == (pytest.approx(10.0), pytest.approx(50.0), "cs2:mesh-bounds")
    # 没有 HasTransform 标志时忽略网格自身的位移与旋转
    moved = _mesh(flags=0, position=(5.0, 5.0, 5.0), rotation=_yaw(30.0))
    measure = B.try_measure_building_mesh(_FakeReader(), _FakeFacts(), 1, 10, moved, _transform(), {})
    assert measure.elevation == pytest.approx(50.0)
    # 带 HasTransform 时位移参与
    moved = _mesh(flags=L.SUB_MESH_HAS_TRANSFORM, position=(5.0, 5.0, 5.0))
    measure = B.try_measure_building_mesh(_FakeReader(), _FakeFacts(), 1, 10, moved, _transform(), {})
    assert measure.elevation == pytest.approx(55.0)


def test_try_measure_building_mesh_default_missing_mesh_uses_render_bounds():
    measure = B.try_measure_building_mesh(_FakeReader(), _FakeFacts(), 1, 10,
                                          _mesh(flags=L.SUB_MESH_DEFAULT_MISSING_MESH), _transform(), {})
    assert measure.measured and measure.source == "cs2:render-bounds"
    assert measure.height == pytest.approx(20.0) and measure.elevation == pytest.approx(50.0)
    missing = B.try_measure_building_mesh(_FakeReader(), _FakeFacts(bounds=None), 1, 10,
                                          _mesh(flags=L.SUB_MESH_DEFAULT_MISSING_MESH), _transform(), {})
    assert not missing.measured and missing.reason == "missing object render bounds"


def test_try_measure_building_mesh_exclusions_and_reasons():
    reader, facts, transform = _FakeReader(), _FakeFacts(), _transform()
    skipped = B.try_measure_building_mesh(reader, facts, 1, 10, _mesh(flags=L.SUB_MESH_REQUIRE_CLEAR), transform, {})
    assert not skipped.participates and not skipped.measured
    decal = B.try_measure_building_mesh(reader, facts, 1, 10, _mesh(state=L.MESH_FLAGS_DECAL), transform, {})
    assert not decal.participates
    no_bounds = B.try_measure_building_mesh(reader, facts, 1, 10, _mesh(bounds_min=None, bounds_max=None), transform, {})
    assert not no_bounds.measured and no_bounds.reason == "missing active mesh bounds"
    net_only = B.try_measure_building_mesh(reader, facts, 1, 10, _mesh(available_types=0x2), transform, {})
    assert net_only.reason.startswith("unsupported active mesh type")
    # 语言条件：未知当前语言时视为满足；已知且不满足时不参与
    localized = _mesh(locale_flags=0x2)
    assert B.try_measure_building_mesh(reader, facts, 1, 10, localized, transform, {}).measured
    assert not B.try_measure_building_mesh(reader, facts, 1, 10, localized, transform, {"locale_flags": 0x1}).participates
    # 需要 BatchDataHelpers 的标志离线不可判定：给出原因而不是静默
    stack_reader = _FakeReader(components=[L.C_STACK])
    stack_facts = _FakeFacts(components=[L.C_STACK_DATA])
    undecided = B.try_measure_building_mesh(
        stack_reader, stack_facts, 1, 10, _mesh(flags=L.SUB_MESH_IS_STACK_START | L.SUB_MESH_HAS_TRANSFORM), transform, {})
    assert not undecided.measured and undecided.participates and "BatchDataHelpers" in undecided.reason
    # 建筑 Elevation < 0 → 隧道层 → 不参与；左侧通行选项只放行对应交通标志
    tunnel_reader = _FakeReader(records={L.C_ELEVATION: {"m_Elevation": -1.0, "m_Flags": 0}})
    assert not B.try_measure_building_mesh(tunnel_reader, facts, 1, 10, _mesh(), transform, {}).participates
    left = _mesh(flags=L.SUB_MESH_REQUIRE_LEFT_HAND_TRAFFIC | L.SUB_MESH_HAS_TRANSFORM)
    assert B.try_measure_building_mesh(reader, facts, 1, 10, left, transform, {"left_hand_traffic": True}).measured
    assert not B.try_measure_building_mesh(reader, facts, 1, 10, left, transform, {}).participates
    # 施工中且没有新 prefab、标记物、已清理地块：不参与
    construction = _FakeReader(records={L.C_UNDER_CONSTRUCTION: {"m_NewPrefab": -1, "m_Progress": 0, "m_Speed": 0}})
    assert not B.try_measure_building_mesh(construction, facts, 1, 10, _mesh(), transform, {}).participates
    marker = _FakeReader(components=[L.C_MARKER])
    assert not B.try_measure_building_mesh(marker, facts, 1, 10, _mesh(), transform, {}).participates
    cleared = _FakeReader(records={L.C_DESTROYED: {"m_Event": -1, "m_Cleared": 0.5}})
    lot_facts = _FakeFacts()
    lot_facts._geometry["m_Flags"] = L.GEOMETRY_PHYSICAL | L.GEOMETRY_HAS_LOT  # noqa: SLF001 - 测试注入
    assert not B.try_measure_building_mesh(cleared, lot_facts, 1, 10, _mesh(), transform, {}).participates


def test_read_building_structure_footprint_corners():
    issues = B._GroupedIssues()  # noqa: SLF001 - 测试内部类型
    part = B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(), 3, _transform(), 1, 10, issues, {})
    assert part is not None and part.mesh_index == 3
    assert part.points == [(96.0, 196.0), (104.0, 196.0), (104.0, 204.0), (96.0, 204.0)]
    assert part.height == pytest.approx(10.0) and part.elevation == pytest.approx(50.0)
    # 绕 Y 轴 90° 的 16×8 网格：四角交换
    rotated = B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(rotation=_yaw(90.0), bounds_min=(-8.0, 0.0, -4.0), bounds_max=(8.0, 10.0, 4.0)), 0, _transform(), 1, 10, issues, {})
    assert rotated is not None
    assert sorted(rotated.points) == [(96.0, 192.0), (96.0, 208.0), (104.0, 192.0), (104.0, 208.0)]
    # 非法标志 / 平面退化 / 贴花 / 缺少包围盒
    assert B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(flags=L.SUB_MESH_DEFAULT_MISSING_MESH), 0, _transform(), 1, 10, issues, {}) is None
    assert B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(bounds_min=(-4.0, 0.0, -4.0), bounds_max=(-4.0, 10.0, 4.0)), 0, _transform(), 1, 10, issues, {}) is None
    assert B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(state=L.MESH_FLAGS_DECAL), 0, _transform(), 1, 10, issues, {}) is None
    assert B.read_building_structure(_FakeReader(), _FakeFacts(), _mesh(bounds_min=None, bounds_max=None), 0, _transform(), 1, 10, issues, {}) is None
    assert issues.count("BUILDING_STRUCTURE_UNAVAILABLE", "Active building mesh bounds are missing") == 1


def test_static_mesh_source_and_grouped_issue_format():
    source = B.StaticMeshSource({7: []})
    assert source.sub_meshes(7) == [] and source.sub_meshes(8) is None and source.sub_meshes(None) is None
    assert B.SaveOnlyMeshSource().sub_meshes(1) is None
    issues = B._GroupedIssues()  # noqa: SLF001
    for entity in (1, 2, 3, 4):
        issues.warn_grouped("CODE", "reason", f"Building {entity} omitted", ("building", entity))
    issues.info("INFO", "note")
    from csmodernmap.cs2_offline.issues import IssueCollector

    collector = IssueCollector()
    issues.flush(collector)
    items = collector.to_list()
    assert items[0]["message"] == "reason (4 occurrences). Examples: Building 1 omitted; Building 2 omitted; Building 3 omitted"
    assert items[0]["refs"] == [{"kind": "building", "id": 1}, {"kind": "building", "id": 2}, {"kind": "building", "id": 3}]
    assert items[1] == {"severity": "info", "code": "INFO", "message": "note"}


# ---------------------------------------------------------------------------
# 夹具：布局与端到端映射
# ---------------------------------------------------------------------------

def test_layouts_match_every_fixture_block(save_game):
    report = L.check_layouts(save_game)  # 不符即抛 CorruptSaveData
    sizes = {name.rsplit(".", 1)[-1]: (item["entities"], item["record_size"]) for name, item in report.items()}
    assert sizes["Transform"] == (525_473, 28)
    assert sizes["Building"] == (3_551, 13)
    assert sizes["Owner"] == (606_322, 4)
    assert sizes["ObjectGeometryData"] == (6_028, 72)
    assert sizes["BuildingData"] == (1_587, 12)
    assert sizes["BuildingExtensionData"] == (227, 21)
    assert sizes["ZoneData"] == (57, 4)
    assert sizes["SpawnableBuildingData"] == (1_209, 5)
    assert sizes["ServiceObjectData"] == (643, 4)
    assert report[L.C_UNDER_CONSTRUCTION]["ok"] is None  # 本存档无施工中实体


def test_object_geometry_bounds_are_centered_and_sized(save_game):
    from csmodernmap.cs2_offline.prefabs import PrefabCatalog

    reader = B._EntityReader(save_game)  # noqa: SLF001 - 只读访问器
    facts = B._PrefabFacts(reader, PrefabCatalog(save_game))  # noqa: SLF001
    catalog = PrefabCatalog(save_game)
    centered = 0
    sized = 0
    total = 0
    for prefab_id in catalog.ids_with(L.C_BUILDING_DATA, L.C_OBJECT_GEOMETRY_DATA):
        geometry = facts.geometry(catalog.entity_of(prefab_id))
        low = [float(v) for v in geometry["m_Bounds_min"]]
        high = [float(v) for v in geometry["m_Bounds_max"]]
        size = [float(v) for v in geometry["m_Size"]]
        assert all(math.isfinite(v) for v in (*low, *high)) and all(h >= l for l, h in zip(low, high))
        # 最深的是水电站的坝体（-31.2 m）；最高的是 500 m 的地标塔
        assert low[1] > -64.0 and high[1] > low[1] and high[1] < 2_000.0
        # 上游 BuildingHeight.TryMeasure 用的是 m_Bounds 的 y 跨度，m_Size.y 仅作参考。
        assert size[1] > 0 and all(math.isfinite(v) for v in size)
        total += 1
        centered += int(abs(low[0] + high[0]) < 0.02 and abs(low[2] + high[2]) < 0.02)
        sized += int(abs(size[0] - (high[0] - low[0])) < 0.05 and abs(size[2] - (high[2] - low[2])) < 0.05)
    assert total == 1_587
    assert centered >= total - 2  # 仅个别异形建筑偏离原点
    assert sized >= total - 2  # m_Size 即包围盒尺寸


@pytest.fixture(scope="module")
def building_result(save_game):
    from csmodernmap.cs2_offline.names import CustomNames
    from csmodernmap.cs2_offline.prefabs import PrefabCatalog

    return B.build(save_game, PrefabCatalog(save_game), CustomNames(save_game))


def test_fixture_buildings_are_valid_cmm_records(building_result):
    buildings = building_result.payload["buildings"]
    assert 3_000 < len(buildings) <= 3_551 + 327  # Building + Extension 实体的量级
    ids = [item["id"] for item in buildings]
    assert len(set(ids)) == len(ids) and ids == sorted(ids)
    by_id = {}
    for item in buildings:
        parsed = Building.from_dict(item)  # 每项都可被 CMM 模型构造
        assert isinstance(parsed.role, BuildingRole)
        assert (parsed.role is BuildingRole.OTHER) == (item["role"] == "OTHER")
        assert item["source_raw"] == item["name"] == item["icls"]
        assert item["name"] and item["geometry_source"] == "cs2:lot-fallback"
        assert item["category_id"].startswith("Assets.NAME[") and item["category_id"].endswith("]")
        assert item["category_name"] == "" and item["category_locale"] == ""
        assert item["display_name"]["source"] in {"custom", "empty"}
        assert (item["display_name"]["source"] == "custom") == bool(item["display_name"]["text"])
        assert item["growth_kind"] in {"zoned", "placed"}
        if item["growth_kind"] == "zoned":
            assert item["growth_use"] == item["role"].lower()
        else:
            assert item["growth_use"] == ""
        points = item["footprint"]["points"]
        assert len(points) == 4
        for point in points:
            assert -PLAYABLE_HALF <= point["x"] <= PLAYABLE_HALF
            assert -PLAYABLE_HALF <= point["z"] <= PLAYABLE_HALF
            assert point["x"] == round(point["x"], 3) and point["z"] == round(point["z"], 3)
        # 矩形足迹：对边等长、对角线相等
        edges = [math.dist((points[i]["x"], points[i]["z"]), (points[(i + 1) % 4]["x"], points[(i + 1) % 4]["z"]))
                 for i in range(4)]
        assert edges[0] == pytest.approx(edges[2], abs=2e-3) and edges[1] == pytest.approx(edges[3], abs=2e-3)
        # 对角线近似相等（个别大型子部件的回退地块有不到 0.5° 的倾斜）
        diagonal_a = math.dist((points[0]["x"], points[0]["z"]), (points[2]["x"], points[2]["z"]))
        diagonal_b = math.dist((points[1]["x"], points[1]["z"]), (points[3]["x"], points[3]["z"]))
        assert diagonal_a == pytest.approx(diagonal_b, rel=2e-2)
        assert min(edges) > 0
        if "height_m" in item:
            assert item["base_elevation_m"] is not None and item["height_m"] >= 0
            assert math.isfinite(item["height_m"]) and math.isfinite(item["base_elevation_m"])
            assert item["height_source"] == "cs2:render-bounds"
        else:
            # 无高度数据时省略 height_source（模型默认为空串），且不得只给 base_elevation_m。
            assert "base_elevation_m" not in item and item.get("height_source", "") in ("", None)
        assert item["station_id"] is None and item["build_index"] is None and item["area_id"] is None
        by_id[item["id"]] = item
    # 父子引用闭合：孩子的 parent_id 在父亲的 child_ids 里，反之亦然
    for item in buildings:
        if item["parent_id"] is not None:
            parent = by_id[item["parent_id"]]
            assert item["id"] in parent["child_ids"]
            assert item["parent_building_id"] == item["parent_id"]
            assert parent["parent_id"] != item["id"]
        for child_id in item["child_ids"]:
            assert by_id[child_id]["parent_id"] == item["id"]
        assert item["sub_building_id"] == (item["child_ids"][0] if item["child_ids"] else None)
    # 排除非物理辅助体后，其附着子对象不再有父节点（上游同样要求父节点已导出）。
    assert sum(1 for item in buildings if item["parent_id"] is not None) >= 250
    assert sum(1 for item in buildings if "height_m" in item) >= 0.95 * len(buildings)


def test_fixture_counters_and_issues(building_result):
    counters = building_result.counters
    buildings = building_result.payload["buildings"]
    assert counters["buildings"] == len(buildings)
    # 非物理的辅助体（如直升机坪空域体积，边界高 1000 m 且游戏中不可见）不作为建筑导出。
    assert counters["buildings_excluded_non_building"] == 129
    assert counters["buildings_excluded_no_geometry"] == 0  # 所有 BuildingData/ExtensionData 的地块 > 0
    assert counters["buildings_extension"] == 296  # 327 个 Extension 实体中有 31 个是非物理辅助体
    roles = counters["building_roles"]
    assert sum(roles.values()) == len(buildings)
    assert roles["RESIDENTIAL"] > 2_000 and set(roles) <= {role.value for role in BuildingRole}
    assert sum(counters["building_services"].values()) == len(buildings)
    assert sum(counters["building_sub_services"].values()) == len(buildings)
    custom = [b for b in buildings if b["display_name"]["source"] == "custom"]
    assert counters["buildings_custom_named"] == len(custom) == 11
    names = {b["id"]: b["display_name"]["text"] for b in custom}
    assert names[5409] == "信号山消防直升机总站"
    links = counters["building_links"]
    assert set(links) == {"attached", "installed_upgrade", "extension_entities", "upgrade_entities"}
    assert links["extension_entities"] == counters["buildings_extension"] == 296
    assert links["upgrade_entities"] == 49  # 65 个升级实体中有 16 个是非物理辅助体
    codes = {(item.severity, item.code) for item in building_result.issues._items}
    assert ("info", "BUILDING_NON_PHYSICAL_SKIPPED") in codes
    assert ("warn", "BUILDING_STRUCTURE_UNAVAILABLE") in codes
    assert ("warn", "BUILDING_CATEGORY_UNAVAILABLE") in codes
    assert ("info", "BUILDING_GAME_NAME_UNAVAILABLE") in codes
    assert not any(item.severity == "error" for item in building_result.issues._items)
    extension = building_result.extensions["buildings"]
    assert extension["height_sources"] == {"cs2:render-bounds": sum(1 for b in buildings if "height_m" in b)}
    assert extension["geometry_sources"] == {"cs2:lot-fallback": len(buildings)}
    assert "Fire & Rescue" in extension["service_prefab_keyword_roles"]
    assert extension["service_prefab_keyword_roles"]["Education & Research"] == "EDUCATION"


def test_fixture_known_prefabs_keep_prefab_bounds_height(building_result):
    by_name = {}
    for item in building_result.payload["buildings"]:
        by_name.setdefault(item["name"], item)
    assert by_name["CasioTower"]["height_m"] == pytest.approx(105.0, abs=0.01)
    assert by_name["FireHouse01"]["height_m"] == pytest.approx(21.36, abs=0.01)
    assert by_name["Landfill01"]["height_m"] == pytest.approx(13.83, abs=0.01)
    assert by_name["FireHouse01"]["role"] == "EMERGENCY" and by_name["FireHouse01"]["service"] == "FireDepartment"
    assert by_name["Landfill01"]["service"] == "Garbage"
    assert by_name["CasioTower"]["growth_kind"] == "zoned" and by_name["CasioTower"]["role"] == "COMMERCIAL"
