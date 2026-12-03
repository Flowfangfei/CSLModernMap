"""建筑域用到的组件布局（numpy dtype）、枚举取值与布局自检。

依据（游戏 ``1.6.4f1``，``Cities2_Data/Managed/Game.dll`` 元数据 + IL 反汇编，
数据验证对象 ``tests/fixtures/saves/昭平 3.cok``）：

- 每个组件的逐实体记录由 ``<Type>.Serialize(IWriter)`` 的写入顺序决定：
  ``Entity`` → ``i32``（-1 为空）、``float3`` → 3×``f32``、``quaternion`` → 4×``f32``
  ``(x,y,z,w)``、``float2`` → 2×``f32``、``bool`` → 1 字节、枚举 → 底层宽度。
- 所有 ``Serialize`` 方法都是 ``ldfld`` 后 ``constrained. callvirt IWriter::Write``
  的直序序列，没有条件分支，因此记录宽度 = 各字段宽度之和（见下方每个布局的注释）。
- 布局只对 ``flags=2``（ComponentData）的块有意义；``flags=1``（Empty，含
  ``IEmptySerializable``）的类型不写块，只能通过原型的序列化器列表判断存在性。

数据验证由 :func:`check_layouts` 执行：对存档中每个含有该组件的原型块核对
``record_size == dtype.itemsize``。本存档实测值记在每个布局的 ``validated`` 注释里。
"""
from __future__ import annotations

from typing import Any

import numpy as np

from ..savegame import FLAG_COMPONENT, SaveGameData

# ---------------------------------------------------------------------------
# 枚举（Game.dll 常量表；数值即位域）
# ---------------------------------------------------------------------------

#: ``Game.Zones.AreaType``（底层 byte）。``Game.Zones.ZoneType`` 不是枚举，
#: 是只读结构体 ``{ ushort m_Index }``，按 2 字节写出。
AREA_TYPE_NONE = 0
AREA_TYPE_RESIDENTIAL = 1
AREA_TYPE_COMMERCIAL = 2
AREA_TYPE_INDUSTRIAL = 3

#: ``Game.Prefabs.ZoneFlags``（底层 byte）
ZONE_FLAG_SUPPORT_NARROW = 1
ZONE_FLAG_SUPPORT_LEFT_CORNER = 2
ZONE_FLAG_SUPPORT_RIGHT_CORNER = 4
ZONE_FLAG_OFFICE = 8

#: ``Game.Objects.GeometryFlags``（底层 int）。上游只用 ``Marker`` 与
#: ``Physical | HasLot``（"已清理的地块"判定）。
GEOMETRY_MARKER = 0x4
GEOMETRY_PHYSICAL = 0x20
GEOMETRY_HAS_LOT = 0x100000

#: ``Game.Buildings.ExtensionFlags``（底层 byte）。
#: ``Game.Serialization.InstalledUpgradeSystem`` 用它识别"已安装升级"：
#: ``Building + Owner + Extension.m_Flags & Disabled`` 的实体被加入 Owner 的
#: ``InstalledUpgrade`` 缓冲区。
EXTENSION_DISABLED = 0x1

#: ``Game.Objects.ElevationFlags``（底层 byte；上游只用 ``m_Elevation < 0`` 判隧道层）。
ELEVATION_STACKED = 0x1
ELEVATION_ON_GROUND = 0x2
ELEVATION_LOWERED = 0x4
ELEVATION_ON_ATTACHED_PARENT = 0x8

#: ``Game.Prefabs.SubMeshFlags``（底层 uint）。仅 provider 路径使用。
SUB_MESH_REQUIRE_SAFE = 0x1
SUB_MESH_REQUIRE_CLEAR = 0x800
SUB_MESH_IS_STACK_START = 0x2000
SUB_MESH_IS_STACK_MIDDLE = 0x4000
SUB_MESH_IS_STACK_END = 0x8000
SUB_MESH_REQUIRE_LEFT_HAND_TRAFFIC = 0x10000
SUB_MESH_REQUIRE_RIGHT_HAND_TRAFFIC = 0x20000
SUB_MESH_DEFAULT_MISSING_MESH = 0x40000
SUB_MESH_HAS_TRANSFORM = 0x200000

