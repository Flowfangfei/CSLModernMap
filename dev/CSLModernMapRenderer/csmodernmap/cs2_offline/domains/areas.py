"""区域数据域：行政区、功能区（PARK_ZONE）与设施分组。

逐行复刻上游 ``codemod/CS2/Systems/MapExportUISystem.Areas.cs`` 及其调用的
``MapExportUISystem.Buildings.cs`` / ``Structures.cs`` 辅助函数
（``ClassifyBuilding``、``ClassifyAreaKind``、``TryGetLotSize``、``AddChildLink`` 等）。

与上游的离线差异（均由存档不保存运行时数据导致，见 :mod:`.areas_layouts`）：

* ``Game.Areas.Geometry`` 不存盘：``position`` 取多边形节点包围盒中心近似。
* ``Game.Areas.SubArea`` 缓冲区不存盘：按 ``Game.Serialization.SubAreaSystem`` 的规则，
  用区域实体的 ``Game.Common.Owner`` 反向重建（owner 的原型含 ``SubArea`` 才成立）。
* ``Game.Objects.SubObject`` / ``Game.Buildings.InstalledUpgrade`` 不存盘：子对象关系统一由
  子实体的 ``Owner`` 重建；建筑的多部件（负数 id）不在本域回退上下文中产生。
* 游戏自动生成的名称不随存档保存：功能区名回退为 prefab 名（source="asset"），行政区名为空
  （source="empty"），各自只记录一条带计数的 ``AREA_GAME_NAME_UNAVAILABLE``。
* ``Game.Prefabs.ServiceData`` 不存档：关键字分类只用 prefab 名。
* ``Game.Areas.Node`` 缓冲区由本域自行解码：核心层 ``_decode_buffer`` 对滤波缓冲区按实体分别逆变换
  （且 ``offsets`` 含长度表偏移），用夹具验证只有对整个元素负载做一次步长 16 的逆变换才能得到
  世界范围内的坐标。
* 性能：核心层 ``archetype_blocks`` 会解码一个原型的全部组件块；本域沿块链跳读，只解码用到的
  组件（复用核心的块解码器；若存在公开的 ``SaveGameData.archetype_block`` 则优先使用）。

``build(save, catalog, names, options)`` 返回 ``DomainResult``：``payload["districts"]`` 与
``payload["derived"]["facility_groups"]``，``counters`` 与上游同名。``options`` 可选键：

* ``buildings``：建筑域输出的 CMM ``Building`` dict 列表；提供时用它重建上游的
  ``m_ExportedBuildingIds`` / ``m_ExportedBuildingChildren`` / ``m_ExportedBuildingPositions``
  （与建筑域完全一致，含多部件负数 id）；缺省时由存档按上游规则自行推导。
* ``area_grid_cell``：离线扩展。上游 CS2 导出恒为 ``grid_points: []``、``grid_cell: 0``
  （CS1 的 ``CmmMapper`` 才生成格点）；给定正数（米）时按该格距在多边形内采样格点，并写入
  ``district_cell`` / ``park_cell`` 计数。
"""
from __future__ import annotations

import struct
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

import numpy as np

from . import areas_layouts as L
from .. import CorruptSaveData
from ..binary import Reader
from ..issues import DomainResult, IssueCollector
from ..savegame import FILTER_STRIDES, FLAG_EMPTY, ComponentBlock, ComponentType, unfilter

DOMAIN = "areas"

KIND_DISTRICT = "DISTRICT"
KIND_PARK_ZONE = "PARK_ZONE"

#: 上游写入的小写 ``zone_kind`` 原值 → CMM ``ZoneKind`` 枚举值（模型按大小写无关映射）。
ZONE_KIND_VALUES = {
    "park": "PARK", "industry": "INDUSTRY", "campus": "CAMPUS", "airport": "AIRPORT",
    "ship": "SHIP", "cargo_harbor": "CARGO_HARBOR", "OTHER": "OTHER",
}

ISSUE_PARTIAL = "CS2_AREA_GEOMETRY_PARTIAL"
ISSUE_GAME_NAME = "AREA_GAME_NAME_UNAVAILABLE"
ISSUE_POSITION = "AREA_POSITION_APPROXIMATED"

# 组件名
C_AREA = "Game.Areas.Area"
C_GEOMETRY = "Game.Areas.Geometry"
C_NODE = "Game.Areas.Node"
C_DISTRICT = "Game.Areas.District"
C_LEISURE = "Game.Areas.LeisureDistrict"
C_SUB_AREA = "Game.Areas.SubArea"
C_OWNER = "Game.Common.Owner"
C_PREFAB_REF = "Game.Prefabs.PrefabRef"
C_TRANSFORM = "Game.Objects.Transform"
C_ATTACHED = "Game.Objects.Attached"
C_TRAFFIC_SPAWNER = "Game.Buildings.TrafficSpawner"
C_TEMP = "Game.Tools.Temp"
C_DELETED = "Game.Common.Deleted"
C_BUILDING = "Game.Buildings.Building"
C_EXTENSION = "Game.Buildings.Extension"
C_SERVICE_UPGRADE = "Game.Buildings.ServiceUpgrade"
C_TRANSPORT_STATION = "Game.Buildings.TransportStation"
C_CARGO_STATION = "Game.Buildings.CargoTransportStation"
C_EXTRACTOR_PROPERTY = "Game.Buildings.ExtractorProperty"
P_BUILDING_DATA = "Game.Prefabs.BuildingData"
P_BUILDING_EXTENSION_DATA = "Game.Prefabs.BuildingExtensionData"
P_OBJECT_GEOMETRY_DATA = "Game.Prefabs.ObjectGeometryData"
P_SPAWNABLE_BUILDING_DATA = "Game.Prefabs.SpawnableBuildingData"
P_ZONE_DATA = "Game.Prefabs.ZoneData"
P_SCHOOL_DATA = "Game.Prefabs.SchoolData"

#: 上游 ``m_BuildingQuery``：All{Transform, PrefabRef}，Any{…}，None{Temp, Deleted}。
BUILDING_QUERY_ANY = (C_BUILDING, C_EXTENSION, C_SERVICE_UPGRADE)
BUILDING_QUERY_NONE = (C_TEMP, C_DELETED)

