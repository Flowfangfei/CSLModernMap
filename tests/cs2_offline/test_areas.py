"""区域域测试：合成数据的分类/几何/分组规则 + 夹具（昭平 3.cok）上的端到端映射。

夹具缺失时相关测试自动跳过；绝不读取用户目录中的其它存档。
"""
from __future__ import annotations

from collections import Counter

import numpy as np
import pytest

from csmodernmap.cs2_offline.domains import areas as A
from csmodernmap.cs2_offline.issues import IssueCollector
from csmodernmap.cmm.model import District, FacilityGroup, MapDocument, SemanticLevel, ZoneKind

WORLD_HALF = 28672.0  # 57344 / 2：世界坐标范围（可玩区域 ±7168）
UPSTREAM_ZONE_KINDS = {"park", "industry", "campus", "airport", "ship", "cargo_harbor"}


def _square(cx: float, cy: float, half: float) -> np.ndarray:
    return np.array([[cx - half, cy - half], [cx + half, cy - half],
                     [cx + half, cy + half], [cx - half, cy + half]], dtype=np.float64)


def _entry(entry_id, owner, zone_kind="park", points=None, name="", **kwargs) -> A.AreaEntry:
    points = _square(0, 0, 10) if points is None else points
    return A.AreaEntry(id=entry_id, kind=A.KIND_PARK_ZONE, zone_kind=zone_kind, name=name,
                       name_source="asset" if name else "empty", source_raw=zone_kind,
                       owner_building_id=owner, position=(0.0, 0.0), points=points, **kwargs)


# ---------------------------------------------------------------------------
# 合成数据：分类规则（上游 ClassifyBuilding / ClassifyAreaKind）
# ---------------------------------------------------------------------------

def test_tokens_and_keyword_helpers_match_upstream():
    assert A.tokens("CargoHarbor01") == ["cargo", "harbor01"]
    assert A.tokens("Ore Area Placeholder - Stone") == ["ore", "area", "placeholder", "stone"]
    assert A.tokens("北京丽泽Park") == ["北京丽泽", "park"]
    assert A.tokens("") == []
    assert A.has_token("PocketPark02", "park")
    assert A.has_token("ParkingLot06", "park")  # token 前缀匹配（与上游一致）
    assert not A.has_token("Spark01", "park")  # 不是子串匹配
    assert A.is_industry_area_placeholder("Forestry Area Placeholder")
    assert not A.is_industry_area_placeholder("PlaceholderBuilding")
    assert A.transport_sub_service("AmoyMetro") == "PublicTransportMetro"
    assert A.transport_sub_service("CargoHarbor01") == "PublicTransportShip"
    assert A.transport_sub_service("Unknown") == ""
    assert A.extract_classification("Agriculture Area Placeholder - Cotton") == (
        "PlayerIndustry", "PlayerIndustryFarming")
    assert A.extract_classification("Ore Area Placeholder - Ore") == ("PlayerIndustry", "PlayerIndustryOre")
    assert A.extract_classification("IndustrialForestryHub01_L5") == ("PlayerIndustry", "PlayerIndustryForestry")
    assert A.extract_classification("SomethingElse") == ("PlayerIndustry", "")
    assert A.match_role_by_keywords("FireHouse01", "") == "EMERGENCY"
    # `public`/`transport` 分词后都不以 `publictransport` 开头：与上游一致落到 INFRASTRUCTURE
    assert A.match_role_by_keywords("", "PublicTransport") == "INFRASTRUCTURE"
    assert A.match_role_by_keywords("", "MetroLine") == "TRANSIT_STATION"


def test_classify_by_zone_uses_area_type_and_office_flag():
    assert A.classify_by_zone(None, 0) is None
    assert A.classify_by_zone(0, 0) is None  # AreaType.None
    assert A.classify_by_zone(1, 0) == ("RESIDENTIAL", "Residential", "")
    assert A.classify_by_zone(2, 0) == ("COMMERCIAL", "Commercial", "")
    assert A.classify_by_zone(3, 0) == ("INDUSTRIAL", "Industrial", "")
    assert A.classify_by_zone(3, 0x08) == ("OFFICE", "Office", "")