#: ``Game.Prefabs.MeshLayer``（底层 ushort）与 ``Game.Prefabs.MeshType``、
#: ``Game.Prefabs.MeshFlags.Decal``（上游用到的位）。
MESH_LAYER_DEFAULT = 0x1
MESH_LAYER_MOVING = 0x2
MESH_LAYER_TUNNEL = 0x4
MESH_TYPE_OBJECT = 0x1

#: ``Game.Prefabs.MeshFlags``（底层 uint；MeshData 不随存档保存，仅 provider 路径使用）。
MESH_FLAGS_DECAL = 0x1
MESH_FLAGS_STACK_X = 0x2
MESH_FLAGS_STACK_Y = 0x4
MESH_FLAGS_STACK_Z = 0x8
MESH_FLAGS_BASE = 0x80
MESH_FLAGS_MIN_BOUNDS = 0x100
MESH_FLAGS_DEFAULT = 0x200
MESH_FLAGS_ANIMATED = 0x1000
MESH_FLAGS_SKELETON = 0x2000
#: 上游 ``supported`` = Base | MinBounds | Default | Animated | Skeleton | StackX/Y/Z
MESH_FLAGS_SUPPORTED = (MESH_FLAGS_BASE | MESH_FLAGS_MIN_BOUNDS | MESH_FLAGS_DEFAULT
                        | MESH_FLAGS_ANIMATED | MESH_FLAGS_SKELETON
                        | MESH_FLAGS_STACK_X | MESH_FLAGS_STACK_Y | MESH_FLAGS_STACK_Z)

# ---------------------------------------------------------------------------
# 组件名（存档类型表中的短名）
# ---------------------------------------------------------------------------

C_TRANSFORM = "Game.Objects.Transform"
C_PREFAB_REF = "Game.Prefabs.PrefabRef"
C_BUILDING = "Game.Buildings.Building"
C_EXTENSION = "Game.Buildings.Extension"
C_SERVICE_UPGRADE = "Game.Buildings.ServiceUpgrade"
C_INSTALLED_UPGRADE = "Game.Buildings.InstalledUpgrade"
C_TRAFFIC_SPAWNER = "Game.Buildings.TrafficSpawner"
C_SUB_OBJECT = "Game.Objects.SubObject"
C_OWNER = "Game.Common.Owner"
C_ATTACHED = "Game.Objects.Attached"
C_DESTROYED = "Game.Common.Destroyed"
C_DELETED = "Game.Common.Deleted"
C_TEMP = "Game.Tools.Temp"
C_MARKER = "Game.Objects.Marker"
C_ELEVATION = "Game.Objects.Elevation"
C_UNDER_CONSTRUCTION = "Game.Objects.UnderConstruction"
C_STACK = "Game.Objects.Stack"
C_NET_OBJECT = "Game.Objects.NetObject"
C_QUANTITY = "Game.Objects.Quantity"
C_INTERPOLATED_TRANSFORM = "Game.Rendering.InterpolatedTransform"
C_STOPPED = "Game.Objects.Stopped"
C_CUSTOM_NAME = "Game.UI.CustomName"

C_PREFAB_DATA = "Game.Prefabs.PrefabData"
C_BUILDING_DATA = "Game.Prefabs.BuildingData"
C_BUILDING_EXTENSION_DATA = "Game.Prefabs.BuildingExtensionData"
C_OBJECT_GEOMETRY_DATA = "Game.Prefabs.ObjectGeometryData"
C_SPAWNABLE_BUILDING_DATA = "Game.Prefabs.SpawnableBuildingData"
C_ZONE_DATA = "Game.Prefabs.ZoneData"
C_SERVICE_OBJECT_DATA = "Game.Prefabs.ServiceObjectData"
C_SUB_MESH = "Game.Prefabs.SubMesh"
C_STACK_DATA = "Game.Prefabs.StackData"

# ---------------------------------------------------------------------------
# 实体侧布局
# ---------------------------------------------------------------------------

