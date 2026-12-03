"""区域数据域用到的组件 / Prefab 组件的逐实体布局（numpy dtype）。

布局依据：各组件 ``Serialize(IWriter)`` 的 IL（Game.dll 1.6.4f1，字段顺序 = 写入顺序；
Entity → i32 索引，float3 → 3×f32，枚举 → 底层宽度，bool → 1 字节），并用夹具存档
``昭平 3.cok`` 的 ``ComponentBlock.record_size`` / ``element_size`` 校验：

===========================================  ======  =========================================
组件                                          字节数  IL 写入顺序（已验证）
===========================================  ======  =========================================
Game.Areas.Area                               1       m_Flags (AreaFlags, byte)
Game.Areas.Node (缓冲区元素)                  16      m_Position (float3), m_Elevation (f32)
Game.Areas.District                           4       m_OptionMask (uint)
Game.Areas.LeisureDistrict                    192     48 个统计字段（i32 / u32 / f32）
Game.Common.Owner                             4       m_Owner (Entity)
Game.Prefabs.PrefabRef                        4       m_Prefab (Entity)
Game.Objects.Transform                        28      m_Position (float3), m_Rotation (quaternion)
Game.Objects.Attached                         8       m_Parent (Entity), m_CurvePosition (f32)
Game.Buildings.TransportStation               13      m_ComfortFactor, m_LoadingFactor (f32),
                                                      m_Car/Train/Watercraft/AircraftRefuelTypes (EnergyTypes, byte),
                                                      m_Flags (byte)
Game.Prefabs.SchoolData                       11      m_StudentCapacity (i32), m_GraduationModifier (f32),
                                                      m_EducationLevel (byte), m_StudentWellbeing/Health (sbyte)
Game.Prefabs.ZoneData                         4       m_ZoneType (u16), m_AreaType (byte), m_ZoneFlags (byte)
Game.Prefabs.SpawnableBuildingData            5       m_ZonePrefab (Entity), m_Level (byte)
Game.Prefabs.BuildingData                     12      m_LotSize (int2), m_Flags (BuildingFlags, i32)
Game.Prefabs.BuildingExtensionData            21      m_Position (float3), m_LotSize (int2), m_External (bool)
Game.Prefabs.ObjectGeometryData               72      m_Bounds.min/max, m_Size, m_Pivot, m_LegSize (float3),
                                                      m_LegOffset (float2), m_Flags (byte), 其余 3 字节未解释
===========================================  ======  ======  ==========================================

不存盘（Empty，只能由其它组件重建）：``Game.Areas.Geometry``（中心/包围盒）、
``Game.Areas.SubArea``（由 ``Game.Serialization.SubAreaSystem`` 的 IL 可知：加载时对每个
含 ``Area``+``Owner`` 的区域，若其 owner 有 ``SubArea`` 缓冲区则追加该区域）、
``Game.Objects.SubObject``、``Game.Buildings.InstalledUpgrade``（用子实体的 ``Owner`` 反向重建）。
``Game.Prefabs.ServiceData``、``Game.Tools.Temp``、``Game.Common.Deleted`` 不在存档类型表中。
"""
from __future__ import annotations

import numpy as np

# -- 区域组件 ---------------------------------------------------------------

#: ``Game.Areas.Area``：只有 ``m_Flags``（AreaFlags：Complete=1, CounterClockwise=2,
#: NoTriangles=4, Slave=8）。上游导出器不读取该字段。
AREA = np.dtype([("flags", "u1")])

#: ``Game.Areas.Node`` 缓冲区元素：位置 + 高程。多边形顶点按缓冲区顺序排列。
AREA_NODE = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("elevation", "<f4")])

#: ``Game.Areas.District``：行政区策略位掩码（上游不读取，仅用于判定实体存在）。
DISTRICT = np.dtype([("option_mask", "<u4")])