def test_classify_building_follows_upstream_order():
    nothing = lambda short: False  # noqa: E731
    # 分区优先：工业分区的工厂 → INDUSTRIAL（因此其子区域成为 industry 功能区）
    assert A.classify_building(prefab_name="IndustrialManufacturing01_L2_3x2", zone=(3, 0),
                               has_component=nothing, extract_property=False) == (
        "INDUSTRIAL", "Industrial", "")
    # 分区之后：组件路由
    assert A.classify_building(prefab_name="AmoyMetro", zone=None,
                               has_component=lambda s: s == "TransportStation",
                               extract_property=False) == ("TRANSIT_STATION", "PublicTransport", "PublicTransportMetro")
    assert A.classify_building(prefab_name="CentralCollege", zone=None,
                               has_component=lambda s: s == "School", extract_property=False) == (
        "EDUCATION", "Education", "")
    assert A.classify_building(prefab_name="PocketPark02", zone=None,
                               has_component=lambda s: s == "Park", extract_property=False) == (
        "PARK_SERVICE", "Beautification", "BeautificationParks")
    assert A.classify_building(prefab_name="Anything", zone=None,
                               has_component=lambda s: s == "LeisureProvider", extract_property=False) == (
        "LEISURE", "Beautification", "")
    # ExtractorProperty 与占位 prefab 先于 IndustrialProperty
    assert A.classify_building(prefab_name="Ore Area Placeholder - Coal", zone=None,
                               has_component=lambda s: s in ("ExtractorProperty", "IndustrialProperty"),
                               extract_property=True) == ("INDUSTRIAL", "PlayerIndustry", "PlayerIndustryOre")
    assert A.classify_building(prefab_name="Warehouse", zone=None,
                               has_component=lambda s: s == "IndustrialProperty", extract_property=False) == (
        "INDUSTRIAL", "Industrial", "")
    assert A.classify_building(prefab_name="FarmExtractor01", zone=None,
                               has_component=nothing, extract_property=False) == (
        "INDUSTRIAL", "PlayerIndustry", "PlayerIndustryFarming")
    # 关键字回退
    assert A.classify_building(prefab_name="WaterTower01", zone=None,
                               has_component=nothing, extract_property=False) == (
        "INFRASTRUCTURE", "Water", "")
    assert A.classify_building(prefab_name="AirportTerminal", zone=None,
                               has_component=nothing, extract_property=False) == (
        "AIRPORT", "PublicTransport", "PublicTransportPlane")
    assert A.classify_building(prefab_name="NoMatch", zone=None,
                               has_component=nothing, extract_property=False) == ("OTHER", "None", "")


def test_classify_area_kind_matrix():
    park = ("PARK_SERVICE", "Beautification", "BeautificationParks")
    base = dict(transport_station=None, cargo_station=False, classification=park, education_level=None)
    assert A.classify_area_kind(**base) == "park"
    assert A.classify_area_kind(**{**base, "classification": ("LEISURE", "Beautification", "")}) == "park"
    assert A.classify_area_kind(**{**base, "classification": ("INDUSTRIAL", "Fishing", "")}) == "industry"
    assert A.classify_area_kind(**{**base, "classification": ("OTHER", "PlayerIndustry", "")}) == "industry"
    # 教育：只有大学（EducationLevel 4）成为 campus，其它学校不产生功能区
    education = ("EDUCATION", "Education", "")
    assert A.classify_area_kind(**{**base, "classification": education, "education_level": 4}) == "campus"
    assert A.classify_area_kind(**{**base, "classification": education, "education_level": 2}) == ""
    assert A.classify_area_kind(**{**base, "classification": education, "education_level": None}) == ""
    # 机场 / 港口：TransportStation 的加油类型优先于分类
    assert A.classify_area_kind(**{**base, "transport_station": {"aircraft": 2, "watercraft": 0}}) == "airport"
    assert A.classify_area_kind(**{**base, "transport_station": {"aircraft": 0, "watercraft": 1}}) == "ship"
    assert A.classify_area_kind(**{**base, "transport_station": {"aircraft": 0, "watercraft": 1},
                                   "cargo_station": True}) == "cargo_harbor"
    plane = ("TRANSIT_STATION", "PublicTransport", "PublicTransportPlane")
    ship = ("TRANSIT_STATION", "PublicTransport", "PublicTransportShip")
    assert A.classify_area_kind(**{**base, "classification": plane}) == "airport"
    assert A.classify_area_kind(**{**base, "classification": ship}) == "ship"
    assert A.classify_area_kind(**{**base, "classification": ship, "cargo_station": True}) == "cargo_harbor"
    # 普通建筑不产生功能区
    for classification in (("RESIDENTIAL", "Residential", ""), ("COMMERCIAL", "Commercial", ""),
                           ("OFFICE", "Office", ""), ("OTHER", "None", ""),
                           ("TRANSIT_STATION", "PublicTransport", "PublicTransportMetro")):
        assert A.classify_area_kind(**{**base, "classification": classification}) == ""