_B = "Game.Buildings."
#: 上游 ``ClassifyBuilding`` 的组件路由（在 ExtractorProperty 判定之前，顺序即判定顺序）。
_COMPONENT_ROUTES: tuple[tuple[tuple[str, ...], tuple[str, str, str]], ...] = (
    ((_B + "TransportStation", _B + "CargoTransportStation", _B + "TransportDepot"), "TRANSIT_STATION"),
    ((_B + "Hospital", _B + "DeathcareFacility", _B + "WelfareOffice"), ("HEALTHCARE", "HealthCare", "")),
    ((_B + "School", _B + "ResearchFacility"), ("EDUCATION", "Education", "")),
    ((_B + "FireStation", _B + "FirewatchTower", _B + "DisasterFacility", _B + "EmergencyShelter"),
     ("EMERGENCY", "FireDepartment", "")),
    ((_B + "PoliceStation", _B + "Prison"), ("EMERGENCY", "PoliceDepartment", "")),
    ((_B + "Park", _B + "ParkMaintenance"), ("PARK_SERVICE", "Beautification", "BeautificationParks")),
    ((_B + "LeisureProvider",), ("LEISURE", "Beautification", "")),
    ((_B + "Transformer", _B + "ElectricityProducer", _B + "Battery"), ("INFRASTRUCTURE", "Electricity", "")),
    ((_B + "WaterPumpingStation", _B + "WaterTower", _B + "WastewaterTreatmentPlant", _B + "SewageOutlet"),
     ("INFRASTRUCTURE", "Water", "")),
    ((_B + "GarbageFacility",), ("INFRASTRUCTURE", "Garbage", "")),
    ((_B + "PostFacility", _B + "TelecomFacility", _B + "MaintenanceDepot", _B + "AdminBuilding",
      _B + "CarParkingFacility", _B + "BicycleParkingFacility"), ("INFRASTRUCTURE", "None", "")),
    ((_B + "ResidentialProperty",), ("RESIDENTIAL", "Residential", "")),
    ((_B + "CommercialProperty",), ("COMMERCIAL", "Commercial", "")),
    ((_B + "OfficeProperty",), ("OFFICE", "Office", "")),
)
_INDUSTRY_PROPERTY = (_B + "IndustrialProperty", _B + "StorageProperty")

#: 上游 ``TransportSubServiceTerms``
TRANSPORT_SUB_SERVICE_TERMS = (
    ("metro", "PublicTransportMetro"), ("subway", "PublicTransportMetro"),
    ("monorail", "PublicTransportMonorail"), ("tram", "PublicTransportTram"),
    ("trolley", "PublicTransportTrolleybus"), ("cable", "PublicTransportCableCar"),
    ("train", "PublicTransportTrain"), ("rail", "PublicTransportTrain"),
    ("bus", "PublicTransportBus"), ("taxi", "PublicTransportTaxi"),
    ("harbor", "PublicTransportShip"), ("harbour", "PublicTransportShip"),
    ("ship", "PublicTransportShip"), ("ferry", "PublicTransportShip"),
    ("airport", "PublicTransportPlane"), ("plane", "PublicTransportPlane"),
    ("post", "PublicTransportPost"), ("mail", "PublicTransportPost"),
)

#: 上游 ``RoleTerms``
ROLE_TERMS = (
    ("AIRPORT", ("airport", "airplane", "blimp")),
    ("TRANSIT_STATION", ("publictransport", "station", "metro", "train", "tram", "monorail")),
    ("EDUCATION", ("school", "university", "education")),
    ("HEALTHCARE", ("hospital", "healthcare", "clinic", "cemetery")),
    ("EMERGENCY", ("police", "fire", "emergency")),
    ("PARK_SERVICE", ("park", "zoo", "amusement")),
    ("RESIDENTIAL", ("residential", "house", "apartment")),
    ("COMMERCIAL", ("commercial", "shop")),
    ("INDUSTRIAL", ("industrial", "industry", "factory", "warehouse")),
    ("OFFICE", ("office",)),
    ("INFRASTRUCTURE", ("power", "water", "sewage", "sewer", "garbage", "transport", "wastewater")),
    ("LEISURE", ("leisure", "stadium")),
)


# ---------------------------------------------------------------------------
# 纯函数：上游 static 辅助函数的逐行复刻
# ---------------------------------------------------------------------------

def tokens(name: str) -> list[str]:
    """上游 ``Tokens``：非字母数字分隔，大写字母前切分，转小写。"""
    result: list[str] = []
    current: list[str] = []
    for ch in name or "":
        if not ch.isalnum():
            if current:
                result.append("".join(current))
                current = []
            continue
        if ch.isupper() and current:
            result.append("".join(current))
            current = []
        current.append(ch.lower())
    if current:
        result.append("".join(current))
    return result


def has_token(name: str, term: str) -> bool:
    """上游 ``HasToken``：任一 token 以 ``term`` 开头。"""
    return any(token.startswith(term) for token in tokens(name))


def classify_by_zone(area_type: int | None, zone_flags: int) -> tuple[str, str, str] | None:
    """上游 ``ClassifyByZone``：无分区或非住宅/商业/工业时返回 None。"""
    if area_type == L.ZONE_AREA_RESIDENTIAL:
        return ("RESIDENTIAL", "Residential", "")
    if area_type == L.ZONE_AREA_COMMERCIAL:
        return ("COMMERCIAL", "Commercial", "")
    if area_type == L.ZONE_AREA_INDUSTRIAL:
        if zone_flags & L.ZONE_FLAG_OFFICE:
            return ("OFFICE", "Office", "")
        return ("INDUSTRIAL", "Industrial", "")
    return None


def transport_sub_service(prefab_name: str) -> str:
    for term, sub in TRANSPORT_SUB_SERVICE_TERMS:
        if has_token(prefab_name, term):
            return sub
    return ""


def extract_classification(prefab_name: str) -> tuple[str, str]:
    """上游 ``ExtractClassification``：按 token 前缀判定玩家工业分支。"""
    groups = (
        (("fish", "aquacultur"), ("Fishing", "")),
        (("farm", "agricultur", "greenhouse", "livestock", "crop", "grain", "vegetable", "cotton"),
         ("PlayerIndustry", "PlayerIndustryFarming")),
        (("forest", "timber", "logging"), ("PlayerIndustry", "PlayerIndustryForestry")),
        (("ore", "mine", "mining", "coal", "stone"), ("PlayerIndustry", "PlayerIndustryOre")),
        (("oil", "petrol", "drill", "pump"), ("PlayerIndustry", "PlayerIndustryOil")),
    )
    for token in tokens(prefab_name):
        for terms, result in groups:
            if any(token.startswith(term) for term in terms):
                return result
    return ("PlayerIndustry", "")


def is_industry_area_placeholder(prefab_name: str) -> bool:
    return has_token(prefab_name, "placeholder") and has_token(prefab_name, "area")


def match_role_by_keywords(prefab_name: str, service_data_raw: str) -> str | None:
    for role, terms in ROLE_TERMS:
        for term in terms:
            if has_token(prefab_name, term) or has_token(service_data_raw, term):
                return role
    return None