#: ``Game.Objects.Transform`` — 28 B。IL ``Transform.Serialize``：
#: ``Write(m_Position)``(float3, 12) → ``Write(m_Rotation)``(quaternion, 16)。
#: validated: 525,473 个实体、734 个原型，记录均为 28 B；四元数模长 1，
#: 建筑实体全部为绕 Y 轴旋转（3 个例外有俯仰/翻滚）。
TRANSFORM = np.dtype([
    ("m_Position", "<f4", (3,)),
    ("m_Rotation", "<f4", (4,)),  # x, y, z, w
])

#: ``Game.Prefabs.PrefabRef`` — 4 B（IStrideSerializable，滤波步长 4）。
#: IL ``PrefabRef.Serialize``：``Write(m_Prefab)``(Entity)。
#: validated: 1,036,670 个实体，记录 4 B（核心层已登记滤波步长）。
PREFAB_REF = np.dtype([("m_Prefab", "<i4")])

#: ``Game.Buildings.Building`` — 13 B。IL ``Building.Serialize``：
#: ``Write(m_RoadEdge)``(Entity, 4) → ``Write(m_CurvePosition)``(float, 4) →
#: ``Write(m_OptionMask)``(uint, 4) → ``Write(m_Flags)``(BuildingFlags, byte, 1)。
#: validated: 3,551 个实体、320 个原型，记录 13 B。
BUILDING = np.dtype([
    ("m_RoadEdge", "<i4"),
    ("m_CurvePosition", "<f4"),
    ("m_OptionMask", "<u4"),
    ("m_Flags", "u1"),
])

#: ``Game.Buildings.Extension`` — 1 B。IL ``Extension.Serialize``：
#: ``Write(m_Flags)``(ExtensionFlags, byte)。validated: 327 个实体，记录 1 B。
EXTENSION = np.dtype([("m_Flags", "u1")])

#: ``Game.Buildings.TrafficSpawner`` — 4 B。IL：``Write(m_TrafficRequest)``(Entity)。
#: validated: 24 个实体、5 个原型，记录 4 B。
TRAFFIC_SPAWNER = np.dtype([("m_TrafficRequest", "<i4")])

#: ``Game.Common.Owner`` — 4 B。IL ``Owner.Serialize``：``Write(m_Owner)``(Entity)。
#: 字段名在 1.6.4 为 ``m_Owner``（上游 C# 亦读取 ``.m_Owner``）。
#: validated: 606,322 个实体、466 个原型，记录 4 B。
OWNER = np.dtype([("m_Owner", "<i4")])

#: ``Game.Objects.Attached`` — 8 B。IL ``Attached.Serialize``：
#: ``Write(m_Parent)``(Entity, 4) → ``Write(m_CurvePosition)``(float, 4)；
#: ``m_OldParent`` 不写出。validated: 760 个实体、19 个原型，记录 8 B。
ATTACHED = np.dtype([
    ("m_Parent", "<i4"),
    ("m_CurvePosition", "<f4"),
])

#: ``Game.Common.Destroyed`` — 8 B。IL ``Destroyed.Serialize``：
#: ``Write(m_Event)``(Entity, 4) → ``Write(m_Cleared)``(float, 4)。
#: validated: 216 个实体、14 个原型，记录 8 B。
DESTROYED = np.dtype([
    ("m_Event", "<i4"),
    ("m_Cleared", "<f4"),
])

#: ``Game.Objects.Elevation`` — 5 B。IL ``Elevation.Serialize``：
#: ``Write(m_Elevation)``(float, 4) → ``Write(m_Flags)``(ElevationFlags, byte)。
#: validated: 157,347 个实体、141 个原型，记录 5 B。
ELEVATION = np.dtype([
    ("m_Elevation", "<f4"),
    ("m_Flags", "u1"),
])

#: ``Game.Objects.UnderConstruction`` — 6 B。IL：
#: ``Write(m_NewPrefab)``(Entity, 4) → ``Write(m_Progress)``(byte) →
#: ``Write(m_Speed)``(byte)。validated: 本存档 0 个实体（仅 IL 依据）。
UNDER_CONSTRUCTION = np.dtype([
    ("m_NewPrefab", "<i4"),
    ("m_Progress", "u1"),
    ("m_Speed", "u1"),
])