# ---------------------------------------------------------------------------
# 合成数据：几何
# ---------------------------------------------------------------------------

def test_polygon_area_and_point_in_polygon():
    square = _square(100, -50, 10)
    assert A.polygon_area(square) == pytest.approx(400.0)
    assert A.polygon_area(np.zeros((0, 2))) == 0.0
    probe = np.array([[100, -50], [90, -50], [89.9, -50], [109.9, -40.1], [110.1, -60], [200, -50]])
    inside = A.points_in_polygon(probe, square)
    assert inside.tolist() == [True, True, False, True, False, False]
    # 凹多边形（L 形）：缺口内的点不算内部
    notch = np.array([[0, 0], [20, 0], [20, 10], [10, 10], [10, 20], [0, 20]], dtype=np.float64)
    assert A.points_in_polygon(np.array([[5, 5], [15, 15], [15, 5]]), notch).tolist() == [True, False, True]
    assert not A.points_in_polygon(np.array([[5, 5]]), np.zeros((0, 2))).any()


def test_grid_points_for_polygon_samples_cell_centres():
    square = _square(0, 0, 10)
    assert A.grid_points_for_polygon(square, 0) == []
    assert A.grid_points_for_polygon(square, -5) == []
    points = A.grid_points_for_polygon(square, 10)
    # 10 m 格距、原点对齐：格点中心 ±5 落在 [-10, 10]² 内
    assert sorted(points) == [[-5.0, -5.0], [-5.0, 5.0], [5.0, -5.0], [5.0, 5.0]]
    fine = A.grid_points_for_polygon(square, 2)
    assert len(fine) == 100
    assert all(abs(x % 2) == 1 and abs(y % 2) == 1 for x, y in fine)
    assert all(x * x + y * y <= 200 for x, y in A.grid_points_for_polygon(square, 1))


# ---------------------------------------------------------------------------
# 合成数据：设施分组（上游 AppendFacilityGroups / CollectFacilityBuildingIds）
# ---------------------------------------------------------------------------

def test_add_child_link_keeps_first_parent():
    children: dict[int, list[int]] = {}
    parents: dict[int, int] = {}
    assert A.add_child_link(children, parents, 1, 2)
    assert not A.add_child_link(children, parents, 3, 2)
    assert not A.add_child_link(children, parents, 4, 4)
    assert children == {1: [2]} and parents == {2: 1}