def role_to_fields(role: str, prefab_name: str) -> tuple[str, str, str]:
    """上游 ``RoleToFields``。"""
    table = {
        "AIRPORT": ("AIRPORT", "PublicTransport", "PublicTransportPlane"),
        "TRANSIT_STATION": ("TRANSIT_STATION", "PublicTransport", transport_sub_service(prefab_name)),
        "EDUCATION": ("EDUCATION", "Education", ""),
        "HEALTHCARE": ("HEALTHCARE", "HealthCare", ""),
        "EMERGENCY": (("EMERGENCY", "PoliceDepartment", "") if has_token(prefab_name, "police")
                      else ("EMERGENCY", "FireDepartment", "")),
        "PARK_SERVICE": ("PARK_SERVICE", "Beautification", "BeautificationParks"),
        "RESIDENTIAL": ("RESIDENTIAL", "Residential", ""),
        "COMMERCIAL": ("COMMERCIAL", "Commercial", ""),
        "INDUSTRIAL": ("INDUSTRIAL", "Industrial", ""),
        "OFFICE": ("OFFICE", "Office", ""),
        "LEISURE": ("LEISURE", "Beautification", ""),
    }
    if role in table:
        return table[role]
    if has_token(prefab_name, "power"):
        return ("INFRASTRUCTURE", "Electricity", "")
    if any(has_token(prefab_name, term) for term in ("water", "wastewater", "sewage", "sewer")):
        return ("INFRASTRUCTURE", "Water", "")
    if has_token(prefab_name, "garbage"):
        return ("INFRASTRUCTURE", "Garbage", "")
    return ("INFRASTRUCTURE", "None", "")


def classify_building(*, prefab_name: str, zone: tuple[int | None, int] | None,
                      has_component: Callable[[str], bool], extract_property: bool,
                      service_data_raw: str = "") -> tuple[str, str, str]:
    """上游 ``ClassifyBuilding(entity, prefab, prefabName, serviceDataRaw)`` → (Role, Service, SubService)。

    ``has_component(short_name)`` 判断实体是否含 ``Game.Buildings.<short_name>`` 组件；
    ``zone`` 为 ``ReadZone`` 的结果 ``(m_AreaType, m_ZoneFlags)`` 或 None。
    """
    if zone is not None:
        by_zone = classify_by_zone(zone[0], zone[1])
        if by_zone is not None:
            return by_zone
    for components, result in _COMPONENT_ROUTES:
        if any(has_component(component.rsplit(".", 1)[-1]) for component in components):
            if result == "TRANSIT_STATION":
                return ("TRANSIT_STATION", "PublicTransport", transport_sub_service(prefab_name))
            return result
    if extract_property or is_industry_area_placeholder(prefab_name):
        return ("INDUSTRIAL",) + extract_classification(prefab_name)
    if any(has_component(component.rsplit(".", 1)[-1]) for component in _INDUSTRY_PROPERTY):
        return ("INDUSTRIAL", "Industrial", "")
    if has_token(prefab_name, "extractor"):
        return ("INDUSTRIAL",) + extract_classification(prefab_name)
    keyword_role = match_role_by_keywords(prefab_name, service_data_raw)
    if keyword_role is not None:
        return role_to_fields(keyword_role, prefab_name)
    return ("OTHER", "None", "")


def classify_area_kind(*, transport_station: dict[str, int] | None, cargo_station: bool,
                       classification: tuple[str, str, str], education_level: int | None) -> str:
    """上游 ``ClassifyAreaKind``：返回功能区类型（空串表示该建筑不产生功能区）。

    ``transport_station`` 为 ``{"aircraft": EnergyTypes, "watercraft": EnergyTypes}`` 或 None；
    ``education_level`` 为根建筑 prefab 的 ``SchoolData.m_EducationLevel``（无 SchoolData 为 None）。
    """
    role, service, sub_service = classification
    if transport_station is not None:
        if transport_station["aircraft"] != 0:
            return "airport"
        if transport_station["watercraft"] != 0:
            return "cargo_harbor" if cargo_station else "ship"
    if sub_service == "PublicTransportPlane":
        return "airport"
    if sub_service == "PublicTransportShip":
        return "cargo_harbor" if cargo_station else "ship"
    if role == "EDUCATION":
        return "campus" if education_level == L.EDUCATION_LEVEL_UNIVERSITY else ""
    if role == "INDUSTRIAL" or service in ("Industrial", "PlayerIndustry"):
        return "industry"
    if role in ("PARK_SERVICE", "LEISURE"):
        return "park"
    return ""


def polygon_area(points: np.ndarray) -> float:
    """上游 ``PolygonArea``（鞋带公式，取绝对值的一半）。"""
    if points is None or len(points) < 3:
        return 0.0
    points = np.asarray(points, dtype=np.float64)
    px, py = points[:, 0], points[:, 1]
    nxt_x, nxt_y = np.roll(px, -1), np.roll(py, -1)
    return float(abs(np.sum(px * nxt_y - nxt_x * py)) * 0.5)


def points_in_polygon(points: np.ndarray, polygon: np.ndarray) -> np.ndarray:
    """上游 ``PointInPolygon`` 的向量化版本：先包围盒预筛，再对候选点做射线法（公式相同）。"""
    points = np.asarray(points, dtype=np.float64).reshape(-1, 2)
    polygon = np.asarray(polygon, dtype=np.float64).reshape(-1, 2)
    result = np.zeros(len(points), dtype=bool)
    if len(polygon) < 3 or not len(points):
        return result
    px, py = points[:, 0], points[:, 1]
    low, high = polygon.min(axis=0), polygon.max(axis=0)
    index = np.flatnonzero((px >= low[0]) & (px <= high[0]) & (py >= low[1]) & (py <= high[1]))
    if not len(index):
        return result
    px, py = px[index], py[index]
    inside = np.zeros(len(index), dtype=bool)
    previous = len(polygon) - 1
    for current in range(len(polygon)):
        ax, ay = polygon[current]
        bx, by = polygon[previous]
        crossing = (ay > py) != (by > py)
        denom = (by - ay) or 1e-6
        inside ^= crossing & (px < (bx - ax) * (py - ay) / denom + ax)
        previous = current
    result[index] = inside
    return result


def grid_points_for_polygon(points: np.ndarray, cell: float) -> list[list[float]]:
    """离线扩展：以 ``cell``（米）为格距，在世界原点对齐的格点中心采样多边形内部。"""
    if not cell or cell <= 0 or points is None or len(points) < 3:
        return []
    points = np.asarray(points, dtype=np.float64)
    low, high = points.min(axis=0), points.max(axis=0)
    xs = (np.arange(np.floor(low[0] / cell), np.ceil(high[0] / cell)) + 0.5) * cell
    ys = (np.arange(np.floor(low[1] / cell), np.ceil(high[1] / cell)) + 0.5) * cell
    if not len(xs) or not len(ys):
        return []
    grid = np.stack(np.meshgrid(xs, ys), axis=-1).reshape(-1, 2)
    return [[_f(x), _f(y)] for x, y in grid[points_in_polygon(grid, points)]]


def add_child_link(children_by_parent: dict[int, list[int]], parent_by_child: dict[int, int],
                   parent_id: int, child_id: int) -> bool:
    """上游 ``AddChildLink``：每个孩子只保留第一个父链接。"""
    if parent_id == child_id or child_id in parent_by_child:
        return False
    parent_by_child[child_id] = parent_id
    children_by_parent.setdefault(parent_id, []).append(child_id)
    return True