#: ``Game.Areas.LeisureDistrict``：公园区的统计快照；本域只判断组件是否存在。
LEISURE_DISTRICT = np.dtype([
    (name, "<f4" if name in ("m_FairPrice", "m_AppealPoints")
     else "<u4" if name == "m_FirstVisitorFrame" else "<i4")
    for name in (
        "m_TargetEvents", "m_EnterEvents", "m_LeaveEvents", "m_LeaveBeforeEnterEvents",
        "m_LeaveReason_Default", "m_LeaveReason_VisitComplete", "m_LeaveReason_Death",
        "m_LeaveReason_HealthProblems", "m_LeaveReason_LeaveCity", "m_LeaveReason_GoSleep",
        "m_LeaveReason_GoWork", "m_LeaveReason_GoSchool", "m_LeaveReason_GoShopping",
        "m_LeaveReason_VisitRevert", "m_LeaveReason_InvalidDestination",
        "m_LeaveReason_LeisureTimeUp", "m_LeaveReason_ProviderFailed",
        "m_LeaveReason_NothingLeftToVisit", "m_LeaveReason_AmenitiesNotFound",
        "m_LeaveReason_RoundTripTooLong", "m_LeaveReason_BuildingsFull",
        "m_LeaveBeforeEnterReason_Default", "m_LeaveBeforeEnterReason_Death",
        "m_LeaveBeforeEnterReason_HealthProblems", "m_LeaveBeforeEnterReason_LeaveCity",
        "m_LeaveBeforeEnterReason_GoSleep", "m_LeaveBeforeEnterReason_GoWork",
        "m_LeaveBeforeEnterReason_GoSchool", "m_LeaveBeforeEnterReason_GoShopping",
        "m_LeaveBeforeEnterReason_VisitRevert", "m_LeaveBeforeEnterReason_InvalidDestination",
        "m_LeaveBeforeEnterReason_LeisureTimeUp", "m_LeaveBeforeEnterReason_ProviderFailed",
        "m_LeaveBeforeEnterReason_NothingLeftToVisit",
        "m_LeaveBeforeEnterReason_RoundTripTooLong", "m_TotalEntryFees", "m_FirstVisitorFrame",
        "m_FairPrice", "m_ProviderCount", "m_BaseLeisurePoints", "m_AppealPoints",
        "m_ZooBuildingCount", "m_AmusementBuildingCount", "m_NatureBuildingCount",
        "m_CityParkBuildingCount", "m_PointsPerVisit", "m_VisitLength", "m_OtherLeisurePoints",
    )
])

# -- 通用引用组件 -----------------------------------------------------------

#: ``Game.Common.Owner``：父实体（子对象、子区域、升级件、子车道等都用它指回宿主）。
OWNER = np.dtype([("owner", "<i4")])

#: ``Game.Prefabs.PrefabRef``：指向 prefab 实体（经 PrefabData 得到 PrefabID）。
PREFAB_REF = np.dtype([("prefab", "<i4")])

#: ``Game.Objects.Transform``：位置 + 旋转四元数。
TRANSFORM = np.dtype([("x", "<f4"), ("y", "<f4"), ("z", "<f4"),
                      ("qx", "<f4"), ("qy", "<f4"), ("qz", "<f4"), ("qw", "<f4")])

#: ``Game.Objects.Attached``：IL 只写 ``m_Parent`` 与 ``m_CurvePosition``（m_OldParent 不存）。
ATTACHED = np.dtype([("parent", "<i4"), ("curve_position", "<f4")])

#: ``Game.Buildings.TransportStation``：EnergyTypes.None == 0。
TRANSPORT_STATION = np.dtype([
    ("comfort_factor", "<f4"), ("loading_factor", "<f4"),
    ("car_refuel_types", "u1"), ("train_refuel_types", "u1"),
    ("watercraft_refuel_types", "u1"), ("aircraft_refuel_types", "u1"),
    ("flags", "u1"),
])

# -- Prefab 组件 ------------------------------------------------------------