def test_build_facility_groups_groups_by_owner_and_picks_boundary_and_name():
    big = _square(0, 0, 30)
    small = _square(100, 100, 5)
    industry = _square(-200, 0, 8)
    entries = [
        _entry(11, 500, points=small),                 # 同一 owner 的第二个区域（id 更大）
        _entry(10, 500, points=big),                   # primary（id 最小）
        _entry(12, 500, points=_square(0, 0, 1), name="自定义公园"),  # 最小，但有名字
        _entry(20, 600, zone_kind="industry", points=industry),
        _entry(21, 700, zone_kind="campus", points=industry),
        A.AreaEntry(id=1, kind=A.KIND_DISTRICT, zone_kind="OTHER"),  # 行政区不参与分组
    ]
    context = A.BuildingContext(exported_ids={500, 502, 600, 900},
                             children_by_parent={500: [501, 502], 600: [601]},
                             positions={900: (0.0, 0.0), 901: (100.0, 100.0), 902: (500.0, 500.0)})
    groups = A.build_facility_groups(entries, context)
    assert [group["id"] for group in groups] == [
        "facility:building:500", "area:building:600", "facility:building:700"]
    park = groups[0]
    assert park["kind"] == "park" and park["semantic_level"] == SemanticLevel.FACILITY.value
    assert park["name"] == {"text": "自定义公园", "source": "asset"}
    assert park["boundary"]["points"] == [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]]
    assert park["source_zone_id"] == 10
    assert park["source_zone_ids"] == [10, 11, 12]
    # 成员：owner + 子树（501 不在导出集合）+ 落在任一边界内的导出建筑，排序去重
    assert park["member_building_ids"] == [500, 502, 900, 901]
    assert park["root_building_ids"] == [500]
    assert park["anchor"] == [0.0, 0, 0.0]
    assert groups[1]["id"].startswith("area:building:") and groups[1]["semantic_level"] == "AREA"
    assert groups[2]["kind"] == "university" and groups[2]["semantic_level"] == "FACILITY"
    assert groups[1]["root_building_ids"] == [600]
    assert groups[2]["root_building_ids"] == []  # 700 不在导出集合
    for group in groups:
        assert FacilityGroup.from_dict(group).id == group["id"]


def test_collect_facility_building_ids_walks_children_then_polygons():
    context = A.BuildingContext(exported_ids={1, 3, 4, 9},
                             children_by_parent={1: [2], 2: [3, 4]},
                             positions={9: (0.0, 0.0), 10: (50.0, 50.0)})
    boundaries = [_entry(1, 1, points=_square(0, 0, 10))]
    assert A.collect_facility_building_ids(1, boundaries, context) == [1, 3, 4, 9]


def test_context_from_building_payload_uses_ids_parents_and_footprints():
    buildings = [
        {"id": 7, "parent_id": None, "footprint": {"points": [[0, 0], [8, 0], [8, 8], [0, 8]]}},
        {"id": 8, "parent_id": 7, "footprint": {"points": [[10, 0], [18, 0], [18, 6], [10, 6]]}},
        {"id": -1, "parent_id": 7, "footprint": {"points": [[0, 0], [2, 0], [2, 2], [0, 2]]}},
    ]
    context = A.context_from_building_payload(buildings)
    assert context.source == "buildings_payload"
    assert context.exported_ids == {7, 8, -1}
    assert context.children_by_parent == {7: [8, -1]}
    assert context.parent_by_child == {8: 7, -1: 7}
    assert context.positions[8] == (14.0, 3.0)
    assert A.context_from_building_payload([]) is None


def test_district_to_dict_matches_upstream_shape():
    entry = A.AreaEntry(id=41, kind=A.KIND_PARK_ZONE, zone_kind="cargo_harbor", name="港口",
                        name_source="asset", source_raw="cargo_harbor", owner_building_id=317,
                        position=(1.23456, -7.5), points=_square(0, 0, 4))
    data = A.district_to_dict(entry)
    assert list(data) == ["id", "name", "kind", "zone_kind", "source_raw", "grid_points", "grid_cell",
                          "boundary", "position", "owner_building_id"]
    assert data["id"] == 41 and data["kind"] == "PARK_ZONE"
    assert data["zone_kind"] == "CARGO_HARBOR" and data["source_raw"] == "cargo_harbor"
    assert data["grid_points"] == [] and data["grid_cell"] == 0.0  # 上游 CS2 恒为空
    assert data["position"] == [1.235, -7.5]
    assert len(data["boundary"]["points"]) == 4
    district = District.from_dict(data)
    assert district.zone_kind is ZoneKind.CARGO_HARBOR and not district.is_background
    district_dict = A.district_to_dict(
        A.AreaEntry(id=7, kind=A.KIND_DISTRICT, zone_kind="OTHER", points=_square(0, 0, 4)), grid_cell=2.0)
    assert district_dict["owner_building_id"] is None
    assert district_dict["name"] == {"text": "", "source": "empty"}
    assert district_dict["zone_kind"] == "OTHER" and district_dict["source_raw"] == ""
    assert len(district_dict["grid_points"]) == 16 and district_dict["grid_cell"] == 2.0
    assert not District.from_dict(district_dict).is_background  # id != 0