def _position_arrays(context: "BuildingContext") -> tuple[np.ndarray, np.ndarray]:
    """导出建筑位置的 ``(id 升序数组, N×2 坐标数组)``，缓存在上下文上。"""
    cached = getattr(context, "_position_arrays", None)
    if cached is None:
        ids = np.array(sorted(context.positions), dtype=np.int64)
        points = np.array([context.positions[int(i)] for i in ids], dtype=np.float64).reshape(-1, 2)
        cached = (ids, points)
        setattr(context, "_position_arrays", cached)
    return cached


def collect_facility_building_ids(owner_id: int, boundaries: list["AreaEntry"],
                                  context: "BuildingContext") -> list[int]:
    """上游 ``CollectFacilityBuildingIds``：先沿子树收集，再按多边形包含补充，最后排序。

    多边形包含判定与上游逐点 ``PointInPolygon`` 等价（先包围盒预筛、再射线法），这里对所有
    导出建筑位置向量化计算，避免“分组数 × 建筑数 × 边界数”次 Python 级循环。
    """
    result: list[int] = []
    seen: set[int] = set()
    pending: list[int] = [owner_id]
    while pending:
        building_id = pending.pop()
        if building_id in seen:
            continue
        seen.add(building_id)
        if building_id in context.exported_ids:
            result.append(building_id)
        children = context.children_by_parent.get(building_id)
        if children is None:
            continue
        pending.extend(reversed(children))
    if context.positions and boundaries:
        ids, points = _position_arrays(context)
        candidates = ~np.isin(ids, np.fromiter(seen, dtype=np.int64)) if seen else np.ones(len(ids), bool)
        for boundary in boundaries:
            matched = candidates & points_in_polygon(points, boundary.points)
            candidates &= ~matched
            result.extend(int(value) for value in ids[matched])
    result.sort()
    return result


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

def _empty_points() -> np.ndarray:
    return np.zeros((0, 2), dtype=np.float64)


def _decode(raw: bytes, dtype, context: str) -> np.void:
    """按布局解码一条记录；宽度不符时抛出带上下文的 :class:`CorruptSaveData`。"""
    try:
        return np.frombuffer(raw, dtype=np.dtype(dtype))[0]
    except ValueError as error:
        raise CorruptSaveData(f"{context}: 记录 {len(raw)} 字节与布局不符（{error}）") from error


_PREFIX_ATTR = "_areas_prefix_starts"


def _buffer_elements(block, row: int, dtype, context: str) -> np.ndarray:
    """按长度表前缀和读取缓冲区元素。

    核心层 ``ComponentBlock.offsets`` 相对于“含长度表的 body”计数（比 ``data`` 中的真实
    偏移多 ``4 × 实体数`` 字节），而 ``data`` 是按行序拼接的元素负载；本域直接用 ``lengths``
    的前缀和定位（缓存在块对象上），并用 ``data`` 长度自检。
    """
    if block.lengths is None:
        raise CorruptSaveData(f"{context}: 缓冲区未解码")
    starts = getattr(block, _PREFIX_ATTR, None)
    if starts is None:
        starts = np.concatenate([[0], np.cumsum(block.lengths)])
        if int(starts[-1]) * block.element_size != len(block.data):
            raise CorruptSaveData(
                f"{context}: 元素总数 {int(starts[-1])} × {block.element_size} 字节与数据长度 "
                f"{len(block.data)} 不符")
        setattr(block, _PREFIX_ATTR, starts)
    item = np.dtype(dtype)
    if item.itemsize != block.element_size:
        raise CorruptSaveData(f"{context}: 元素宽度 {block.element_size} 与布局 {item.itemsize} 不符")
    return np.frombuffer(block.data, dtype=item, count=block.lengths[row],
                         offset=int(starts[row]) * block.element_size)


@dataclass
class AreaEntry:
    """上游 ``AreaEntry``：一个待导出的区域（行政区或功能区）；``points`` 为 (N, 2) 的 (x, z)。"""

    id: int
    kind: str
    zone_kind: str
    name: str = ""
    name_source: str = "empty"
    source_raw: str = ""
    owner_building_id: int | None = None
    position: tuple[float, float] = (0.0, 0.0)
    points: np.ndarray = field(default_factory=_empty_points)


@dataclass
class BuildingContext:
    """上游在建筑导出时留下的三张表（``m_ExportedBuildingIds`` / ``…Children`` / ``…Positions``）。"""

    exported_ids: set[int]
    children_by_parent: dict[int, list[int]]
    positions: dict[int, tuple[float, float]]
    source: str = "save"

    @property
    def parent_by_child(self) -> dict[int, int]:
        parents: dict[int, int] = {}
        for parent, children in self.children_by_parent.items():
            for child in children:
                parents.setdefault(child, parent)
        return parents


def context_from_building_payload(buildings: list[dict] | None) -> BuildingContext | None:
    """用建筑域输出的 CMM ``Building`` dict 列表重建上游的导出表（不导入建筑域模块）。

    位置取足迹包围盒中心（上游用 ``Transform.m_Position``，足迹以它为中心）。
    """
    if not buildings:
        return None
    exported: set[int] = set()
    children: dict[int, list[int]] = {}
    parent_by_child: dict[int, int] = {}
    positions: dict[int, tuple[float, float]] = {}
    for building in buildings:
        building_id = int(building.get("id", 0))
        exported.add(building_id)
        parent = building.get("parent_id")
        if parent is not None:
            add_child_link(children, parent_by_child, int(parent), building_id)
        footprint = (building.get("footprint") or {}).get("points") or []
        if footprint:
            # CMM 的 Polygon 点既可能是 {"x","z"} 对象，也可能是 [x, z] 序列。
            xs = [float(point["x"] if isinstance(point, dict) else point[0]) for point in footprint]
            ys = [float(point["z"] if isinstance(point, dict) else point[1]) for point in footprint]
            positions[building_id] = ((min(xs) + max(xs)) * 0.5, (min(ys) + max(ys)) * 0.5)
    return BuildingContext(exported, children, positions, source="buildings_payload")


# ---------------------------------------------------------------------------
# 存档视图
# ---------------------------------------------------------------------------

#: 沿块链读取时顺带截取原始字节的组件（一次遍历覆盖本域需要的全部小组件）。
_WANTED_COMPONENTS = frozenset({
    C_OWNER, C_TRANSFORM, C_PREFAB_REF, C_ATTACHED, C_TRANSPORT_STATION, C_TRAFFIC_SPAWNER, C_NODE,
})