#: ``Game.Objects.Stack`` — 8 B。IL：``Write(m_Range.min)`` → ``Write(m_Range.max)``
#: （Bounds1，两个 float）。validated: 602 个实体、5 个原型，记录 8 B。
STACK = np.dtype([
    ("m_Range_min", "<f4"),
    ("m_Range_max", "<f4"),
])

# ---------------------------------------------------------------------------
# Prefab 侧布局（prefab 在存档中也是实体，引用 ``PrefabRef.m_Prefab`` 直接给出实体索引）
# ---------------------------------------------------------------------------

#: ``Game.Prefabs.PrefabData`` — 4 B：PrefabID（PrefabSystem 名称表下标）。
#: validated: 7,671 个实体，记录 4 B（核心层 ``PrefabCatalog`` 使用）。
PREFAB_DATA = np.dtype([("m_PrefabID", "<i4")])

#: ``Game.Prefabs.BuildingData`` — 12 B。IL ``BuildingData.Serialize``：
#: ``Write(m_LotSize)``(int2, 8) → ``Write(m_Flags)``(BuildingFlags, uint, 4)。
#: 1.0 版的 ``m_Size``/``m_Angle`` 等字段在 1.6.4 已不在结构体中。
#: validated: 1,587 个实体、173 个原型，记录 12 B；``m_LotSize`` 全部 > 0。
BUILDING_DATA = np.dtype([
    ("m_LotSize", "<i4", (2,)),
    ("m_Flags", "<u4"),
])

#: ``Game.Prefabs.BuildingExtensionData`` — 21 B。IL：
#: ``Write(m_Position)``(float3, 12) → ``Write(m_LotSize)``(int2, 8) →
#: ``Write(m_External)``(bool, 1)；``m_HasUndergroundElements`` 不写出。
#: validated: 227 个实体、84 个原型，记录 21 B；``m_LotSize`` 全部 > 0，
#: ``m_Position.y`` 全部为 0。
BUILDING_EXTENSION_DATA = np.dtype([
    ("m_Position", "<f4", (3,)),
    ("m_LotSize", "<i4", (2,)),
    ("m_External", "u1"),
])

#: ``Game.Prefabs.ObjectGeometryData`` — 72 B。IL ``ObjectGeometryData.Serialize`` 逐字段：
#: ``Write(m_Bounds.min)``(float3, 12) → ``Write(m_Bounds.max)``(float3, 12) →
#: ``Write(m_Size)``(float3, 12) → ``Write(m_Pivot)``(float3, 12) →
#: ``Write(m_LegSize)``(float3, 12) → ``Write(m_LegOffset)``(float2, 8) →
#: ``Write(m_Flags)``(GeometryFlags, int, 4) = 72；
#: ``m_MinLod``/``m_Layers``/``m_SubObjectMask`` 不写出（结构体内存大小 80）。
#:
#: 语义（用于高度）：``m_Bounds`` 是 prefab **局部空间**的渲染包围盒：
#: x/z 以原点为中心（实测 1,587 个 ``BuildingData`` prefab 中 1,586 个的中心 |cx|,|cz| < 0.01）、
#: ``min.y`` 一般为 0（1,460 个）或略负（地基下沉；最低的 ``HydroelectricPowerPlant01``
#: 为 -31.2 m，地铁站约 -10 m）、``max.y`` 即地面以上高度；``m_Size`` 的 x/z 等于包围盒
#: 尺寸，而 ``m_Size.y == m_Bounds.max.y``（顶部高度而非跨度，6,027/6,028 吻合）；
#: ``m_Pivot.y`` 通常为高度的 1/4（标签锚点）。世界坐标 =
#: ``Transform.m_Position + rotate(Transform.m_Rotation, 局部点)``。
#: validated: 6,028 个实体、319 个原型，记录 72 B。
OBJECT_GEOMETRY_DATA = np.dtype([
    ("m_Bounds_min", "<f4", (3,)),
    ("m_Bounds_max", "<f4", (3,)),
    ("m_Size", "<f4", (3,)),
    ("m_Pivot", "<f4", (3,)),
    ("m_LegSize", "<f4", (3,)),
    ("m_LegOffset", "<f4", (2,)),
    ("m_Flags", "<i4"),
])

