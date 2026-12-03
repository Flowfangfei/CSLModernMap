"""建筑域：复刻 ``MapExportUISystem.Buildings.cs`` / ``MapExportUISystem.Structures.cs`` /
``MapExportUISystem.BuildingHeight.cs`` / ``BuildingHeight.cs`` 的制图规则。

入口 :func:`build`。与上游的离线差异只有三处，均有 issue 记录并写入 ``extensions.cs2``：

1. ``Game.Prefabs.SubMesh`` 实现 ``IEmptySerializable``，不随存档保存；
   ``Game.Prefabs.MeshData`` 也不在存档中。上游按子网格生成的结构子部件
   （``geometry_source = cs2:structure-container`` / ``cs2:mesh-bounds``）离线不可得，
   足迹全部为 ``cs2:lot-fallback``；高度退化为用 ``ObjectGeometryData.m_Bounds``
   （上游 ``DefaultMissingMesh`` 分支使用的同一数据与同一数学），``height_source``
   为 ``cs2:render-bounds``。:class:`MeshSource` 是将来接入内容包目录的 provider 接口。
2. ``SubObject`` / ``InstalledUpgrade`` 缓冲区不随存档保存，按游戏读档系统的 IL 规则重建：
   ``Game.Serialization.SubObjectSystem`` 用 ``Owner.m_Owner``（父须已有 SubObject）
   与 ``Attached.m_Parent``（去重追加）重建；``Game.Serialization.InstalledUpgradeSystem``
   把 ``Building + Owner + Extension(Disabled)`` 的实体加入 Owner 的缓冲区。
3. 游戏自动生成的名称与本地化分类名不在存档中：``display_name`` 只有自定义名
   （其余 ``source = empty``），``category_name``/``category_locale`` 为空。
   1.6.4 没有 1.7 的 ``Game.Prefabs.ServiceData``，关键词兜底用
   ``ServiceObjectData.m_Service`` 指向的 ``ServicePrefab`` 名称代替枚举名。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np

from .. import CorruptSaveData
from ..issues import DomainResult, IssueCollector
from ..layouts import buildings as L
from ..prefabs import PrefabCatalog
from ..savegame import ComponentBlock, SaveGameData

DOMAIN = "buildings"

#: 上游 ``MapExportUISystem.CellSizeMeters``：地块格子边长（米）。
CELL_SIZE_METERS = 8.0

#: ``int.MaxValue``：上游结构子部件的 id 从这里向下分配。
_FIRST_STRUCTURE_ID = 2**31 - 1

Vec3 = tuple[float, float, float]
Quat = tuple[float, float, float, float]
Classification = tuple[str, str, str]

IDENTITY: Quat = (0.0, 0.0, 0.0, 1.0)


# ---------------------------------------------------------------------------
# Provider 接口：子网格 / 网格数据
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SubMeshInfo:
    """一个 ``Game.Prefabs.SubMesh`` 元素及其 ``m_SubMesh`` 指向的 ``Game.Prefabs.MeshData``。

    ``position``/``rotation`` 即 ``m_Position``/``m_Rotation``（四元数 x,y,z,w）；
    ``bounds_min``/``bounds_max`` 是 ``MeshData.m_Bounds``（prefab 局部空间），
    ``None`` 表示该网格没有 ``MeshData``（上游 reason ``missing active mesh bounds``）。
    """

    position: Vec3 = (0.0, 0.0, 0.0)
    rotation: Quat = IDENTITY
    flags: int = 0
    locale_flags: int = 0
    bounds_min: Vec3 | None = None
    bounds_max: Vec3 | None = None
    state: int = 0
    default_layers: int = 0
    available_types: int = L.MESH_TYPE_OBJECT


class MeshSource(Protocol):
    """子网格数据源（存档本身不含这些数据）。

    ``sub_meshes(prefab_id)``：prefab 没有 ``SubMesh`` 缓冲区（或数据不可得）时返回
    ``None``；否则返回缓冲区元素列表（可为空）。将来由内容包目录提供实现。
    """

    def sub_meshes(self, prefab_id: int | None) -> list[SubMeshInfo] | None: ...


class SaveOnlyMeshSource:
    """只读存档的数据源：``SubMesh`` 为 ``IEmptySerializable``，没有任何子网格数据。"""

    def sub_meshes(self, prefab_id: int | None) -> list[SubMeshInfo] | None:  # noqa: ARG002
        return None


class StaticMeshSource:
    """由字典驱动的数据源：``{prefab_id: [SubMeshInfo, ...]}``；不在字典中的 prefab 视为无缓冲区。"""

    def __init__(self, meshes: dict[int, list[SubMeshInfo]] | None = None) -> None:
        self._meshes = {int(key): list(value) for key, value in (meshes or {}).items()}

    def sub_meshes(self, prefab_id: int | None) -> list[SubMeshInfo] | None:
        if prefab_id is None:
            return None
        return self._meshes.get(int(prefab_id))


class _EmptyNames:
    """没有 ``CustomNames`` 时的空名表。"""

    def get(self, entity_index: int) -> str:  # noqa: ARG002
        return ""


# ---------------------------------------------------------------------------
# 问题采集（对应上游 CmmIssueCollector.WarnGrouped 的消息格式）
# ---------------------------------------------------------------------------

class _GroupedIssues:
    """按 ``(code, reason)`` 分组，消息形如 ``reason (N occurrences). Examples: a; b; c``。"""

    def __init__(self) -> None:  # noqa: D107
        self._order: list[tuple[str, str, str]] = []  # (severity, code, reason)
        self._count: dict[tuple[str, str, str], int] = {}
        self._examples: dict[tuple[str, str, str], list[tuple[str, int | None]]] = {}

    def warn_grouped(self, code: str, reason: str, example: str,
                     ref: tuple[str, int] | None = None) -> None:
        key = ("warn", code, reason)
        if key not in self._count:
            self._order.append(key)
            self._count[key] = 0
            self._examples[key] = []
        self._count[key] += 1
        if len(self._examples[key]) < 3:
            self._examples[key].append((example, ref[1] if ref else None))

    def info(self, code: str, message: str) -> None:
        key = ("info", code, message)
        if key in self._count:
            return
        self._order.append(key)
        self._count[key] = 0
        self._examples[key] = []

    def count(self, code: str, reason: str | None = None) -> int:
        """某个 ``(code, reason)`` 分组的出现次数；``reason=None`` 时对该 code 的全部分组求和。"""
        return sum(value for key, value in self._count.items() if key[1] == code and (reason is None or key[2] == reason))

    def flush(self, collector: IssueCollector) -> None:
        for key in self._order:
            severity, code, reason = key
            examples = self._examples[key]
            count = self._count[key]
            refs = tuple(("building", ref[1]) for ref in examples if ref[1] is not None)
            if severity == "info":
                collector.info(code, reason)
                continue
            text = reason
            if count > 0:
                text += f" ({count} occurrences). Examples: " + "; ".join(ref[0] for ref in examples)
            collector.warn(code, text, *refs)


# ---------------------------------------------------------------------------
# 组件读取（按实体索引；prefab 在存档中也是实体，同一套读取方式）
# ---------------------------------------------------------------------------

class _EntityReader:
    """按需解码原型块并缓存；``has`` 走原型序列化器集合（Empty 组件同样可判断）。"""

    def __init__(self, save: SaveGameData) -> None:
        self._save = save
        self._component: dict[str, int | None] = {}
        self._serializer_sets = [frozenset(a.serializers) for a in save.archetypes]
        self._blocks: dict[int, dict[str, ComponentBlock]] = {}
        self._records: dict[tuple[int, str], np.ndarray] = {}
        self._masks: dict[str, np.ndarray | None] = {}

    @property
    def save(self) -> SaveGameData:
        return self._save

    def component(self, name: str) -> int | None:
        if name not in self._component:
            try:
                self._component[name] = self._save.component_index(name)
            except KeyError:
                self._component[name] = None
        return self._component[name]

    def has(self, entity: int, name: str) -> bool:
        component = self.component(name)
        if component is None or entity < 0 or entity >= self._save.entity_count:
            return False
        return component in self._serializer_sets[self._save.archetype_of(entity)]

    def presence_mask(self, name: str) -> np.ndarray | None:
        """全部实体的存在性布尔数组；组件类型不在存档中时为 ``None``。"""
        if name in self._masks:
            return self._masks[name]
        component = self.component(name)
        mask = None
        if component is not None:
            mask = np.zeros(self._save.entity_count, dtype=bool)
            for archetype in self._save.archetypes:
                if archetype.entity_count == 0 or component not in archetype.serializers:
                    continue
                block = self.blocks(archetype.entity_start).get(name)
                start, end = archetype.entity_start, archetype.entity_end
                if block is None or block.enabled is None:
                    mask[start:end] = True
                else:
                    mask[start:end] = block.enabled
        self._masks[name] = mask
        return mask

    def blocks(self, entity: int) -> dict[str, ComponentBlock]:
        archetype = self._save.archetype_of(entity)
        blocks = self._blocks.get(archetype)
        if blocks is None:
            blocks = self._save.archetype_blocks(archetype)
            self._blocks[archetype] = blocks
        return blocks

    def records(self, entity: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        """原型所属块的全部记录（可启用组件只含启用行；用 :meth:`record` 取单条）。"""
        if not self.has(entity, name):
            return None
        archetype = self._save.archetype_of(entity)
        key = (archetype, name)
        array = self._records.get(key)
        if array is None:
            block = self.blocks(entity).get(name)
            if block is None:
                return None
            try:
                array = block.records(dtype)
            except ValueError as error:
                raise CorruptSaveData(
                    f"原型 {archetype} 组件 {name}: 布局不符（{error}）") from error
            self._records[key] = array
        return array

    def record(self, entity: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        array = self.records(entity, name, dtype)
        if array is None:
            return None
        row = self._save.row_of(entity)
        block = self.blocks(entity)[name]
        if block.enabled is not None:
            row = int(block.active_rows_count_before(row))
        return array[row]

    def require(self, entity: int, name: str, dtype: np.dtype) -> np.ndarray:
        record = self.record(entity, name, dtype)
        if record is None:
            raise CorruptSaveData(f"实体 {entity} 缺少组件 {name} 的数据")
        return record

    def entities_with(self, *all_of: str, any_of: tuple[str, ...] = (),
                      none_of: tuple[str, ...] = ()) -> list[int]:
        """对应上游 ``EntityQueryDesc``（All / Any / None），返回按索引升序的实体。"""
        all_indices = [self.component(name) for name in all_of]
        if any(index is None for index in all_indices):
            return []
        any_indices = [index for index in (self.component(name) for name in any_of)
                       if index is not None]
        none_indices = [index for index in (self.component(name) for name in none_of)
                        if index is not None]
        result: list[int] = []
        for archetype in self._save.archetypes:
            if archetype.entity_count == 0:
                continue
            serializers = archetype.serializers
            if not all(index in serializers for index in all_indices):
                continue
            if any_of and not any(index in serializers for index in any_indices):
                continue
            if any(index in serializers for index in none_indices):
                continue
            result.extend(range(archetype.entity_start, archetype.entity_end))
        return result


# ---------------------------------------------------------------------------
# Prefab 事实字段（对应 TryGetLotSize / ReadZone / GetServiceDataRaw / GetPrefabName）
# ---------------------------------------------------------------------------

class _PrefabFacts:
    def __init__(self, reader: _EntityReader, catalog: PrefabCatalog) -> None:
        self._reader = reader
        self._catalog = catalog
        self._lot: dict[int, tuple[float, float] | None] = {}
        self._service: dict[int, str] = {}
        self._zone: dict[int, tuple[int, int] | None] = {}
        self._geometry: dict[int, np.ndarray | None] = {}

    def prefab_of(self, entity: int) -> int:
        """``GetPrefabEntity``：没有 ``PrefabRef`` 时为 -1（``Entity.Null``）。"""
        record = self._reader.record(entity, L.C_PREFAB_REF, L.PREFAB_REF)
        return -1 if record is None else int(record["m_Prefab"])

    def name(self, prefab: int) -> str:
        """``GetPrefabName``：``PrefabSystem`` 名称表的名称；空引用或非 prefab 为 ""。"""
        return "" if prefab < 0 else self._catalog.name_of(prefab)

    def prefab_id(self, prefab: int) -> int | None:
        if prefab < 0:
            return None
        prefab_id = self._catalog.prefab_id_of(prefab)
        return None if prefab_id is None else int(prefab_id)

    def has(self, prefab: int, name: str) -> bool:
        return prefab >= 0 and self._reader.has(prefab, name)

    def record(self, prefab: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        return None if prefab < 0 else self._reader.record(prefab, name, dtype)

    def lot_size(self, prefab: int) -> tuple[float, float] | None:
        """``TryGetLotSize``：BuildingData.m_LotSize×8 → BuildingExtensionData.m_LotSize×8 →
        ObjectGeometryData.m_Size(x,z > 0.1)；单位米。"""
        if prefab in self._lot:
            return self._lot[prefab]
        size: tuple[float, float] | None = None
        for name, dtype in ((L.C_BUILDING_DATA, L.BUILDING_DATA),
                            (L.C_BUILDING_EXTENSION_DATA, L.BUILDING_EXTENSION_DATA)):
            data = self.record(prefab, name, dtype)
            if data is not None:
                lot_x, lot_y = (int(value) for value in data["m_LotSize"])
                if lot_x > 0 and lot_y > 0:
                    size = (lot_x * CELL_SIZE_METERS, lot_y * CELL_SIZE_METERS)
                    break
        if size is None:
            data = self.record(prefab, L.C_OBJECT_GEOMETRY_DATA, L.OBJECT_GEOMETRY_DATA)
            if data is not None:
                mesh_x, _, mesh_z = (float(value) for value in data["m_Size"])
                if mesh_x > 0.1 and mesh_z > 0.1:
                    size = (mesh_x, mesh_z)
        self._lot[prefab] = size
        return size

    def zone(self, prefab: int) -> tuple[int, int] | None:
        """``ReadZone``：``SpawnableBuildingData.m_ZonePrefab`` → ``ZoneData``；
        返回 ``(m_AreaType, m_ZoneFlags)``，不是区划建筑时为 ``None``。"""
        if prefab in self._zone:
            return self._zone[prefab]
        zone: tuple[int, int] | None = None
        data = self.record(prefab, L.C_SPAWNABLE_BUILDING_DATA, L.SPAWNABLE_BUILDING_DATA)
        if data is not None:
            zone_data = self.record(int(data["m_ZonePrefab"]), L.C_ZONE_DATA, L.ZONE_DATA)
            if zone_data is not None:
                zone = (int(zone_data["m_AreaType"]), int(zone_data["m_ZoneFlags"]))
        self._zone[prefab] = zone
        return zone

    def service_raw(self, prefab: int) -> str:
        """``GetServiceDataRaw`` 的离线等价：1.6.4 的 ``ServiceObjectData.m_Service``
        指向 ``ServicePrefab``，用其名称代替 1.7 的 ``ServiceData.m_Service`` 枚举名。"""
        if prefab in self._service:
            return self._service[prefab]
        raw = ""
        data = self.record(prefab, L.C_SERVICE_OBJECT_DATA, L.SERVICE_OBJECT_DATA)
        if data is not None:
            raw = self.name(int(data["m_Service"]))
        self._service[prefab] = raw
        return raw

    def geometry(self, prefab: int) -> np.ndarray | None:
        """``ObjectGeometryData`` 记录（含 ``m_Bounds``/``m_Size``/``m_Flags``）。"""
        if prefab not in self._geometry:
            self._geometry[prefab] = self.record(prefab, L.C_OBJECT_GEOMETRY_DATA, L.OBJECT_GEOMETRY_DATA)
        return self._geometry[prefab]

    def stack_direction(self, prefab: int) -> int:
        data = self.record(prefab, L.C_STACK_DATA, L.STACK_DATA)
        return -1 if data is None else int(data["m_Direction"])


# ---------------------------------------------------------------------------
# 几何（Unity.Mathematics.math.rotate 与 BuildingHeight.TryMeasure）
# ---------------------------------------------------------------------------

def rotate(q: Quat, v: Vec3) -> Vec3:
    """``math.rotate(quaternion, float3)``：``v + w*t + cross(q.xyz, t)``，``t = 2*cross(q.xyz, v)``。"""
    qx, qy, qz, qw = q
    vx, vy, vz = v
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (vx + qw * tx + (qy * tz - qz * ty),
            vy + qw * ty + (qz * tx - qx * tz),
            vz + qw * tz + (qx * ty - qy * tx))


def try_measure(bmin: Vec3, bmax: Vec3, mesh_position: Vec3, mesh_rotation: Quat,
                scale: Vec3, position: Vec3, rotation: Quat) -> tuple[bool, float, float]:
    """``BuildingHeight.TryMeasure``：8 个包围盒角点变换到世界后的 y 范围 ``(ok, height, elevation)``。"""
    if not all(math.isfinite(value) for value in (*bmin, *bmax)):
        return False, 0.0, 0.0
    if any(bmax[i] < bmin[i] for i in range(3)):
        return False, 0.0, 0.0
    bottom = math.inf
    top = -math.inf
    for i in range(8):
        corner: Vec3 = (bmax[0] if i & 1 else bmin[0],
                        bmax[1] if i & 2 else bmin[1],
                        bmax[2] if i & 4 else bmin[2])
        local = rotate(mesh_rotation, (corner[0] * scale[0], corner[1] * scale[1], corner[2] * scale[2]))
        local = (mesh_position[0] + local[0], mesh_position[1] + local[1], mesh_position[2] + local[2])
        world = rotate(rotation, local)
        world = (position[0] + world[0], position[1] + world[1], position[2] + world[2])
        if not all(math.isfinite(value) for value in world):
            return False, 0.0, 0.0
        bottom = min(bottom, world[1])
        top = max(top, world[1])
    height = top - bottom
    return math.isfinite(height), height, bottom


def building_footprint(position: Vec3, rotation: Quat, lot_meters: tuple[float, float]) -> list[dict[str, float]]:
    """``AppendBuildingFootprint``：以地块尺寸（米）为边长、绕实体旋转的矩形，四角顺序
    (-x,-z) (+x,-z) (+x,+z) (-x,+z)，每点 ``position + rotate(rotation, (ox, 0, oz))`` 取 xz。"""
    half_x = lot_meters[0] * 0.5
    half_z = lot_meters[1] * 0.5
    points: list[dict[str, float]] = []
    for offset_x, offset_z in ((-half_x, -half_z), (half_x, -half_z), (half_x, half_z), (-half_x, half_z)):
        world = rotate(rotation, (offset_x, 0.0, offset_z))
        points.append({"x": _round3(position[0] + world[0]), "z": _round3(position[2] + world[2])})
    return points


def _round3(value: float) -> float:
    """上游 ``CmmJson.FormatFloat("0.###")``：毫米精度；非有限值视为数据错误。"""
    value = float(value)
    if not math.isfinite(value):
        raise CorruptSaveData(f"导出的数值必须是有限值，得到 {value!r}")
    rounded = round(value, 3)
    return 0.0 if rounded == 0 else rounded


def _vec3(array: Any) -> Vec3:
    return (float(array[0]), float(array[1]), float(array[2]))


def _quat(array: Any) -> Quat:
    return (float(array[0]), float(array[1]), float(array[2]), float(array[3]))


# ---------------------------------------------------------------------------
# 分类（上游 ClassifyBuilding 及其辅助函数，逐行对照）
# ---------------------------------------------------------------------------

TRANSPORT_SUB_SERVICE_TERMS: tuple[tuple[str, str], ...] = (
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

ROLE_TERMS: tuple[tuple[str, tuple[str, ...]], ...] = (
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


def tokens(name: str) -> list[str]:
    """``Tokens``：非字母数字分隔 + 驼峰分词 + 小写。"""
    result: list[str] = []
    current: list[str] = []
    for ch in name:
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
    return any(token.startswith(term) for token in tokens(name))


def transport_sub_service(prefab_name: str) -> str:
    for term, sub in TRANSPORT_SUB_SERVICE_TERMS:
        if has_token(prefab_name, term):
            return sub
    return ""


def extract_classification(prefab_name: str) -> tuple[str, str]:
    for token in tokens(prefab_name):
        if token.startswith("fish") or token.startswith("aquacultur"):
            return "Fishing", ""
        if (token.startswith("farm") or token.startswith("agricultur")
                or token.startswith("greenhouse") or token.startswith("livestock")
                or token.startswith("crop") or token.startswith("grain")
                or token.startswith("vegetable") or token.startswith("cotton")):
            return "PlayerIndustry", "PlayerIndustryFarming"
        if token.startswith("forest") or token.startswith("timber") or token.startswith("logging"):
            return "PlayerIndustry", "PlayerIndustryForestry"
        if (token.startswith("ore") or token.startswith("mine") or token.startswith("mining")
                or token.startswith("coal") or token.startswith("stone")):
            return "PlayerIndustry", "PlayerIndustryOre"
        if (token.startswith("oil") or token.startswith("petrol")
                or token.startswith("drill") or token.startswith("pump")):
            return "PlayerIndustry", "PlayerIndustryOil"
    return "PlayerIndustry", ""


def is_industry_area_placeholder(prefab_name: str) -> bool:
    return has_token(prefab_name, "placeholder") and has_token(prefab_name, "area")


def match_role_by_keywords(prefab_name: str, service_data_raw: str) -> str | None:
    for role, terms in ROLE_TERMS:
        for term in terms:
            if has_token(prefab_name, term) or has_token(service_data_raw, term):
                return role
    return None


def role_to_fields(role: str, prefab_name: str) -> Classification:
    if role == "AIRPORT":
        return "AIRPORT", "PublicTransport", "PublicTransportPlane"
    if role == "TRANSIT_STATION":
        return "TRANSIT_STATION", "PublicTransport", transport_sub_service(prefab_name)
    if role == "EDUCATION":
        return "EDUCATION", "Education", ""
    if role == "HEALTHCARE":
        return "HEALTHCARE", "HealthCare", ""
    if role == "EMERGENCY":
        if has_token(prefab_name, "police"):
            return "EMERGENCY", "PoliceDepartment", ""
        return "EMERGENCY", "FireDepartment", ""
    if role == "PARK_SERVICE":
        return "PARK_SERVICE", "Beautification", "BeautificationParks"
    if role == "RESIDENTIAL":
        return "RESIDENTIAL", "Residential", ""
    if role == "COMMERCIAL":
        return "COMMERCIAL", "Commercial", ""
    if role == "INDUSTRIAL":
        return "INDUSTRIAL", "Industrial", ""
    if role == "OFFICE":
        return "OFFICE", "Office", ""
    if role == "LEISURE":
        return "LEISURE", "Beautification", ""
    if has_token(prefab_name, "power"):
        return "INFRASTRUCTURE", "Electricity", ""
    if (has_token(prefab_name, "water") or has_token(prefab_name, "wastewater")
            or token_in(prefab_name, "sewage", "sewer")):
        return "INFRASTRUCTURE", "Water", ""
    if has_token(prefab_name, "garbage"):
        return "INFRASTRUCTURE", "Garbage", ""
    return "INFRASTRUCTURE", "None", ""


def token_in(name: str, *terms: str) -> bool:
    return any(has_token(name, term) for term in terms)


def classify_by_zone(zone: tuple[int, int] | None) -> tuple[str | None, str, str]:
    """``ClassifyByZone``：首项 ``None`` 表示非区划建筑。"""
    if zone is None:
        return None, "", ""
    area_type, zone_flags = zone
    if area_type == L.AREA_TYPE_RESIDENTIAL:
        return "RESIDENTIAL", "Residential", ""
    if area_type == L.AREA_TYPE_COMMERCIAL:
        return "COMMERCIAL", "Commercial", ""
    if area_type == L.AREA_TYPE_INDUSTRIAL:
        if zone_flags & L.ZONE_FLAG_OFFICE:
            return "OFFICE", "Office", ""
        return "INDUSTRIAL", "Industrial", ""
    return None, "", ""


def classify_building(entity: int, reader: _EntityReader, facts: _PrefabFacts, prefab: int,
                      prefab_name: str, service_data_raw: str) -> Classification:
    """``ClassifyBuilding``：建筑组件存在性 + prefab 区划 + prefab 名/服务名关键词。"""
    zone_role, zone_service, zone_sub = classify_by_zone(facts.zone(prefab))
    if zone_role is not None:
        return zone_role, zone_service, zone_sub

    def has_any(*names: str) -> bool:
        return any(reader.has(entity, name) for name in names)

    if has_any("Game.Buildings.TransportStation", "Game.Buildings.CargoTransportStation",
               "Game.Buildings.TransportDepot"):
        return "TRANSIT_STATION", "PublicTransport", transport_sub_service(prefab_name)
    if has_any("Game.Buildings.Hospital", "Game.Buildings.DeathcareFacility", "Game.Buildings.WelfareOffice"):
        return "HEALTHCARE", "HealthCare", ""
    if has_any("Game.Buildings.School", "Game.Buildings.ResearchFacility"):
        return "EDUCATION", "Education", ""
    if has_any("Game.Buildings.FireStation", "Game.Buildings.FirewatchTower",
               "Game.Buildings.DisasterFacility", "Game.Buildings.EmergencyShelter"):
        return "EMERGENCY", "FireDepartment", ""
    if has_any("Game.Buildings.PoliceStation", "Game.Buildings.Prison"):
        return "EMERGENCY", "PoliceDepartment", ""
    if has_any("Game.Buildings.Park", "Game.Buildings.ParkMaintenance"):
        return "PARK_SERVICE", "Beautification", "BeautificationParks"
    if reader.has(entity, "Game.Buildings.LeisureProvider"):
        return "LEISURE", "Beautification", ""
    if has_any("Game.Buildings.Transformer", "Game.Buildings.ElectricityProducer", "Game.Buildings.Battery"):
        return "INFRASTRUCTURE", "Electricity", ""
    if has_any("Game.Buildings.WaterPumpingStation", "Game.Buildings.WaterTower",
               "Game.Buildings.WastewaterTreatmentPlant", "Game.Buildings.SewageOutlet"):
        return "INFRASTRUCTURE", "Water", ""
    if reader.has(entity, "Game.Buildings.GarbageFacility"):
        return "INFRASTRUCTURE", "Garbage", ""
    if has_any("Game.Buildings.PostFacility", "Game.Buildings.TelecomFacility",
               "Game.Buildings.MaintenanceDepot", "Game.Buildings.AdminBuilding",
               "Game.Buildings.CarParkingFacility", "Game.Buildings.BicycleParkingFacility"):
        return "INFRASTRUCTURE", "None", ""
    if reader.has(entity, "Game.Buildings.ResidentialProperty"):
        return "RESIDENTIAL", "Residential", ""
    if reader.has(entity, "Game.Buildings.CommercialProperty"):
        return "COMMERCIAL", "Commercial", ""
    if reader.has(entity, "Game.Buildings.OfficeProperty"):
        return "OFFICE", "Office", ""
    if reader.has(entity, "Game.Buildings.ExtractorProperty") or is_industry_area_placeholder(prefab_name):
        service, sub = extract_classification(prefab_name)
        return "INDUSTRIAL", service, sub
    if has_any("Game.Buildings.IndustrialProperty", "Game.Buildings.StorageProperty"):
        return "INDUSTRIAL", "Industrial", ""
    if has_token(prefab_name, "extractor"):
        service, sub = extract_classification(prefab_name)
        return "INDUSTRIAL", service, sub
    keyword_role = match_role_by_keywords(prefab_name, service_data_raw)
    if keyword_role is not None:
        return role_to_fields(keyword_role, prefab_name)
    return "OTHER", "None", ""


def read_building_category(prefab: int, facts: _PrefabFacts) -> tuple[str, str, str]:
    """``ReadBuildingCategory``：``Assets.NAME[<区划 prefab 名>]``；名称与语言离线不可得，
    与上游"词典缺少条目"分支一致返回 ``(id, "", "")``。"""
    category_prefab = prefab
    data = facts.record(prefab, L.C_SPAWNABLE_BUILDING_DATA, L.SPAWNABLE_BUILDING_DATA)
    if data is not None:
        category_prefab = int(data["m_ZonePrefab"])
    prefab_name = facts.name(category_prefab)
    if not prefab_name:
        return "", "", ""
    return f"Assets.NAME[{prefab_name}]", "", ""


# ---------------------------------------------------------------------------
# 父子关系
# ---------------------------------------------------------------------------

def add_child_link(children_by_parent: dict[int, list[int]], parent_by_child: dict[int, int],
                   parent_id: int, child_id: int) -> bool:
    """``AddChildLink``：孩子只能有一个父亲，自环忽略，重复返回 False。"""
    if parent_id == child_id or child_id in parent_by_child:
        return False
    parent_by_child[child_id] = parent_id
    children_by_parent.setdefault(parent_id, []).append(child_id)
    return True


class _ChildIndex:
    """读档重建的 ``SubObject`` / ``InstalledUpgrade`` 缓冲区。"""

    def __init__(self, reader: _EntityReader) -> None:
        self._reader = reader
        self._parents: np.ndarray | None = None
        self._starts: np.ndarray | None = None
        self._counts: np.ndarray | None = None
        self._kids: np.ndarray | None = None
        self._cache: dict[int, list[int]] = {}
        self._built = False
        self.installed_upgrades: dict[int, list[int]] = {}

    def _pairs(self, component: str, dtype: np.dtype, field: str) -> tuple[np.ndarray, np.ndarray] | None:
        """全部 ``(child, parent)`` 对：``component`` 的 ``field`` 列 + 所在实体索引。"""
        index = self._reader.component(component)
        if index is None:
            return None
        children: list[np.ndarray] = []
        parents: list[np.ndarray] = []
        for archetype in self._reader.save.archetypes:
            if archetype.entity_count == 0 or index not in archetype.serializers:
                continue
            block = self._reader.blocks(archetype.entity_start).get(component)
            if block is None or block.record_size == 0:
                continue
            try:
                values = block.records(dtype)
            except ValueError as error:
                raise CorruptSaveData(
                    f"原型 {archetype.index} 组件 {component}: 布局不符（{error}）") from error
            entities = np.arange(archetype.entity_start, archetype.entity_end, dtype=np.int64)
            if block.enabled is not None:
                entities = entities[block.enabled]
            if len(entities) != len(values):
                raise CorruptSaveData(
                    f"原型 {archetype.index} 组件 {component}: 记录数与启用实体数不符")
            parents.append(values[field].astype(np.int64))
            children.append(entities)
        if not children:
            return None
        return np.concatenate(children), np.concatenate(parents)

    def build(self) -> None:
        """``SubObjectJob.Execute``：``Owner`` 子项 + ``Attached`` 子项（去重），
        父实体必须已有 ``SubObject`` 缓冲区；``InstalledUpgradeJob.Execute`` 另建升级表。"""
        if self._built:
            return
        reader = self._reader
        owner = self._pairs(L.C_OWNER, L.OWNER, "m_Owner")
        attached = self._pairs(L.C_ATTACHED, L.ATTACHED, "m_Parent")
        has_sub_object = reader.presence_mask(L.C_SUB_OBJECT)
        child_parts: list[np.ndarray] = []
        parent_parts: list[np.ndarray] = []
        for pairs in (owner, attached):
            if pairs is None or has_sub_object is None:
                continue
            child, parent = pairs
            valid = (parent >= 0) & has_sub_object[np.clip(parent, 0, None)]
            child_parts.append(child[valid])
            parent_parts.append(parent[valid])
        if child_parts:
            child = np.concatenate(child_parts)
            parent = np.concatenate(parent_parts)
            order = np.lexsort((child, parent))
            child, parent = child[order], parent[order]
            keep = np.ones(len(child), dtype=bool)
            keep[1:] = (parent[1:] != parent[:-1]) | (child[1:] != child[:-1])
            child, parent = child[keep], parent[keep]
            self._kids = child
            self._parents, self._starts, self._counts = np.unique(parent, return_index=True, return_counts=True)
        if owner is not None:
            has_building = reader.presence_mask(L.C_BUILDING)
            has_extension = reader.presence_mask(L.C_EXTENSION)
            has_upgrade = reader.presence_mask(L.C_INSTALLED_UPGRADE)
            if has_building is not None and has_extension is not None and has_upgrade is not None:
                child, parent = owner
                candidate = (parent >= 0) & has_building[child] & has_extension[child] & has_upgrade[np.clip(parent, 0, None)]
                for entity, owner_entity in zip(child[candidate].tolist(), parent[candidate].tolist()):
                    extension = reader.record(entity, L.C_EXTENSION, L.EXTENSION)
                    if extension is None or not int(extension["m_Flags"]) & L.EXTENSION_DISABLED:
                        continue
                    self.installed_upgrades.setdefault(owner_entity, []).append(entity)
                for entries in self.installed_upgrades.values():
                    entries.sort()
        self._built = True

    def children(self, parent: int) -> list[int]:
        self.build()
        cached = self._cache.get(parent)
        if cached is not None:
            return cached
        result: list[int] = []
        if self._parents is not None and self._kids is not None:
            position = int(np.searchsorted(self._parents, parent))
            if position < len(self._parents) and int(self._parents[position]) == parent:
                start = int(self._starts[position])
                result = self._kids[start:start + int(self._counts[position])].tolist()
        self._cache[parent] = result
        return result


def collect_building_entities(reader: _EntityReader, facts: _PrefabFacts,
                              child_index: _ChildIndex) -> tuple[list[int], dict[int, int]]:
    """``CollectBuildingEntities``：查询实体为根，深度优先遍历 ``SubObject`` 子树，
    带有 ``Transform`` 且 prefab 含 ``BuildingData``/``BuildingExtensionData`` 的子实体并入结果；
    ``m_StructuralParents`` 记录结构子实体的最近结构祖先。"""
    structural_parents: dict[int, int] = {}
    result: set[int] = set(reader.entities_with(
        L.C_TRANSFORM, L.C_PREFAB_REF,
        any_of=(L.C_BUILDING, L.C_EXTENSION, L.C_SERVICE_UPGRADE),
        none_of=(L.C_TEMP, L.C_DELETED)))
    entity_count = reader.save.entity_count
    deleted_mask = reader.presence_mask(L.C_DELETED)
    temp_mask = reader.presence_mask(L.C_TEMP)
    visited: set[int] = set()
    for root in sorted(result):
        pending: list[tuple[int, int]] = [(root, root)]
        while pending:
            current, parent = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            for child in child_index.children(current):
                if child < 0 or child >= entity_count:
                    continue
                if (deleted_mask is not None and deleted_mask[child]) or (temp_mask is not None and temp_mask[child]):
                    continue
                prefab = facts.prefab_of(child)
                structural = reader.has(child, L.C_TRANSFORM) and (
                    facts.has(prefab, L.C_BUILDING_DATA) or facts.has(prefab, L.C_BUILDING_EXTENSION_DATA))
                if structural:
                    result.add(child)
                    if child != parent:
                        structural_parents[child] = parent
                pending.append((child, child if structural else parent))
    return sorted(result), structural_parents


# ---------------------------------------------------------------------------
# 高度（AppendObjectHeight / TryMeasureBuildingMesh）
# ---------------------------------------------------------------------------

@dataclass
class _MeshMeasure:
    measured: bool = False
    participates: bool = True
    height: float = 0.0
    elevation: float = 0.0
    source: str = "cs2:mesh-bounds"
    reason: str = ""


def _is_moving(reader: _EntityReader, building: int) -> bool:
    return reader.has(building, L.C_INTERPOLATED_TRANSFORM) or reader.has(building, L.C_STOPPED)


def _excluded_from_height(reader: _EntityReader, building: int, geometry: np.ndarray | None) -> bool:
    """``TryMeasureBuildingMesh`` 开头与建筑本身相关的三条排除规则。"""
    construction = reader.record(building, L.C_UNDER_CONSTRUCTION, L.UNDER_CONSTRUCTION)
    if construction is not None and int(construction["m_NewPrefab"]) == -1:
        return True
    flags = int(geometry["m_Flags"]) if geometry is not None else 0
    if reader.has(building, L.C_MARKER) or flags & L.GEOMETRY_MARKER:
        return True
    if (flags & (L.GEOMETRY_PHYSICAL | L.GEOMETRY_HAS_LOT)) == (L.GEOMETRY_PHYSICAL | L.GEOMETRY_HAS_LOT):
        destroyed = reader.record(building, L.C_DESTROYED, L.DESTROYED)
        if destroyed is not None and float(destroyed["m_Cleared"]) >= 0:
            return True
    return False


def _layers(reader: _EntityReader, building: int, default_layers: int) -> int:
    """上游的实例层判定：运动实体为 Moving；否则 Elevation<0 为 Tunnel；
    网格的 ``m_DefaultLayers`` 非零时覆盖。"""
    moving = _is_moving(reader, building)
    layers = L.MESH_LAYER_MOVING if moving else L.MESH_LAYER_DEFAULT
    if not moving:
        elevation = reader.record(building, L.C_ELEVATION, L.ELEVATION)
        if elevation is not None and float(elevation["m_Elevation"]) < 0:
            layers = L.MESH_LAYER_TUNNEL
        if default_layers != 0:
            layers = default_layers
    return layers


def try_measure_building_mesh(reader: _EntityReader, facts: _PrefabFacts, building: int, prefab: int,
                              mesh: SubMeshInfo, transform: np.ndarray, options: dict) -> _MeshMeasure:
    """``TryMeasureBuildingMesh``。需要 ``BatchDataHelpers``（NetObject/Quantity/Stack）
    的分支离线无法判定时返回 ``measured=False`` 并给出 reason，调用方按上游规则省略高度。"""
    result = _MeshMeasure()
    geometry = facts.geometry(prefab)
    if _excluded_from_height(reader, building, geometry):
        result.participates = False
        return result
    flags = int(mesh.flags)
    allowed = L.SUB_MESH_DEFAULT_MISSING_MESH | L.SUB_MESH_HAS_TRANSFORM
    traffic = L.SUB_MESH_REQUIRE_LEFT_HAND_TRAFFIC | L.SUB_MESH_REQUIRE_RIGHT_HAND_TRAFFIC
    if flags & traffic:
        allowed |= (L.SUB_MESH_REQUIRE_LEFT_HAND_TRAFFIC if options.get("left_hand_traffic")
                    else L.SUB_MESH_REQUIRE_RIGHT_HAND_TRAFFIC)
    stack_flags = L.SUB_MESH_IS_STACK_START | L.SUB_MESH_IS_STACK_MIDDLE | L.SUB_MESH_IS_STACK_END
    stack_here = (bool(flags & stack_flags) and reader.has(building, L.C_STACK)
                  and facts.has(prefab, L.C_STACK_DATA))
    if flags & allowed != flags:
        if not (stack_here or reader.has(building, L.C_NET_OBJECT) or reader.has(building, L.C_QUANTITY)):
            result.participates = False
            return result
        result.reason = "sub-mesh flags need BatchDataHelpers (NetObject/Quantity/Stack), not replicable offline"
        return result
    if mesh.locale_flags != 0:
        locale = options.get("locale_flags")
        if locale is not None and mesh.locale_flags & int(locale) != mesh.locale_flags:
            result.participates = False
            return result
    if facts.has(prefab, "Game.Prefabs.SubMeshGroup"):
        result.reason = "mesh group selection is not serialized"
        return result
    if mesh.bounds_min is None or mesh.bounds_max is None:
        result.reason = "missing active mesh bounds"
        return result
    bmin: Vec3 = mesh.bounds_min
    bmax: Vec3 = mesh.bounds_max
    layers = _layers(reader, building, mesh.default_layers)
    if mesh.state & L.MESH_FLAGS_DECAL or layers & (L.MESH_LAYER_DEFAULT | L.MESH_LAYER_MOVING) == 0:
        result.participates = False
        return result
    if mesh.available_types & L.MESH_TYPE_OBJECT == 0:
        result.reason = f"unsupported active mesh type: {mesh.available_types}"
        return result
    if flags & L.SUB_MESH_DEFAULT_MISSING_MESH:
        if geometry is None:
            result.reason = "missing object render bounds"
            return result
        bmin = _vec3(geometry["m_Bounds_min"])
        bmax = _vec3(geometry["m_Bounds_max"])
        result.source = "cs2:render-bounds"
        if flags & L.SUB_MESH_IS_STACK_MIDDLE:
            axis = 0 if facts.stack_direction(prefab) == 1 else 1 if facts.stack_direction(prefab) == 2 else 2
            bmin = bmin[:axis] + (-1.0,) + bmin[axis + 1:]
            bmax = bmax[:axis] + (1.0,) + bmax[axis + 1:]
    if result.source != "cs2:render-bounds" and (
            mesh.state & ~L.MESH_FLAGS_SUPPORTED != 0
            or (mesh.state & (L.MESH_FLAGS_STACK_X | L.MESH_FLAGS_STACK_Y | L.MESH_FLAGS_STACK_Z)
                and flags & stack_flags == 0)):
        result.reason = f"unsupported active mesh state: {mesh.state}"
        return result
    if flags & (stack_flags | L.SUB_MESH_HAS_TRANSFORM):
        mesh_position, mesh_rotation = mesh.position, mesh.rotation
    else:
        mesh_position, mesh_rotation = (0.0, 0.0, 0.0), IDENTITY
    measured, height, elevation = try_measure(bmin, bmax, mesh_position, mesh_rotation, (1.0, 1.0, 1.0),
                                              _vec3(transform["m_Position"]), _quat(transform["m_Rotation"]))
    if not measured:
        result.reason = "invalid active model bounds or transform"
        return result
    result.measured, result.height, result.elevation = True, height, elevation
    return result


def _height_fields(height: float, elevation: float, source: str) -> dict[str, Any]:
    """``AppendHeight``。"""
    return {"height_m": _round3(height), "base_elevation_m": _round3(elevation), "height_source": source}


def _render_bounds_height(reader: _EntityReader, facts: _PrefabFacts, building: int, prefab: int,
                          transform: np.ndarray) -> dict[str, Any] | None:
    """离线退化：用 ``ObjectGeometryData.m_Bounds`` 走上游 ``DefaultMissingMesh`` 分支的
    同一数学（``meshPosition = 0``、单位旋转与缩放），来源 ``cs2:render-bounds``。"""
    geometry = facts.geometry(prefab)
    if geometry is None or _excluded_from_height(reader, building, geometry):
        return None
    if _layers(reader, building, 0) & (L.MESH_LAYER_DEFAULT | L.MESH_LAYER_MOVING) == 0:
        return None
    measured, height, elevation = try_measure(
        _vec3(geometry["m_Bounds_min"]), _vec3(geometry["m_Bounds_max"]),
        (0.0, 0.0, 0.0), IDENTITY, (1.0, 1.0, 1.0), _vec3(transform["m_Position"]), _quat(transform["m_Rotation"]))
    return _height_fields(height, elevation, "cs2:render-bounds") if measured else None


def append_object_height(reader: _EntityReader, facts: _PrefabFacts, building: int, prefab: int,
                         transform: np.ndarray, mesh_source: MeshSource, issues: _GroupedIssues,
                         options: dict) -> dict[str, Any] | None:
    """``AppendObjectHeight``。子网格不可得（存档不含 SubMesh）时走 :func:`_render_bounds_height`。"""
    geometry = facts.geometry(prefab)
    if geometry is not None and int(geometry["m_Flags"]) & L.GEOMETRY_MARKER:
        return None
    meshes = mesh_source.sub_meshes(facts.prefab_id(prefab))
    if meshes is None:
        return _render_bounds_height(reader, facts, building, prefab, transform)
    if not meshes:
        return None
    bottom = math.inf
    top = -math.inf
    source = "cs2:mesh-bounds"
    for index, mesh in enumerate(meshes):
        measure = try_measure_building_mesh(reader, facts, building, prefab, mesh, transform, options)
        if not measure.participates:
            continue
        if not measure.measured:
            issues.warn_grouped(
                "BUILDING_HEIGHT_UNAVAILABLE", measure.reason,
                f"Building {building} height omitted: mesh {index} is not fully measurable ({measure.reason})",
                ("building", building))
            return None
        bottom = min(bottom, measure.elevation)
        top = max(top, measure.elevation + measure.height)
        if measure.source == "cs2:render-bounds":
            source = measure.source
    if math.isfinite(top - bottom) and math.isfinite(bottom):
        return _height_fields(top - bottom, bottom, source)
    return None


@dataclass
class BuildingStructure:
    """上游 ``BuildingStructure``：由子网格包围盒得到的结构子部件。"""

    id: int = 0
    mesh_index: int = 0
    points: list[tuple[float, float]] = field(default_factory=list)
    height: float | None = None
    elevation: float = 0.0


def read_building_structure(reader: _EntityReader, facts: _PrefabFacts, mesh: SubMeshInfo, index: int,
                            transform: np.ndarray, building: int, prefab: int,
                            issues: _GroupedIssues, options: dict) -> BuildingStructure | None:
    """``ReadBuildingStructure``：子网格包围盒底面的四角 → 世界 xz 足迹 + 可选高度。"""
    normal_states = L.SUB_MESH_HAS_TRANSFORM | L.SUB_MESH_REQUIRE_CLEAR | L.SUB_MESH_REQUIRE_SAFE
    if mesh.flags & ~normal_states:
        return None
    if mesh.bounds_min is None or mesh.bounds_max is None:
        issues.warn_grouped("BUILDING_STRUCTURE_UNAVAILABLE", "Active building mesh bounds are missing",
                            f"Building {building}, mesh {index} omitted: missing mesh bounds", ("building", building))
        return None
    layers = mesh.default_layers if mesh.default_layers != 0 else L.MESH_LAYER_DEFAULT
    if (mesh.available_types & L.MESH_TYPE_OBJECT == 0
            or layers & (L.MESH_LAYER_DEFAULT | L.MESH_LAYER_MOVING) == 0
            or mesh.state & L.MESH_FLAGS_DECAL):
        return None
    bmin, bmax = mesh.bounds_min, mesh.bounds_max
    if (not all(math.isfinite(value) for value in (*bmin, *bmax))
            or any(bmax[i] < bmin[i] for i in range(3))):
        issues.warn_grouped("BUILDING_STRUCTURE_UNAVAILABLE", "Building mesh bounds are invalid",
                            f"Building {building}, mesh {index} omitted: invalid mesh bounds", ("building", building))
        return None
    if bmax[0] <= bmin[0] or bmax[2] <= bmin[2]:
        return None
    corners = ((bmin[0], bmin[1], bmin[2]), (bmax[0], bmin[1], bmin[2]),
               (bmax[0], bmin[1], bmax[2]), (bmin[0], bmin[1], bmax[2]))
    position = _vec3(transform["m_Position"])
    rotation = _quat(transform["m_Rotation"])
    points: list[tuple[float, float]] = []
    for corner in corners:
        local = rotate(mesh.rotation, corner)
        world = rotate(rotation, (mesh.position[0] + local[0], mesh.position[1] + local[1], mesh.position[2] + local[2]))
        world = (position[0] + world[0], position[1] + world[1], position[2] + world[2])
        if not math.isfinite(world[0]) or not math.isfinite(world[2]):
            issues.warn_grouped("BUILDING_STRUCTURE_UNAVAILABLE", "Building footprint transform is invalid",
                                f"Building {building}, mesh {index} omitted: invalid footprint transform",
                                ("building", building))
            return None
        points.append((world[0], world[2]))
    part = BuildingStructure(mesh_index=index, points=points)
    measure = try_measure_building_mesh(reader, facts, building, prefab, mesh, transform, options)
    if measure.measured:
        part.height, part.elevation = measure.height, measure.elevation
    elif measure.participates:
        issues.warn_grouped("BUILDING_HEIGHT_UNAVAILABLE", measure.reason,
                            f"Building {building}, mesh {index} height omitted: {measure.reason}", ("building", building))
    return part


def structure_record(part: BuildingStructure, parent_id: int, prefab_name: str,
                     classification: Classification, category: tuple[str, str, str]) -> dict[str, Any]:
    """``AppendBuildingStructure``：结构子部件（字段集合与上游一致，省略的字段由 CMM 模型取默认值）。"""
    record: dict[str, Any] = {"id": part.id, "name": f"{prefab_name} mesh {part.mesh_index}"}
    record.update({"category_id": category[0], "category_name": category[1], "category_locale": category[2],
                   "role": classification[0], "service": classification[1], "sub_service": classification[2],
                   "icls": prefab_name, "source_raw": prefab_name, "geometry_source": "cs2:mesh-bounds"})
    if part.height is not None:
        record.update(_height_fields(part.height, part.elevation, "cs2:mesh-bounds"))
    record.update({
        "parent_id": parent_id,
        "parent_building_id": parent_id,
        "child_ids": [],
        "footprint": {"points": [[_round3(x), _round3(y)] for x, y in part.points]},
    })
    return record


def collect_building_structures(reader: _EntityReader, facts: _PrefabFacts, entities: list[int],
                                included: set[int], children_by_parent: dict[int, list[int]],
                                parent_by_child: dict[int, int], exported_ids: set[int],
                                mesh_source: MeshSource, issues: _GroupedIssues, options: dict,
                                ) -> tuple[dict[int, list[BuildingStructure]], list[int]]:
    """``CollectBuildingStructures``。返回 ``(parts, 子网格不可得的建筑)``。"""
    result: dict[int, list[BuildingStructure]] = {}
    next_id = _FIRST_STRUCTURE_ID
    unavailable: list[int] = []
    for entity in entities:
        if entity not in included:
            continue
        prefab = facts.prefab_of(entity)
        if facts.has(prefab, L.C_SPAWNABLE_BUILDING_DATA):
            continue
        if not (facts.has(prefab, L.C_BUILDING_DATA) or facts.has(prefab, L.C_BUILDING_EXTENSION_DATA)):
            continue
        meshes = mesh_source.sub_meshes(facts.prefab_id(prefab))
        if meshes is None:
            unavailable.append(entity)
            continue
        transform = reader.require(entity, L.C_TRANSFORM, L.TRANSFORM)
        parts: list[BuildingStructure] = []
        for index, mesh in enumerate(meshes):
            part = read_building_structure(reader, facts, mesh, index, transform, entity, prefab, issues, options)
            if part is None:
                continue
            while next_id in included or next_id in exported_ids:
                next_id -= 1
            part.id = next_id
            next_id -= 1
            parts.append(part)
            add_child_link(children_by_parent, parent_by_child, entity, part.id)
            exported_ids.add(part.id)
        if parts:
            result[entity] = parts
    return result, unavailable


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build(save: SaveGameData, catalog: PrefabCatalog, names: Any = None,
          options: dict | None = None, *, mesh_source: MeshSource | None = None) -> DomainResult:
    """生成 ``payload["buildings"]``（CMM ``Building`` dict 列表）与上游同名计数。

    ``names`` 是 :class:`~csmodernmap.cs2_offline.names.CustomNames`（可为 ``None``）；
    ``options``：``left_hand_traffic``（bool，上游读 ``CityConfigurationSystem``）、
    ``locale_flags``（int，上游读 ``LocaleMeshStateSystem.currentLocaleFlags``，缺省视为满足）；
    ``mesh_source`` 缺省为 :class:`SaveOnlyMeshSource`；也可由 ``options["mesh_source"]``
    提供（内容包目录，见 :mod:`csmodernmap.cs2_offline.content`）。
    """
    options = dict(options or {})
    mesh_source = mesh_source or options.get("mesh_source") or SaveOnlyMeshSource()
    generated_names = options.get("generated_names")
    if names is None or not hasattr(names, "get"):
        names = _EmptyNames()
    issues = _GroupedIssues()
    reader = _EntityReader(save)
    facts = _PrefabFacts(reader, catalog)
    child_index = _ChildIndex(reader)

    excluded_non_building = 0
    excluded_no_geometry = 0
    extension_count = 0
    upgrade_count = 0
    attached_links = 0
    upgrade_links = 0
    custom_named = 0
    role_counts: dict[str, int] = {}
    service_counts: dict[str, int] = {}
    sub_service_counts: dict[str, int] = {}
    height_sources: dict[str, int] = {}
    geometry_sources: dict[str, int] = {}
    display_sources: dict[str, int] = {}
    link_kinds = {"structural": 0, "sub_object": 0, "owner": 0, "installed_upgrade": 0, "attached": 0}
    service_prefab_roles: dict[str, str] = {}
    category_unavailable: list[int] = []
    game_name_unavailable = 0

    entities, structural_parents = collect_building_entities(reader, facts, child_index)

    included: set[int] = set()
    exported_ids: set[int] = set()
    lot_by_entity: dict[int, tuple[float, float]] = {}
    non_physical: list[int] = []
    for entity in entities:
        if reader.has(entity, L.C_TRAFFIC_SPAWNER):
            excluded_non_building += 1
            continue
        prefab = facts.prefab_of(entity)
        geometry = facts.geometry(prefab)
        if geometry is not None and not int(geometry["m_Flags"]) & L.GEOMETRY_PHYSICAL:
            # 非物理的辅助体（如直升机坪空域体积：边界高 1000 m，游戏中不可见）不是建筑物。
            excluded_non_building += 1
            non_physical.append(entity)
            continue
        lot = facts.lot_size(prefab)
        if lot is None:
            excluded_no_geometry += 1
            continue
        included.add(entity)
        exported_ids.add(entity)
        lot_by_entity[entity] = lot

    children_by_parent: dict[int, list[int]] = {}
    parent_by_child: dict[int, int] = {}
    for child, parent in structural_parents.items():
        if child in included and parent in included and add_child_link(children_by_parent, parent_by_child, parent, child):
            link_kinds["structural"] += 1
    for entity in entities:
        if entity not in included:
            continue
        for child in child_index.children(entity):
            if child in included and add_child_link(children_by_parent, parent_by_child, entity, child):
                link_kinds["sub_object"] += 1
        owner = reader.record(entity, L.C_OWNER, L.OWNER)
        if owner is not None and int(owner["m_Owner"]) >= 0:
            parent = int(owner["m_Owner"])
            if parent in included and add_child_link(children_by_parent, parent_by_child, parent, entity):
                link_kinds["owner"] += 1
        if reader.has(entity, L.C_EXTENSION):
            extension_count += 1
        if reader.has(entity, L.C_SERVICE_UPGRADE):
            upgrade_count += 1
        if reader.has(entity, L.C_INSTALLED_UPGRADE):
            for child in child_index.installed_upgrades.get(entity, []):
                if child in included and add_child_link(children_by_parent, parent_by_child, entity, child):
                    upgrade_links += 1
                    link_kinds["installed_upgrade"] += 1
        attached = reader.record(entity, L.C_ATTACHED, L.ATTACHED)
        if attached is not None:
            parent = int(attached["m_Parent"])
            if parent in included and add_child_link(children_by_parent, parent_by_child, parent, entity):
                attached_links += 1
                link_kinds["attached"] += 1
    structures, structure_unavailable = collect_building_structures(
        reader, facts, entities, included, children_by_parent, parent_by_child, exported_ids,
        mesh_source, issues, options)
    for children in children_by_parent.values():
        children.sort()

    buildings: list[dict[str, Any]] = []
    for entity in entities:
        if entity not in included:
            continue
        transform = reader.require(entity, L.C_TRANSFORM, L.TRANSFORM)
        prefab = facts.prefab_of(entity)
        prefab_name = facts.name(prefab)
        display_name = names.get(entity)
        display_source = "custom" if display_name else "empty"
        if not display_name and generated_names is not None:
            # 可生长建筑：{NUMBER} {ROAD}（非住宅区有品牌时 {NAME}，{NUMBER} {ROAD}）。
            record_name = generated_names.building_records().get(entity)
            if record_name and record_name.get("name"):
                display_name = str(record_name["name"])
                display_source = "game"
        has_custom_name = bool(display_name)
        display_sources[display_source] = display_sources.get(display_source, 0) + 1
        if not has_custom_name:
            game_name_unavailable += 1
        service_data_raw = facts.service_raw(prefab)
        if service_data_raw and service_data_raw not in service_prefab_roles:
            service_prefab_roles[service_data_raw] = match_role_by_keywords("", service_data_raw) or ""
        classification = classify_building(entity, reader, facts, prefab, prefab_name, service_data_raw)
        category = read_building_category(prefab, facts)
        if category[0] and not category[1] and generated_names is not None:
            # 上游 ReadBuildingCategory：名称 = 本地化字典里 "Assets.NAME[<分类 prefab 名>]" 的条目。
            localized = generated_names.locale["entries"].get(category[0])
            if localized:
                category = (category[0], str(localized), str(generated_names.locale.get("localeId") or ""))
        if category[0] and not category[1]:
            category_unavailable.append(entity)
        zoned = classify_by_zone(facts.zone(prefab))

        height = append_object_height(reader, facts, entity, prefab, transform, mesh_source, issues, options)
        if height is not None:
            height_sources[height["height_source"]] = height_sources.get(height["height_source"], 0) + 1
        geometry_source = "cs2:structure-container" if entity in structures else "cs2:lot-fallback"
        geometry_sources[geometry_source] = geometry_sources.get(geometry_source, 0) + 1

        has_parent = entity in parent_by_child
        parent_id = parent_by_child.get(entity)
        child_ids = children_by_parent.get(entity)
        has_children = child_ids is not None
        record: dict[str, Any] = {
            "id": entity,
            "name": prefab_name,
            "display_name": {"text": display_name, "source": display_source},
            "category_id": category[0],
            "category_name": category[1],
            "category_locale": category[2],
        }
        if height is not None:
            record.update(height)
        record.update({
            "growth_kind": "zoned" if zoned[0] is not None else "placed",
            "growth_use": zoned[0].lower() if zoned[0] is not None else "",
            "role": classification[0],
            "footprint": {"points": building_footprint(
                _vec3(transform["m_Position"]), _quat(transform["m_Rotation"]), lot_by_entity[entity])},
            "geometry_source": geometry_source,
            "parent_id": parent_id if has_parent else None,
            "child_ids": list(child_ids) if has_children else [],
            "area_id": None,
            "station_id": None,
            "build_index": None,
            "source_raw": prefab_name,
            "service": classification[1],
            "sub_service": classification[2],
            "icls": prefab_name,
            "sub_building_id": child_ids[0] if has_children else None,
            "parent_building_id": parent_id if has_parent else None,
        })
        buildings.append(record)
        for part in structures.get(entity, []):
            buildings.append(structure_record(part, entity, prefab_name, classification, category))
        if has_custom_name:
            custom_named += 1
        role_counts[classification[0]] = role_counts.get(classification[0], 0) + 1
        service_counts[classification[1]] = service_counts.get(classification[1], 0) + 1
        sub_service_counts[classification[2]] = sub_service_counts.get(classification[2], 0) + 1
    written = len(buildings)

    # 离线差异的 issue（上游没有对应分支；code 复用上游的 BUILDING_STRUCTURE_UNAVAILABLE）
    if structure_unavailable:
        example = structure_unavailable[0]
        issues.warn_grouped(
            "BUILDING_STRUCTURE_UNAVAILABLE",
            "Building sub-mesh data is not saved in .cok (Game.Prefabs.SubMesh is IEmptySerializable; MeshData absent)",
            f"{len(structure_unavailable)} buildings have no mesh structures and use the lot fallback; "
            f"{sum(height_sources.values())} heights derived from ObjectGeometryData.m_Bounds; example building {example}",
            ("building", example))
    if category_unavailable:
        issues.warn_grouped(
            "BUILDING_CATEGORY_UNAVAILABLE", "Official category names require the game localization dictionary",
            f"{len(category_unavailable)} buildings have a category_id but no category_name; "
            f"example building {category_unavailable[0]}", ("building", category_unavailable[0]))
    if game_name_unavailable:
        issues.info("BUILDING_GAME_NAME_UNAVAILABLE",
                    f"{game_name_unavailable} buildings have no custom name; game-generated label names are not saved in .cok")
    if non_physical:
        issues.info("BUILDING_NON_PHYSICAL_SKIPPED",
                    f"{len(non_physical)} non-physical helper objects (e.g. helipad airspace volumes) "
                    f"were not exported as buildings; example building {non_physical[0]}")

    collector = IssueCollector()
    issues.flush(collector)
    counters: dict[str, Any] = {
        "buildings": written,
        "buildings_excluded_non_building": excluded_non_building,
        "buildings_excluded_no_geometry": excluded_no_geometry,
        "buildings_extension": extension_count,
        "buildings_custom_named": custom_named,
        "building_roles": dict(sorted(role_counts.items())),
        "building_services": dict(sorted(service_counts.items())),
        "building_sub_services": dict(sorted(sub_service_counts.items())),
        "building_links": {
            "attached": attached_links,
            "installed_upgrade": upgrade_links,
            "extension_entities": extension_count,
            "upgrade_entities": upgrade_count,
        },
    }
    extensions = {"buildings": {
        "structures": ("unavailable: Game.Prefabs.SubMesh/MeshData are not serialized in the save "
                       "(IEmptySerializable); mesh parts omitted, footprints use the lot fallback"),
        "height_fallback": ("cs2:render-bounds uses ObjectGeometryData.m_Bounds with the upstream "
                            "DefaultMissingMesh math because per-sub-mesh bounds are not serialized"),
        "height_sources": dict(sorted(height_sources.items())),
        "geometry_sources": dict(sorted(geometry_sources.items())),
        "display_name_sources": dict(sorted(display_sources.items())),
        "category_names": "unavailable: category_name/category_locale need the game localization dictionary",
        "links_by_kind": link_kinds,
        "installed_upgrade_entries": sum(len(v) for v in child_index.installed_upgrades.values()),
        "service_prefab_keyword_roles": dict(sorted(service_prefab_roles.items())),
        "parent_child_rebuild": ("Game.Serialization.SubObjectSystem/InstalledUpgradeSystem rules "
                                 "(Owner.m_Owner + Attached.m_Parent)"),
    }}
    return DomainResult(DOMAIN, {"buildings": buildings}, counters, collector, extensions)