class _SaveView:
    """按需解码原型组件块并缓存；只读。

    核心层的 ``SaveGameData.archetype_blocks`` 会解码一个原型的全部组件块（含滤波逆变换），
    对拥有数十万子对象实体的原型代价很高；本视图只沿块链跳读到需要的组件，再交给核心解码器。
    """

    def __init__(self, save, catalog) -> None:
        self.save = save
        self.catalog = catalog
        self._raw: dict[tuple[int, str], bytes | None] = {}
        self._blocks: dict[tuple[int, str], Any] = {}
        self._indices: dict[str, int | None] = {}
        self._classification: dict[int, tuple[str, str, str]] = {}
        self._context: BuildingContext | None = None
        self._building_query: list[int] | None = None
        self._public_block = getattr(save, "archetype_block", None)

    # -- 组件存在性与块链 ---------------------------------------------------

    def index(self, component: str) -> int | None:
        if component not in self._indices:
            try:
                self._indices[component] = self.save.component_index(component)
            except KeyError:
                self._indices[component] = None
        return self._indices[component]

    def require(self, component: str) -> int:
        index = self.index(component)
        if index is None:
            raise CorruptSaveData(f"存档中没有区域数据域必需的组件类型 {component}")
        return index

    def exists(self, entity: int) -> bool:
        return 0 <= entity < self.save.entity_count

    def has(self, entity: int, component: str) -> bool:
        if not self.exists(entity):
            return False
        index = self.index(component)
        return index is not None and self.save.archetypes[self.save.archetype_of(entity)].has(index)

    def _walk(self, archetype: int, wanted: set[str]) -> None:
        """沿块链读一遍原型段，截取 ``wanted`` 中各组件的原始块（None = 该组件没有块）。"""
        arch = self.save.archetypes[archetype]
        reader = Reader(self.save.section(3 + arch.index))
        for serializer in arch.serializers:
            component = self.save.component_types[serializer]
            if component.base == FLAG_EMPTY and not component.enableable:
                if component.name in wanted:
                    self._raw[(archetype, component.name)] = None
                continue
            size = reader.i32()
            if size < 0:
                raise CorruptSaveData(f"原型 {archetype} 的 {component.name} 块长度为负")
            raw = reader.raw(size)
            if component.name in wanted:
                self._raw[(archetype, component.name)] = raw

    def raw_block(self, archetype: int, component: str) -> bytes | None:
        key = (archetype, component)
        if key not in self._raw:
            self._walk(archetype, {component} | _WANTED_COMPONENTS)
        return self._raw[key]

    def block(self, archetype: int, component: str) -> ComponentBlock | None:
        """某个原型中一个组件的块（Empty 且不可启用时为 None）。"""
        key = (archetype, component)
        if key in self._blocks:
            return self._blocks[key]
        component_type = self.save.component_types[self.require(component)]
        count = self.save.archetypes[archetype].entity_count
        if component_type.base == FLAG_EMPTY and not component_type.enableable:
            block = None
        else:
            raw = self.raw_block(archetype, component)
            if raw is None:
                raise CorruptSaveData(f"原型 {archetype} 的 {component} 没有数据块")
            if component == C_NODE:
                block = self._decode_node_buffer(component_type, raw, count, archetype)
            elif self._public_block is not None:
                block = self._public_block(archetype, component)
            else:
                # 核心层尚无按组件解码的公开接口；复用其块解码器（只读）。
                block = self.save._decode_block(component_type, raw, count, archetype)
        self._blocks[key] = block
        return block

    @staticmethod
    def _decode_node_buffer(component: ComponentType, raw: bytes, count: int, archetype: int) -> ComponentBlock:
        """``Game.Areas.Node`` 缓冲区：``[i32 长度 × count]``（步长 4 滤波）+ 全部元素负载（步长 16 整体滤波）。

        核心层把滤波缓冲区按实体分别逆变换，且 ``offsets`` 含长度表偏移；夹具验证表明只有对整个
        负载做一次逆变换才能得到世界范围内的坐标，因此本域自行解码（``lengths`` 可用，``offsets`` 置空）。
        """
        context = f"原型 {archetype} 的 {component.name}"
        if component.enableable:
            raise CorruptSaveData(f"{context}: 可启用的滤波缓冲区未支持")
        if len(raw) < count * 4:
            raise CorruptSaveData(f"{context}: 长度表不足")
        table = raw[:count * 4]
        payload = raw[count * 4:]
        if component.filtered:
            table = unfilter(table, 4)
            payload = unfilter(payload, FILTER_STRIDES.get(component.name, L.AREA_NODE.itemsize))
        lengths = struct.unpack(f"<{count}i", table)
        if any(value < 0 for value in lengths):
            raise CorruptSaveData(f"{context}: 缓冲区出现负长度")
        if len(payload) != sum(lengths) * L.AREA_NODE.itemsize:
            raise CorruptSaveData(
                f"{context}: 元素总数 {sum(lengths)} × 16 字节与负载长度 {len(payload)} 不符")
        return ComponentBlock(component, len(raw), 0, None, bytes(payload), lengths=lengths,
                              element_size=L.AREA_NODE.itemsize)

    # -- 记录读取 -----------------------------------------------------------

    def record(self, entity: int, component: str, dtype) -> np.void | None:
        """逐实体记录；实体没有该组件（或组件为 Empty）时返回 None。"""
        if not self.has(entity, component):
            return None
        block = self.block(self.save.archetype_of(entity), component)
        if block is None or block.record_size == 0:
            return None
        block.require()
        return _decode(block.record_at(self.save.row_of(entity)), dtype, f"实体 {entity} 的 {component}")

    def node_points(self, area: int) -> np.ndarray | None:
        """``Game.Areas.Node`` 缓冲区的 (x, z) 顶点；没有 Node 组件时返回 None。"""
        if not self.has(area, C_NODE):
            return None
        block = self.block(self.save.archetype_of(area), C_NODE)
        if block is None:
            return _empty_points()
        block.require()
        nodes = _buffer_elements(block, self.save.row_of(area), L.AREA_NODE, f"区域 {area} 的 {C_NODE}")
        if not len(nodes):
            return _empty_points()
        return np.stack([nodes["x"], nodes["z"]], axis=1).astype(np.float64)

    def archetype_indices(self, *components: str, optional: bool = False) -> list[int]:
        """同时含有全部组件且实体数非零的原型索引；``optional`` 时缺失的组件视为无匹配。"""
        indices: list[int] = []
        for component in components:
            index = self.index(component) if optional else self.require(component)
            if index is None:
                return []
            indices.append(index)
        result = []
        for archetype in self.save.archetypes:
            if archetype.entity_count and all(index in archetype.serializers for index in indices):
                result.append(archetype.index)
        return result

    def entities_of(self, archetype_indices: list[int]) -> list[int]:
        """这些原型的全部实体，按实体索引升序（对应 ``ToEntityArray``）。"""
        result: list[int] = []
        for index in archetype_indices:
            archetype = self.save.archetypes[index]
            result.extend(range(archetype.entity_start, archetype.entity_end))
        return result

    def iter_links(self, required: tuple[str, ...], component: str, dtype, field_name: str) -> Iterator[tuple[int, int]]:
        """遍历含 ``required``+``component`` 的实体，产出 ``(实体, 记录中 field_name 指向的实体)``。"""
        for index in self.archetype_indices(*required, component):
            archetype = self.save.archetypes[index]
            block = self.block(index, component)
            if block is None:
                continue
            block.require()
            try:
                records = block.records(dtype)
            except ValueError as error:
                raise CorruptSaveData(f"原型 {index} 的 {component}: {error}") from error
            rows = (np.arange(archetype.entity_count) if block.enabled is None
                    else np.flatnonzero(block.enabled))
            for row in rows:
                yield archetype.entity_start + int(row), int(records[field_name][row])

    # -- Prefab -------------------------------------------------------------

    def prefab_of(self, entity: int) -> int:
        """``PrefabRef`` 指向的 prefab 实体索引（-1 为空）。"""
        ref = self.record(entity, C_PREFAB_REF, L.PREFAB_REF)
        return -1 if ref is None else int(ref["prefab"])

    def prefab_id(self, prefab_entity: int) -> int | None:
        if prefab_entity < 0:
            return None
        prefab_id = self.catalog.prefab_id_of(prefab_entity)
        return prefab_id if prefab_id is not None and prefab_id >= 0 else None

    def prefab_name(self, prefab_entity: int) -> str:
        prefab_id = self.prefab_id(prefab_entity)
        if prefab_id is None or prefab_id >= len(self.catalog):
            return ""
        return self.catalog.entry(prefab_id).name

    def prefab_has(self, prefab_entity: int, component: str) -> bool:
        prefab_id = self.prefab_id(prefab_entity)
        return prefab_id is not None and self.catalog.has(prefab_id, component)

    def prefab_record(self, prefab_entity: int, component: str, dtype) -> np.void | None:
        prefab_id = self.prefab_id(prefab_entity)
        if prefab_id is None:
            return None
        block = self.catalog.component(prefab_id, component)
        if block is None or block.record_size == 0:
            return None
        block.require()
        row = self.save.row_of(self.catalog.entity_of(prefab_id))
        return _decode(block.record_at(row), dtype, f"prefab {prefab_id} 的 {component}")

    def try_get_lot_size(self, prefab_entity: int) -> bool:
        """上游 ``TryGetLotSize``：本域只需判断是否存在可用尺寸。"""
        data = self.prefab_record(prefab_entity, P_BUILDING_DATA, L.BUILDING_DATA)
        if data is not None and data["lot_x"] > 0 and data["lot_y"] > 0:
            return True
        data = self.prefab_record(prefab_entity, P_BUILDING_EXTENSION_DATA, L.BUILDING_EXTENSION_DATA)
        if data is not None and data["lot_x"] > 0 and data["lot_y"] > 0:
            return True
        data = self.prefab_record(prefab_entity, P_OBJECT_GEOMETRY_DATA, L.OBJECT_GEOMETRY_DATA)
        return bool(data is not None and data["size"][0] > 0.1 and data["size"][2] > 0.1)

    # -- 分类 ---------------------------------------------------------------

    def read_zone(self, prefab_entity: int) -> tuple[int | None, int] | None:
        """上游 ``ReadZone``：生长建筑 → 分区 prefab 的 ``(m_AreaType, m_ZoneFlags)``。"""
        data = self.prefab_record(prefab_entity, P_SPAWNABLE_BUILDING_DATA, L.SPAWNABLE_BUILDING_DATA)
        if data is None:
            return None
        zone = self.prefab_record(int(data["zone_prefab"]), P_ZONE_DATA, L.ZONE_DATA)
        if zone is None:
            return None
        return int(zone["area_type"]), int(zone["zone_flags"])

    def education_level(self, prefab_entity: int) -> int | None:
        data = self.prefab_record(prefab_entity, P_SCHOOL_DATA, L.SCHOOL_DATA)
        return None if data is None else int(data["education_level"])

    def classify(self, entity: int) -> tuple[str, str, str]:
        """上游 ``ClassifyBuilding(entity, prefab, prefabName, serviceDataRaw="")``。"""
        cached = self._classification.get(entity)
        if cached is None:
            prefab = self.prefab_of(entity)
            cached = classify_building(
                prefab_name=self.prefab_name(prefab), zone=self.read_zone(prefab),
                has_component=lambda short: self.has(entity, _B + short),
                extract_property=self.has(entity, C_EXTRACTOR_PROPERTY))
            self._classification[entity] = cached
        return cached

    def area_kind(self, owner: int) -> tuple[str, str]:
        """上游 ``ClassifyAreaKind(owner, prefabName, classification)`` → (类型, prefab 名)。"""
        prefab = self.prefab_of(owner)
        station = self.record(owner, C_TRANSPORT_STATION, L.TRANSPORT_STATION)
        zone_kind = classify_area_kind(
            transport_station=None if station is None else {
                "aircraft": int(station["aircraft_refuel_types"]),
                "watercraft": int(station["watercraft_refuel_types"])},
            cargo_station=self.has(owner, C_CARGO_STATION),
            classification=self.classify(owner),
            education_level=self.education_level(prefab),
        )
        return zone_kind, self.prefab_name(prefab)

    # -- 建筑上下文（上游 AppendBuildings 的副产物） --------------------------

    def building_query_entities(self) -> list[int]:
        """上游 ``m_BuildingQuery`` 的实体（原始查询，不含结构子对象），按索引升序。"""
        if self._building_query is not None:
            return self._building_query
        transform = self.require(C_TRANSFORM)
        prefab_ref = self.require(C_PREFAB_REF)
        any_indices = [self.index(component) for component in BUILDING_QUERY_ANY]
        none_indices = [self.index(component) for component in BUILDING_QUERY_NONE]
        result: list[int] = []
        for archetype in self.save.archetypes:
            serializers = archetype.serializers
            if not archetype.entity_count or transform not in serializers or prefab_ref not in serializers:
                continue
            if not any(index is not None and index in serializers for index in any_indices):
                continue
            if any(index is not None and index in serializers for index in none_indices):
                continue
            result.extend(range(archetype.entity_start, archetype.entity_end))
        self._building_query = result
        return result

    def building_context(self) -> BuildingContext:
        """离线回退：按上游 ``CollectBuildingEntities`` + ``AppendBuildings`` 的规则推导。"""
        if self._context is not None:
            return self._context
        # SubObject / InstalledUpgrade 缓冲区不存盘：用子实体的 Owner 反向重建。
        children_by_owner: dict[int, list[int]] = defaultdict(list)
        for child, owner in self.iter_links((C_TRANSFORM, C_PREFAB_REF), C_OWNER, L.OWNER, "owner"):
            if owner >= 0:
                children_by_owner[owner].append(child)

        query = self.building_query_entities()
        entities: set[int] = set(query)
        structural_parents: dict[int, int] = {}
        visited: set[int] = set()
        for root in query:
            pending = [(root, root)]
            while pending:
                current, parent = pending.pop()
                if current in visited:
                    continue
                visited.add(current)
                for child in children_by_owner.get(current, ()):
                    if not self.exists(child) or self.has(child, C_DELETED) or self.has(child, C_TEMP):
                        continue
                    prefab = self.prefab_of(child)
                    structural = self.has(child, C_TRANSFORM) and (
                        self.prefab_has(prefab, P_BUILDING_DATA)
                        or self.prefab_has(prefab, P_BUILDING_EXTENSION_DATA))
                    if structural:
                        entities.add(child)
                        if child != parent:
                            structural_parents[child] = parent
                    pending.append((child, child if structural else parent))

        exported: set[int] = set()
        for entity in sorted(entities):
            if self.has(entity, C_TRAFFIC_SPAWNER):
                continue
            if self.try_get_lot_size(self.prefab_of(entity)):
                exported.add(entity)

        children_by_parent: dict[int, list[int]] = {}
        parent_by_child: dict[int, int] = {}
        for child, parent in structural_parents.items():
            if child in exported and parent in exported:
                add_child_link(children_by_parent, parent_by_child, parent, child)
        for entity in sorted(entities):
            if entity not in exported:
                continue
            for child in children_by_owner.get(entity, ()):
                if child in exported:
                    add_child_link(children_by_parent, parent_by_child, entity, child)
            owner_ref = self.record(entity, C_OWNER, L.OWNER)
            if owner_ref is not None and int(owner_ref["owner"]) in exported:
                add_child_link(children_by_parent, parent_by_child, int(owner_ref["owner"]), entity)
            attached = self.record(entity, C_ATTACHED, L.ATTACHED)
            if attached is not None and int(attached["parent"]) in exported:
                add_child_link(children_by_parent, parent_by_child, int(attached["parent"]), entity)
        for children in children_by_parent.values():
            children.sort()

        positions: dict[int, tuple[float, float]] = {}
        for entity in sorted(exported):
            transform = self.record(entity, C_TRANSFORM, L.TRANSFORM)
            if transform is not None:
                positions[entity] = (float(transform["x"]), float(transform["z"]))
        self._context = BuildingContext(exported, children_by_parent, positions)
        return self._context