#: ``Game.Prefabs.SpawnableBuildingData`` — 5 B。IL：
#: ``Write(m_ZonePrefab)``(Entity, 4) → ``Write(m_Level)``(byte)。
#: validated: 1,209 个实体、50 个原型，记录 5 B；``m_ZonePrefab`` 全部指向
#: 含 ``ZoneData`` 的 prefab，``m_Level`` 取值 1..5。
SPAWNABLE_BUILDING_DATA = np.dtype([
    ("m_ZonePrefab", "<i4"),
    ("m_Level", "u1"),
])

#: ``Game.Prefabs.ZoneData`` — 4 B。IL：``Write(m_ZoneType)``(ZoneType 结构体,
#: ushort ``m_Index``, 2) → ``Write(m_AreaType)``(AreaType, byte) →
#: ``Write(m_ZoneFlags)``(ZoneFlags, byte)；三个 ``m_*Height`` 不写出。
#: validated: 57 个实体、4 个原型，记录 4 B；``m_AreaType`` 取值 0..3，
#: ``m_ZoneFlags`` 取值 0..7（Office=8 的 ``Office High/Low`` 其 AreaType=Industrial）。
ZONE_DATA = np.dtype([
    ("m_ZoneType", "<u2"),
    ("m_AreaType", "u1"),
    ("m_ZoneFlags", "u1"),
])

#: ``Game.Prefabs.ServiceObjectData`` — 4 B。IL：``Write(m_Service)``(Entity)。
#: 1.6.4 没有 1.7 的 ``Game.Prefabs.ServiceData``（枚举 ``m_Service``）；
#: ``m_Service`` 指向 12 个 ``ServicePrefab`` 之一。
#: validated: 643 个实体、123 个原型，记录 4 B，引用全部可解析为 ``ServicePrefab``。
SERVICE_OBJECT_DATA = np.dtype([("m_Service", "<i4")])

#: ``Game.Prefabs.StackData`` — 1 B。IL：``Write((byte) m_Direction)``；
#: 三个 ``Bounds1`` 与 ``m_DontScale`` 不写出。validated: 10 个实体、3 个原型，记录 1 B。
STACK_DATA = np.dtype([("m_Direction", "u1")])

# ---------------------------------------------------------------------------
# 布局表与自检
# ---------------------------------------------------------------------------

#: 组件名 → (dtype, 本存档实测实体数)。``check_layouts`` 逐原型核对记录宽度。
LAYOUTS: dict[str, tuple[np.dtype, int]] = {
    C_TRANSFORM: (TRANSFORM, 525_473),
    C_PREFAB_REF: (PREFAB_REF, 1_036_670),
    C_BUILDING: (BUILDING, 3_551),
    C_EXTENSION: (EXTENSION, 327),
    C_TRAFFIC_SPAWNER: (TRAFFIC_SPAWNER, 24),
    C_OWNER: (OWNER, 606_322),
    C_ATTACHED: (ATTACHED, 760),
    C_DESTROYED: (DESTROYED, 216),
    C_ELEVATION: (ELEVATION, 157_347),
    C_UNDER_CONSTRUCTION: (UNDER_CONSTRUCTION, 0),
    C_STACK: (STACK, 602),
    C_PREFAB_DATA: (PREFAB_DATA, 7_671),
    C_BUILDING_DATA: (BUILDING_DATA, 1_587),
    C_BUILDING_EXTENSION_DATA: (BUILDING_EXTENSION_DATA, 227),
    C_OBJECT_GEOMETRY_DATA: (OBJECT_GEOMETRY_DATA, 6_028),
    C_SPAWNABLE_BUILDING_DATA: (SPAWNABLE_BUILDING_DATA, 1_209),
    C_ZONE_DATA: (ZONE_DATA, 57),
    C_SERVICE_OBJECT_DATA: (SERVICE_OBJECT_DATA, 643),
    C_STACK_DATA: (STACK_DATA, 10),
}