# ---------------------------------------------------------------------------
# 合成数据：收集流程（上游 AppendAreas / CollectDistricts）用假视图驱动
# ---------------------------------------------------------------------------

class _FakeView:
    """_AreaCollector 只用到这几个视图方法。"""

    def __init__(self, areas, buildings, kinds, components=None):
        self.areas = areas      # 区域实体 → {group, points|None, owner}
        self.buildings = buildings
        self.kinds = kinds      # owner → (zone_kind, prefab_name)
        self.components = components or {}

    def archetype_indices(self, *components, optional=False):
        if "Game.Areas.LeisureDistrict" in components:
            return ["leisure"]
        if "Game.Areas.District" in components:
            return ["district"]
        return []

    def entities_of(self, indices):
        return sorted(e for e, info in self.areas.items() if info.get("group") in indices)

    def has(self, entity, component):
        return component in self.components.get(entity, ())

    def node_points(self, area):
        return self.areas[area].get("points")

    def building_query_entities(self):
        return list(self.buildings)

    def iter_links(self, required, component, dtype, field_name):
        return [(area, info["owner"]) for area, info in sorted(self.areas.items())
                if info.get("owner") is not None]

    def area_kind(self, owner):
        return self.kinds[owner]


class _Names:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, entity):
        return self.mapping.get(entity, "")


SUB_AREA = "Game.Areas.SubArea"
GEOMETRY = "Game.Areas.Geometry"


def test_collector_districts_leisure_and_building_areas():
    areas = {
        100: {"group": "leisure", "points": _square(0, 0, 5)},                # 公园区 → PARK_ZONE/park
        101: {"group": "leisure", "points": None},                            # 没有 Node → 缺失
        102: {"group": "leisure", "points": np.array([[0, 0], [1, 1]])},      # 节点不足 → 缺失
        200: {"group": "district", "points": _square(0, 0, 5)},               # 行政区
        201: {"group": "district", "points": _square(0, 0, 5)},               # 没有 Geometry → 缺失
        300: {"owner": 1, "points": _square(20, 0, 5)},                       # 建筑 1（公园）的子区域
        301: {"owner": 2, "points": _square(40, 0, 5)},                       # 建筑 2（住宅）→ 不导出
        302: {"owner": 3, "points": None},                                    # 建筑 3（工业）缺节点
    }
    components = {1: {SUB_AREA}, 2: {SUB_AREA}, 3: {SUB_AREA}, 100: {GEOMETRY}, 101: {GEOMETRY},
                  102: {GEOMETRY}, 200: {GEOMETRY}, 300: {GEOMETRY}, 302: {GEOMETRY}}
    kinds = {1: ("park", "PocketPark02"), 2: ("", "House"), 3: ("industry", "Factory")}
    view = _FakeView(areas, buildings=[1, 2, 3, 4], kinds=kinds, components=components)
    context = A.BuildingContext(exported_ids={1}, children_by_parent={1: [4]}, positions={})
    collector = A._AreaCollector(view, context, _Names({100: "滨海公园"}), IssueCollector())

    counters = collector.run()
    assert counters == {
        "districts": 1, "park_zones": 2, "areas_total": 3, "area_owners": 1, "area_nodes": 12,
        "area_kinds": {"park": 1}, "areas_missing_geometry": 1, "areas_missing_nodes": 3,
        "area_duplicate_refs": 0,
    }
    assert [(e.id, e.kind, e.zone_kind, e.source_raw, e.owner_building_id) for e in collector.entries] == [
        (101, "PARK_ZONE", "park", "park", None),
        (201, "DISTRICT", "OTHER", "", None),
        (301, "PARK_ZONE", "park", "park", 1),
    ]
    assert collector.entries[0].name == "滨海公园" and collector.entries[0].name_source == "custom"
    assert collector.entries[1].name == "" and collector.entries[1].name_source == "empty"
    assert collector.entries[2].name == "PocketPark02" and collector.entries[2].name_source == "asset"
    assert collector.entries[2].position == (20.0, 0.0)
    # 名称只在几何检查通过后解析：被跳过的区域不计入回退计数（与上游一致）
    assert dict(collector.game_name_unavailable) == {"district": 1, "park_zone": 1}
    # 建筑 4 没有 SubArea；即使它的 owner 分类能产生功能区也跳过
    assert all(e.owner_building_id != 4 for e in collector.entries)