#: ``Game.Prefabs.SchoolData``：``m_EducationLevel == 4`` 为大学（上游 → "campus"）。
SCHOOL_DATA = np.dtype([
    ("student_capacity", "<i4"), ("graduation_modifier", "<f4"),
    ("education_level", "u1"), ("student_wellbeing", "i1"), ("student_health", "i1"),
])

#: ``Game.Prefabs.ZoneData``：``Write<ZoneType>`` 写 2 字节；高度字段不序列化。
#: 夹具验证："Office High" = ``24 00 03 08``（AreaType=Industrial, ZoneFlags.Office）。
ZONE_DATA = np.dtype([("zone_type", "<u2"), ("area_type", "u1"), ("zone_flags", "u1")])

#: ``Game.Prefabs.SpawnableBuildingData``：生长建筑所属的分区 prefab。
SPAWNABLE_BUILDING_DATA = np.dtype([("zone_prefab", "<i4"), ("level", "u1")])

#: ``Game.Prefabs.BuildingData``：地块尺寸（格）+ 标志。
BUILDING_DATA = np.dtype([("lot_x", "<i4"), ("lot_y", "<i4"), ("flags", "<i4")])

#: ``Game.Prefabs.BuildingExtensionData``：``m_HasUndergroundElements`` 不序列化。
BUILDING_EXTENSION_DATA = np.dtype([
    ("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("lot_x", "<i4"), ("lot_y", "<i4"), ("external", "u1"),
])

#: ``Game.Prefabs.ObjectGeometryData``：本域只读 ``m_Size``（偏移 24）。
OBJECT_GEOMETRY_DATA = np.dtype({
    "names": ["bounds_min", "bounds_max", "size", "pivot", "leg_size", "leg_offset", "flags", "tail"],
    "formats": [("<f4", (3,)), ("<f4", (3,)), ("<f4", (3,)), ("<f4", (3,)), ("<f4", (3,)),
                ("<f4", (2,)), "u1", ("V", 3)],
    "offsets": [0, 12, 24, 36, 48, 60, 68, 69],
    "itemsize": 72,
})

# -- 枚举常量（Game.dll 元数据） --------------------------------------------

#: ``Game.Areas.AreaFlags``
AREA_FLAG_COMPLETE = 0x01
AREA_FLAG_COUNTER_CLOCKWISE = 0x02
AREA_FLAG_NO_TRIANGLES = 0x04
AREA_FLAG_SLAVE = 0x08

#: ``Game.Zones.AreaType``
ZONE_AREA_NONE = 0
ZONE_AREA_RESIDENTIAL = 1
ZONE_AREA_COMMERCIAL = 2
ZONE_AREA_INDUSTRIAL = 3

#: ``Game.Prefabs.ZoneFlags.Office``
ZONE_FLAG_OFFICE = 0x08

#: ``Game.Prefabs.SchoolData.m_EducationLevel``：大学。
EDUCATION_LEVEL_UNIVERSITY = 4

#: 上游 ``CellSizeMeters``：地块尺寸（格）→ 米。
CELL_SIZE_METERS = 8.0

__all__ = [
    "AREA", "AREA_NODE", "DISTRICT", "LEISURE_DISTRICT", "OWNER", "PREFAB_REF", "TRANSFORM",
    "ATTACHED", "TRANSPORT_STATION", "SCHOOL_DATA", "ZONE_DATA", "SPAWNABLE_BUILDING_DATA",
    "BUILDING_DATA", "BUILDING_EXTENSION_DATA", "OBJECT_GEOMETRY_DATA",
    "AREA_FLAG_COMPLETE", "AREA_FLAG_COUNTER_CLOCKWISE", "AREA_FLAG_NO_TRIANGLES", "AREA_FLAG_SLAVE",
    "ZONE_AREA_NONE", "ZONE_AREA_RESIDENTIAL", "ZONE_AREA_COMMERCIAL", "ZONE_AREA_INDUSTRIAL",
    "ZONE_FLAG_OFFICE", "EDUCATION_LEVEL_UNIVERSITY", "CELL_SIZE_METERS",
]