#: 只需判断存在性的 Empty/标记组件（上游 ``HasComponent`` 调用）。
TAG_COMPONENTS: tuple[str, ...] = (
    C_SUB_OBJECT, C_SERVICE_UPGRADE, C_INSTALLED_UPGRADE, C_MARKER, C_DELETED, C_TEMP,
    C_NET_OBJECT, C_QUANTITY, C_INTERPOLATED_TRANSFORM, C_STOPPED, C_CUSTOM_NAME,
    "Game.Buildings.TransportStation", "Game.Buildings.CargoTransportStation",
    "Game.Buildings.TransportDepot", "Game.Buildings.Hospital",
    "Game.Buildings.DeathcareFacility", "Game.Buildings.WelfareOffice",
    "Game.Buildings.School", "Game.Buildings.ResearchFacility",
    "Game.Buildings.FireStation", "Game.Buildings.FirewatchTower",
    "Game.Buildings.DisasterFacility", "Game.Buildings.EmergencyShelter",
    "Game.Buildings.PoliceStation", "Game.Buildings.Prison", "Game.Buildings.Park",
    "Game.Buildings.ParkMaintenance", "Game.Buildings.LeisureProvider",
    "Game.Buildings.Transformer", "Game.Buildings.ElectricityProducer",
    "Game.Buildings.Battery", "Game.Buildings.WaterPumpingStation",
    "Game.Buildings.WaterTower", "Game.Buildings.WastewaterTreatmentPlant",
    "Game.Buildings.SewageOutlet", "Game.Buildings.GarbageFacility",
    "Game.Buildings.PostFacility", "Game.Buildings.TelecomFacility",
    "Game.Buildings.MaintenanceDepot", "Game.Buildings.AdminBuilding",
    "Game.Buildings.CarParkingFacility", "Game.Buildings.BicycleParkingFacility",
    "Game.Buildings.ResidentialProperty", "Game.Buildings.CommercialProperty",
    "Game.Buildings.OfficeProperty", "Game.Buildings.ExtractorProperty",
    "Game.Buildings.IndustrialProperty", "Game.Buildings.StorageProperty",
    C_SUB_MESH,
)


def check_layouts(save: SaveGameData, *, strict: bool = True) -> dict[str, Any]:
    """核对 :data:`LAYOUTS` 中每个布局与存档中所有原型块的记录宽度。

    返回 ``{组件名: {"entities": n, "archetypes": k, "record_size": r, "ok": bool}}``；
    ``strict=True`` 时任何不符都抛出 :class:`CorruptSaveData`（带原型上下文），
    存档中不存在的组件类型记为 ``ok=None``。
    """
    from .. import CorruptSaveData

    report: dict[str, Any] = {}
    for name, (dtype, _) in LAYOUTS.items():
        try:
            component = save.component_index(name)
        except KeyError:
            report[name] = {"entities": 0, "archetypes": 0, "record_size": None, "ok": None}
            continue
        entities = 0
        archetypes = 0
        sizes: set[int] = set()
        for archetype in save.archetypes:
            if component not in archetype.serializers or archetype.entity_count == 0:
                continue
            block = save.archetype_blocks(archetype.index).get(name)
            if block is None:
                raise CorruptSaveData(f"{name}: 原型 {archetype.index} 的块缺失")
            entities += archetype.entity_count
            archetypes += 1
            sizes.add(block.record_size)
            if block.type.base != FLAG_COMPONENT:
                raise CorruptSaveData(
                    f"{name}: 原型 {archetype.index} 的序列化器类型 {block.type.flags} 不是组件数据")
            if strict and block.record_size != dtype.itemsize:
                raise CorruptSaveData(
                    f"{name}: 原型 {archetype.index} 的记录宽度 {block.record_size} "
                    f"与布局 {dtype.itemsize} 不符")
        record_size = sizes.pop() if len(sizes) == 1 else (None if not sizes else -1)
        ok = None if not sizes else record_size == dtype.itemsize
        report[name] = {"entities": entities, "archetypes": archetypes,
                        "record_size": record_size, "ok": ok}
    return report