# ---------------------------------------------------------------------------
# 主流程（上游 AppendAreas / CollectDistricts / AppendFacilityGroups）
# ---------------------------------------------------------------------------

def _f(value: float) -> float:
    """毫米精度（CMM ``Vec2`` 亦按 3 位小数取整）。"""
    return round(float(value), 3)


def _points_list(points: np.ndarray) -> list[list[float]]:
    return [[_f(x), _f(y)] for x, y in np.asarray(points, dtype=np.float64).reshape(-1, 2)]


def district_to_dict(entry: AreaEntry, grid_cell: float = 0.0) -> dict[str, Any]:
    """上游 ``AppendArea``：字段顺序与取值一致；``grid_points`` 仅在离线扩展启用时非空。"""
    grid = grid_points_for_polygon(entry.points, grid_cell) if grid_cell else []
    return {
        "id": int(entry.id),
        "name": {"text": entry.name, "source": entry.name_source},
        "kind": entry.kind,
        "zone_kind": ZONE_KIND_VALUES.get(entry.zone_kind, entry.zone_kind),
        "source_raw": entry.source_raw,
        "grid_points": grid,
        "grid_cell": float(grid_cell or 0.0),
        "boundary": {"points": _points_list(entry.points)},
        "position": [_f(entry.position[0]), _f(entry.position[1])],
        "owner_building_id": (None if entry.owner_building_id is None else int(entry.owner_building_id)),
    }