def test_collector_walks_up_to_root_owner_and_counts_duplicates():
    # 区域 10 既是公园区（先被 CollectDistricts 收集）又被建筑 12 的 SubArea 引用 → 重复引用
    areas = {
        10: {"group": "leisure", "owner": 12, "points": _square(0, 0, 5)},
        11: {"owner": 13, "points": _square(30, 0, 5)},
    }
    components = {11: {SUB_AREA}, 12: {SUB_AREA}, 13: {SUB_AREA}, 10: {GEOMETRY}, 11: {GEOMETRY}}
    kinds = {11: ("campus", "NL_University01"), 13: ("airport", "Terminal")}
    view = _FakeView(areas, buildings=[11, 12, 13], kinds=kinds, components=components)
    # 12 的父链接指向 11：分类取根 owner 11（campus），owner_building_id 也是 11
    context = A.BuildingContext(exported_ids={11, 13}, children_by_parent={11: [12]}, positions={})
    collector = A._AreaCollector(view, context, None, IssueCollector())
    counters = collector.run()
    # 去重发生在分类之后：区域 10 在建筑循环中被再次引用；11 的子区域只有已被收集的区域 10
    assert counters["area_duplicate_refs"] == 1
    assert counters["park_zones"] == 2 and counters["area_kinds"] == {"airport": 1}
    assert [(e.id, e.zone_kind, e.source_raw, e.owner_building_id) for e in collector.entries] == [
        (11, "park", "park", None), (12, "airport", "airport", 13)]
    assert counters["area_owners"] == 1 and counters["areas_total"] == 2


def test_collector_counts_game_name_fallbacks_per_kind():
    areas = {5: {"group": "district", "points": _square(0, 0, 5)},
             6: {"group": "district", "points": _square(0, 0, 5)},
             7: {"owner": 1, "points": _square(0, 0, 5)}}
    view = _FakeView(areas, buildings=[1], kinds={1: ("park", "Park")},
                     components={1: {SUB_AREA}, 5: {GEOMETRY}, 6: {GEOMETRY}, 7: {GEOMETRY}})
    collector = A._AreaCollector(view, A.BuildingContext(set(), {}, {}), None, IssueCollector())
    collector.run()
    assert dict(collector.game_name_unavailable) == {"district": 2, "park_zone": 1}
    # 自定义名存在时不计入回退，且区名 source 为 custom、设施名 source 为 game（与上游一致）
    named = A._AreaCollector(view, A.BuildingContext(set(), {}, {}), _Names({5: "老城区", 1: "我的公园"}),
                             IssueCollector())
    named.run()
    assert dict(named.game_name_unavailable) == {"district": 1}
    by_id = {e.id: e for e in named.entries}
    assert (by_id[6].name, by_id[6].name_source) == ("老城区", "custom")
    assert (by_id[8].name, by_id[8].name_source) == ("我的公园", "game")
    assert (by_id[7].name, by_id[7].name_source) == ("", "empty")


# ---------------------------------------------------------------------------
# 夹具：昭平 3.cok
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def areas_result(save_game):
    from csmodernmap.cs2_offline.names import CustomNames
    from csmodernmap.cs2_offline.prefabs import PrefabCatalog

    return A.build(save_game, PrefabCatalog(save_game), CustomNames(save_game), {})