def build_facility_groups(entries: list[AreaEntry], context: BuildingContext) -> list[dict[str, Any]]:
    """上游 ``AppendFacilityGroups``：按 owner 分组，owner id 升序输出。"""
    by_owner: dict[int, list[AreaEntry]] = defaultdict(list)
    for entry in entries:
        if entry.kind == KIND_PARK_ZONE and entry.owner_building_id is not None:
            by_owner[entry.owner_building_id].append(entry)
    groups: list[dict[str, Any]] = []
    for owner_id in sorted(by_owner):
        owned = sorted(by_owner[owner_id], key=lambda item: item.id)
        primary = owned[0]
        boundary = primary
        largest = polygon_area(primary.points)
        for candidate in owned[1:]:
            area = polygon_area(candidate.points)
            if area > largest:
                boundary, largest = candidate, area
        named = next((item for item in owned if item.name), primary)
        zone_kind = primary.zone_kind
        members = collect_facility_building_ids(owner_id, owned, context)
        groups.append({
            "id": ("area:building:" if zone_kind == "industry" else "facility:building:") + str(owner_id),
            "semantic_level": "AREA" if zone_kind == "industry" else "FACILITY",
            "kind": "university" if zone_kind == "campus" else zone_kind,
            "name": {"text": named.name, "source": named.name_source},
            "anchor": [_f(primary.position[0]), 0, _f(primary.position[1])],
            "boundary": {"points": _points_list(boundary.points)},
            "source_zone_id": int(primary.id),
            "source_zone_ids": [int(item.id) for item in owned],
            "member_building_ids": members,
            "root_building_ids": [owner_id] if owner_id in context.exported_ids else [],
            "parent_group_id": "",
        })
    return groups


class _EmptyNames:
    @staticmethod
    def get(_entity: int) -> str:
        return ""


class _AreaCollector:
    """上游 ``AppendAreas`` 的执行体。"""

    def __init__(self, view: _SaveView, context: BuildingContext, names, issues: IssueCollector) -> None:
        self.view = view
        self.context = context
        self.names = names if names is not None and hasattr(names, "get") else _EmptyNames()
        self.issues = issues
        self.entries: list[AreaEntry] = []
        self.seen: set[int] = set()
        self.owners: set[int] = set()
        self.kind_counts: dict[str, int] = {}
        self.node_count = 0
        self.missing_geometry = 0
        self.missing_nodes = 0
        self.duplicates = 0
        self.park_zones = 0
        self.districts = 0
        self.game_name_unavailable: dict[str, int] = defaultdict(int)

    # -- 名称 ---------------------------------------------------------------

    def resolve_district_name(self, district: int) -> tuple[str, str]:
        """上游 ``ResolveDistrictName``：游戏生成名不可得，只剩自定义名。"""
        custom = self.names.get(district)
        if custom:
            return custom, "custom"
        generated = getattr(self, "generated_names", None)
        if generated is not None:
            record = generated.district_records().get(district)
            if record and record.get("name"):
                return str(record["name"]), "game"
        self.game_name_unavailable["district"] += 1
        return "", "empty"

    def resolve_area_name(self, owner: int, prefab_name: str) -> tuple[str, str]:
        """上游 ``ResolveAreaName``：渲染名（含自定义名）→ game，否则 prefab 名 → asset。"""
        custom = self.names.get(owner)
        if custom:
            return custom, "game"
        self.game_name_unavailable["park_zone"] += 1
        name = prefab_name or ""
        return name, ("asset" if name else "empty")

    # -- 收集 ---------------------------------------------------------------

    def _area_entry(self, area: int, kind: str, zone_kind: str, source_raw: str, owner: int | None,
                    resolve_name: Callable[[int], tuple[str, str]]) -> AreaEntry | None:
        """上游对单个区域的去重与几何检查；返回 None 表示已计入某个计数。

        名称在几何检查通过之后才解析（与上游一致，回退计数只统计真正导出的区域）。
        """
        if area in self.seen:
            self.duplicates += 1
            return None
        self.seen.add(area)
        if not self.view.has(area, C_GEOMETRY):
            self.missing_geometry += 1
            return None
        points = self.view.node_points(area)
        if points is None or len(points) < 3:
            self.missing_nodes += 1
            return None
        name, name_source = resolve_name(area)
        low, high = points.min(axis=0), points.max(axis=0)
        entry = AreaEntry(
            id=area + 1, kind=kind, zone_kind=zone_kind, name=name, name_source=name_source,
            source_raw=source_raw, owner_building_id=owner,
            position=(float((low[0] + high[0]) * 0.5), float((low[1] + high[1]) * 0.5)), points=points,
        )
        self.entries.append(entry)
        self.node_count += len(points)
        return entry

    def collect_districts(self, archetype_indices: list[int], *, is_park_district: bool) -> None:
        """上游 ``CollectDistricts``：行政区（Area+District）或公园区（LeisureDistrict）。"""
        for area in self.view.entities_of(archetype_indices):
            entry = self._area_entry(
                area, KIND_PARK_ZONE if is_park_district else KIND_DISTRICT,
                "park" if is_park_district else "OTHER", "park" if is_park_district else "", None,
                self.resolve_district_name)
            if entry is None:
                continue
            if is_park_district:
                self.park_zones += 1
            else:
                self.districts += 1

    def collect_building_areas(self) -> None:
        """上游 ``AppendAreas`` 的建筑子区域循环（SubArea 缓冲区由 Owner 重建）。"""
        view = self.view
        parent_by_child = self.context.parent_by_child
        query = view.building_query_entities()
        by_id = set(query)
        sub_areas: dict[int, list[int]] = defaultdict(list)
        for area, owner in view.iter_links((C_AREA,), C_OWNER, L.OWNER, "owner"):
            sub_areas[owner].append(area)
        for source_owner in query:
            owner = source_owner
            visited: set[int] = set()
            while owner not in visited:
                visited.add(owner)
                parent = parent_by_child.get(owner)
                if parent is None or parent not in by_id:
                    break
                owner = parent
            if not view.has(source_owner, C_SUB_AREA):
                continue
            zone_kind, prefab_name = view.area_kind(owner)
            if not zone_kind:
                continue
            resolve = lambda _area, o=owner, n=prefab_name: self.resolve_area_name(o, n)  # noqa: E731
            for area in sub_areas.get(source_owner, ()):
                entry = self._area_entry(area, KIND_PARK_ZONE, zone_kind, zone_kind, owner, resolve)
                if entry is None:
                    continue
                self.park_zones += 1
                if owner not in self.owners:
                    self.owners.add(owner)
                    self.kind_counts[zone_kind] = self.kind_counts.get(zone_kind, 0) + 1

    def run(self) -> dict[str, int]:
        self.collect_districts(self.view.archetype_indices(C_LEISURE, optional=True), is_park_district=True)
        self.collect_building_areas()
        self.collect_districts(self.view.archetype_indices(C_AREA, C_DISTRICT), is_park_district=False)
        self.entries.sort(key=lambda item: item.id)
        return {
            "districts": self.districts,
            "park_zones": self.park_zones,
            "areas_total": len(self.entries),
            "area_owners": len(self.owners),
            "area_nodes": self.node_count,
            "area_kinds": dict(self.kind_counts),
            "areas_missing_geometry": self.missing_geometry,
            "areas_missing_nodes": self.missing_nodes,
            "area_duplicate_refs": self.duplicates,
        }


def build(save, catalog=None, names=None, options: dict | None = None) -> DomainResult:
    """生成 ``payload["districts"]`` 与 ``payload["derived"]["facility_groups"]``。"""
    if catalog is None:
        from ..prefabs import PrefabCatalog
        catalog = PrefabCatalog(save)
    options = dict(options or {})
    issues = IssueCollector()
    view = _SaveView(save, catalog)
    view.generated_names = (options or {}).get("generated_names")
    context = context_from_building_payload(options.get("buildings")) or view.building_context()

    collector = _AreaCollector(view, context, names, issues)
    raw_counters = collector.run()
    groups = build_facility_groups(collector.entries, context)
    # 与上游 Document.cs 的计数顺序一致：districts, park_zones, facility_groups, areas_total, …
    counters = {"districts": raw_counters["districts"], "park_zones": raw_counters["park_zones"],
                "facility_groups": len(groups)}
    counters.update({key: value for key, value in raw_counters.items()
                     if key not in ("districts", "park_zones")})

    grid_cell = float(options.get("area_grid_cell") or 0.0)
    districts = [district_to_dict(entry, grid_cell) for entry in collector.entries]
    if grid_cell > 0:
        counters["district_cell"] = grid_cell
        counters["park_cell"] = grid_cell

    if collector.missing_geometry or collector.missing_nodes:
        issues.warn(ISSUE_PARTIAL, "部分区域缺少完整几何数据")
    for kind, count in sorted(collector.game_name_unavailable.items()):
        label = "行政区" if kind == "district" else "功能区"
        issues.warn(ISSUE_GAME_NAME, f"{count} 个{label}的游戏生成名称不随存档保存，已按上游空名规则回退")
    if collector.entries:
        issues.info(ISSUE_POSITION, f"{len(collector.entries)} 个区域的 position 以多边形包围盒中心近似"
                                    "（Game.Areas.Geometry 不存盘）")

    return DomainResult(
        DOMAIN,
        {"districts": districts, "derived": {"facility_groups": groups}},
        counters,
        issues,
        {"areas": {
            "building_context": context.source,
            "sub_area_source": "Game.Common.Owner",
            "position_source": "polygon_bounds_center",
            "grid_points": grid_cell if grid_cell > 0 else None,
        }},
    )


__all__ = [
    "DOMAIN", "KIND_DISTRICT", "KIND_PARK_ZONE", "ZONE_KIND_VALUES", "AreaEntry", "BuildingContext",
    "ISSUE_PARTIAL", "ISSUE_GAME_NAME", "ISSUE_POSITION",
    "add_child_link", "build", "build_facility_groups", "classify_area_kind", "classify_by_zone",
    "classify_building", "collect_facility_building_ids", "context_from_building_payload",
    "district_to_dict", "extract_classification", "grid_points_for_polygon", "has_token",
    "is_industry_area_placeholder", "match_role_by_keywords", "points_in_polygon", "polygon_area",
    "role_to_fields", "tokens", "transport_sub_service",
]