def test_fixture_counts_and_shape(areas_result):
    result = areas_result
    districts = result.payload["districts"]
    groups = result.payload["derived"]["facility_groups"]
    counters = result.counters
    assert set(counters) >= {"districts", "park_zones", "facility_groups", "areas_total", "area_owners",
                             "area_nodes", "area_kinds", "areas_missing_geometry", "areas_missing_nodes",
                             "area_duplicate_refs"}
    assert "district_cell" not in counters and "park_cell" not in counters  # 上游 CS2 不输出
    # 本存档没有行政区（Game.Areas.District 无实体）与公园区（无 LeisureDistrict 组件）
    assert counters["districts"] == 0
    assert 2000 < counters["park_zones"] <= 26427
    assert counters["areas_total"] == len(districts) == counters["park_zones"]
    assert counters["facility_groups"] == len(groups) == counters["area_owners"]
    assert sum(counters["area_kinds"].values()) == counters["area_owners"]
    assert counters["area_nodes"] == sum(len(d["boundary"]["points"]) for d in districts)
    assert counters["areas_missing_geometry"] == 0 and counters["areas_missing_nodes"] == 0
    assert counters["area_duplicate_refs"] == 0
    assert set(counters["area_kinds"]) <= UPSTREAM_ZONE_KINDS
    assert result.extensions["areas"]["building_context"] == "save"
    assert result.name == "areas"


def test_fixture_districts_are_valid_cmm(areas_result):
    districts = areas_result.payload["districts"]
    ids = [d["id"] for d in districts]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    for data in districts:
        assert data["kind"] == "PARK_ZONE"
        assert data["source_raw"] in UPSTREAM_ZONE_KINDS
        assert data["zone_kind"] == A.ZONE_KIND_VALUES[data["source_raw"]]
        assert data["grid_points"] == [] and data["grid_cell"] == 0
        assert data["owner_building_id"] is not None and data["owner_building_id"] >= 0
        assert data["name"]["source"] in ("asset", "game", "empty")
        assert data["name"]["source"] != "asset" or data["name"]["text"]
        district = District.from_dict(data)
        assert isinstance(district.zone_kind, ZoneKind) and district.zone_kind is not ZoneKind.OTHER
        assert not district.is_background
        points = np.array(data["boundary"]["points"], dtype=np.float64)
        assert len(points) >= 3 and np.isfinite(points).all()
        assert (np.abs(points) <= WORLD_HALF).all()
        assert np.isfinite(district.position.x) and abs(district.position.x) <= WORLD_HALF


def test_fixture_facility_groups_are_valid_cmm(areas_result):
    districts = areas_result.payload["districts"]
    district_ids = {d["id"]: d for d in districts}
    groups = areas_result.payload["derived"]["facility_groups"]
    assert len({g["id"] for g in groups}) == len(groups)
    for group in groups:
        zone_kind = district_ids[group["source_zone_id"]]["source_raw"]
        prefix = "area:building:" if zone_kind == "industry" else "facility:building:"
        assert group["id"] == prefix + str(district_ids[group["source_zone_id"]]["owner_building_id"])
        assert group["semantic_level"] == ("AREA" if zone_kind == "industry" else "FACILITY")
        assert group["kind"] == ("university" if zone_kind == "campus" else zone_kind)
        assert group["source_zone_ids"] == sorted(group["source_zone_ids"])
        assert group["source_zone_id"] in group["source_zone_ids"]
        assert all(district_ids[z]["owner_building_id"] == district_ids[group["source_zone_id"]]["owner_building_id"]
                   for z in group["source_zone_ids"])
        members = group["member_building_ids"]
        assert members == sorted(set(members))
        assert group["root_building_ids"] in ([], [district_ids[group["source_zone_id"]]["owner_building_id"]])
        assert group["parent_group_id"] == ""
        assert group["anchor"][1] == 0
        facility = FacilityGroup.from_dict(group)
        assert isinstance(facility.semantic_level, SemanticLevel)
        assert len(facility.boundary.points) >= 3
        assert facility.source_zone_ids == group["source_zone_ids"]
    kinds = Counter(g["kind"] for g in groups)
    assert kinds["park"] > 0 and kinds["industry"] > 0


def test_fixture_issues_are_aggregated(areas_result):
    items = areas_result.issues.to_list()
    assert not [item for item in items if item["severity"] == "error"]
    names = [item for item in items if item["code"] == A.ISSUE_GAME_NAME]
    assert len(names) == 1 and names[0]["severity"] == "warn"
    assert f"{areas_result.counters['park_zones']} 个功能区" in names[0]["message"]
    # 没有缺失几何/节点时不应有 CS2_AREA_GEOMETRY_PARTIAL
    assert not [item for item in items if item["code"] == A.ISSUE_PARTIAL]


def _grid(rows: int, cols: int) -> dict:
    from csmodernmap.cmm.model import Grid, Vec2
    return Grid(rows=rows, cols=cols, origin=Vec2(-7, -7), cell=3.5,
                _values=np.zeros((rows, cols), dtype=np.float32)).to_dict()


def test_fixture_payload_validates_as_minimal_document(areas_result):
    from csmodernmap.cs2_offline.document import empty_traffic_snapshot, map_tile_grid
    result = areas_result
    derived = {"facility_groups": result.payload["derived"]["facility_groups"],
               "stations": [], "pois": [], "labels": [], "water_bodies": [], "params": {}}
    city = {
        "schema_version": "cmm1.1",
        "metadata": {"origin": {"game": "cs2", "exporter": "cs2-offline-import"},
                     "exported_at": "2026-01-01T00:00:00+08:00", "counters": dict(result.counters),
                     "anonymized": False, "crs": "world-meters-y-up; rows=north", "source_path": ""},
        "sea_level": 0.0,
        "terrain": {"height": _grid(4, 4), "water_depth": _grid(4, 4), "origin": {"x": -7, "z": -7},
                    "cell": 3.5, "rows": 4, "cols": 4, "source_subsampled": 1},
        "nodes": [], "networks": [], "buildings": [], "districts": result.payload["districts"],
        "stops": [], "transit_lines": [], "routes": [], "derived": derived,
        "forests": [], "procedural_objects": [],
        "traffic": empty_traffic_snapshot("昭平", "2026-01-01T00:00:00+08:00"),
        "issues": result.issues.to_list(),
        "extensions": {"map_tile_grid": map_tile_grid(), "cs2": {**result.extensions}},
    }
    document = MapDocument.from_dict(city)
    found = document.validate()
    errors = [f"{issue.code}: {issue.message}" for issue in found if issue.severity == "error"]
    assert errors == []
    assert len(document.districts) == result.counters["areas_total"]
    assert len(document.derived.facility_groups) == result.counters["facility_groups"]
    assert all(not d.is_background for d in document.districts)
    assert all(d.zone_kind is not ZoneKind.OTHER for d in document.park_zones)


def test_fixture_grid_extension_is_opt_in(save_game, areas_result):
    from csmodernmap.cs2_offline.names import CustomNames
    from csmodernmap.cs2_offline.prefabs import PrefabCatalog
    from csmodernmap.cs2_offline.savegame import ComponentType

    catalog = PrefabCatalog(save_game)
    view = A._SaveView(save_game, catalog)
    assert view.archetype_indices("Game.Areas.District") == []          # 行政区无实体
    assert view.archetype_indices("Game.Areas.LeisureDistrict", optional=True) == []
    area_archetypes = view.archetype_indices(A.C_AREA)
    assert sum(save_game.archetypes[i].entity_count for i in area_archetypes) == 26427
    # 自行解码的 Node 缓冲区：长度表与负载一致，坐标在世界范围内
    block = view.block(area_archetypes[0], A.C_NODE)
    assert isinstance(block.type, ComponentType) and block.element_size == 16
    lengths = block.lengths
    assert sum(lengths) * 16 == len(block.data) and len(lengths) == save_game.archetypes[area_archetypes[0]].entity_count
    first = save_game.archetypes[area_archetypes[0]]
    sampled = view.node_points(first.entity_start)
    assert sampled is not None and len(sampled) == lengths[0]
    assert (np.abs(sampled) <= WORLD_HALF).all()
    # 离线扩展：给定格距时生成格点并写入 district_cell / park_cell
    result = A.build(save_game, catalog, CustomNames(save_game), {"area_grid_cell": 64.0})
    assert result.counters["park_cell"] == result.counters["district_cell"] == 64.0
    with_points = [d for d in result.payload["districts"] if d["grid_points"]]
    assert with_points
    for data in with_points:
        assert data["grid_cell"] == 64.0
        assert all(abs(x % 64) == 32 for x, _ in data["grid_points"])
        assert len(data["grid_points"]) < len(data["boundary"]["points"]) * 500
    assert result.counters["park_zones"] == areas_result.counters["park_zones"]
