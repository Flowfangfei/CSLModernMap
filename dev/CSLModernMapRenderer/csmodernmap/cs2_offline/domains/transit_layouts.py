"""公共交通域用到的组件 / Prefab 组件布局（numpy dtype）、枚举表与缓冲区解码。

布局依据
--------

逐实体记录的字段顺序与宽度由各类型 ``Serialize(IWriter)`` 的 IL 决定，
``Colossal.Serialization.Entities.BinaryWriter`` 的写法为：

- ``Write(Entity)``：写 ``Entity.Index`` 经 ``m_EntityTable`` 重映射后的 ``i32``；
  索引越界或版本不符时写 ``-1``（``Entity.Null`` 即为 ``-1``）。
- ``Write(枚举)``：读 ``value__`` 字段后按其**底层类型**宽度写出
  （``StopFlags``/``RouteFlags`` 为 ``i4`` → 4 B，``TransportLineFlags`` 为 ``u2`` → 2 B）。
- ``Write(bool)`` 1 B，``float3`` 12 B，``quaternion`` 16 B，``Color32`` 4×u1，
  ``float2`` 8 B。

数据验证（``tests/fixtures/saves/昭平 3.cok``，游戏 1.6.x 写出）
-----------------------------------------------------------------

===========================  ======  ===============================================
组件                          记录宽  验证
===========================  ======  ===============================================
``Game.Common.Owner``         4      48 waypoint + 48 segment + 66 stop 实体
``Game.Prefabs.PrefabRef``    4      滤波步长 4（核心层已解码）
``Game.Objects.Transform``    28     74 个站点
``Game.Objects.Attached``     8      仅 ``m_Parent`` + ``m_CurvePosition``（不写 ``m_OldParent``）
``Game.Buildings.Building``   13     ``Entity + f32 + u4 + BuildingFlags(u1)``
``Game.Routes.TransportStop`` 16     ``Entity + 2×f32 + StopFlags(i4)``
``Game.Routes.TransportLine`` 16     ``Entity + 2×f32 + TransportLineFlags(u2) + u2``
``Game.Routes.Color``         4      ``Color32``
``Game.Routes.Route``         8      ``RouteFlags(i4) + u4``
``Game.Routes.RouteNumber``   4
``Game.Routes.Waypoint``      4
``Game.Routes.Segment``       4
``Game.Routes.Connected``     4
``Game.Net.Edge``             8      网络域解码，此处只读端点
``Game.Net.Curve``            48     ``Bezier4x3``（``m_Length`` 不序列化；核心层滤波解码）
``Game.Net.Node``             28     核心层滤波解码
``Game.Pathfind.PathElement`` 变长   缓冲区，见下文；48 段 4652 个元素精确闭合（28312 B）
===========================  ======  ===============================================

**版本漂移**：本机 ``Game.dll``（2026-12-03 更新）已晚于写出夹具存档的游戏版本。
两版之间目前只观察到 ``Game.Prefabs.TransportType`` 与 ``Game.Vehicles.SizeClass``
的底层类型由 ``byte`` 变为 ``int``（``TransportStopData`` 记录 3 B → 6 B，
``TransportLineData`` 20 B → 26 B）。:func:`transport_line_data_dtype` 与
:func:`transport_stop_data_dtype` 按存档中**实际记录宽度**选择布局，未知宽度明确报错。

缓冲区
------

- ``Game.Routes.RouteWaypoint`` / ``RouteSegment`` / ``RouteVehicle`` /
  ``CurveElement`` 在类型表中 flags=1（**Empty**），不写块；游戏读档时由
  ``Game.Serialization.RouteWaypointJob`` / ``RouteSegmentJob`` 重建：
  对每个带 ``Waypoint``/``Segment`` + ``Owner`` 的实体 ``e``，
  取 ``owner = Owner(e).m_Owner``、``index = Waypoint(e).m_Index``，
  ``if (buffer.Length > index) buffer[index] = e;
  else { while (buffer.Length < index) buffer.Add(default); buffer.Add(e); }``。
  因此缓冲区长度 = ``max(index) + 1``，每个元素落在其 ``m_Index``，空位为 ``Entity.Null``。
  :func:`rebuild_owner_buffers` 复刻该规则。
- ``Game.Pathfind.PathElement`` 为非滤波缓冲区（flags=4）。
  ``SerializeBufferElementDataJob`` 在 ``stride == 0`` 分支里逐实体写
  ``Write(buffer.Length)`` 后紧跟 ``Write<T>(AsNativeArray)``（对 ``ISerializable``
  元素逐个调用 ``Serialize``），即布局为**逐实体交错**的
  ``[i32 count][count × 元素]``，而不是独立长度表。
  ``PathElement.Serialize`` 是变长编码::

      int2 v = TargetDelta == 0f ? 0 : (TargetDelta == 1f ? 1 : 2);
      Write(m_Target);                       // i32
      Write((byte)(v.x | (v.y << 4)));       // u1
      if (v.x == 2) Write(m_TargetDelta.x);  // f32
      if (v.y == 2) Write(m_TargetDelta.y);  // f32
      Write(m_Flags);                        // u1（PathElementFlags）

  :func:`decode_path_element_buffer` 按此解码并要求精确覆盖整块。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Iterable, NamedTuple

import numpy as np

from .. import CorruptSaveData, UnsupportedSaveFormat

#: ``Game.Prefabs.TransportType``，取自 ``Game.dll`` Constant 表；
#: 存档中 ``Bus=0``/``Train=1``/``Ship=4``/``Post=5``/``Airplane=7``/``Subway=8``/``Bicycle=12``
#: 均已由站点 Prefab 名称交叉验证。
TRANSPORT_TYPES: dict[str, int] = {
    "None": -1,
    "Bus": 0,
    "Train": 1,
    "Taxi": 2,
    "Tram": 3,
    "Ship": 4,
    "Post": 5,
    "Helicopter": 6,
    "Airplane": 7,
    "Subway": 8,
    "Rocket": 9,
    "Work": 10,
    "Ferry": 11,
    "Bicycle": 12,
    "Car": 13,
    "Count": 14,
}
TRANSPORT_TYPE_NAMES: dict[int, str] = {value: key for key, value in TRANSPORT_TYPES.items()}

#: ``Game.Vehicles.SizeClass``。
SIZE_CLASSES: dict[str, int] = {"Small": 0, "Medium": 1, "Large": 2, "Undefined": 3}

# ---------------------------------------------------------------- 逐实体记录 --

#: ``Game.Common.Owner``：``m_Owner``（IL：仅写 ``m_Owner``）。
OWNER = np.dtype([("m_Owner", "<i4")])
#: ``Game.Prefabs.PrefabRef``：``m_Prefab``。
PREFAB_REF = np.dtype([("m_Prefab", "<i4")])
#: ``Game.Objects.Transform``：``m_Position`` + ``m_Rotation``。
TRANSFORM = np.dtype([("m_Position", "<f4", (3,)), ("m_Rotation", "<f4", (4,))])
#: ``Game.Objects.Attached``：IL 只写 ``m_Parent``、``m_CurvePosition``（不写 ``m_OldParent``）。
ATTACHED = np.dtype([("m_Parent", "<i4"), ("m_CurvePosition", "<f4")])
#: ``Game.Buildings.Building``：``m_RoadEdge``、``m_CurvePosition``、``m_OptionMask``、``m_Flags``(u1)。
BUILDING = np.dtype([
    ("m_RoadEdge", "<i4"), ("m_CurvePosition", "<f4"), ("m_OptionMask", "<u4"), ("m_Flags", "u1"),
])
#: ``Game.Routes.TransportStop``：``m_AccessRestriction``、2×f32、``StopFlags``(i4)。
TRANSPORT_STOP = np.dtype([
    ("m_AccessRestriction", "<i4"), ("m_ComfortFactor", "<f4"),
    ("m_LoadingFactor", "<f4"), ("m_Flags", "<i4"),
])
#: ``Game.Routes.TransportLine``：``m_VehicleRequest``、2×f32、``TransportLineFlags``(u2)、``m_TicketPrice``(u2)。
TRANSPORT_LINE = np.dtype([
    ("m_VehicleRequest", "<i4"), ("m_VehicleInterval", "<f4"), ("m_UnbunchingFactor", "<f4"),
    ("m_Flags", "<u2"), ("m_TicketPrice", "<u2"),
])
#: ``Game.Routes.Color``：``UnityEngine.Color32``。
ROUTE_COLOR = np.dtype([("r", "u1"), ("g", "u1"), ("b", "u1"), ("a", "u1")])
#: ``Game.Routes.Route``：``RouteFlags``(i4) + ``m_OptionMask``(u4)。
ROUTE = np.dtype([("m_Flags", "<i4"), ("m_OptionMask", "<u4")])
ROUTE_NUMBER = np.dtype([("m_Number", "<i4")])
WAYPOINT = np.dtype([("m_Index", "<i4")])
SEGMENT = np.dtype([("m_Index", "<i4")])
CONNECTED = np.dtype([("m_Connected", "<i4")])

# ------------------------------------------------------------------ 网络只读 --

#: ``Game.Net.Edge``：``m_Start``、``m_End``。
NET_EDGE = np.dtype([("m_Start", "<i4"), ("m_End", "<i4")])
#: ``Game.Net.Curve``：只有 ``m_Bezier``（48 B）被序列化。
NET_CURVE = np.dtype([("m_Bezier", "<f4", (4, 3))])
#: ``Game.Net.Node``：``m_Position`` + ``m_Rotation``。
NET_NODE = np.dtype([("m_Position", "<f4", (3,)), ("m_Rotation", "<f4", (4,))])

# --------------------------------------------------------------- Prefab 组件 --

#: ``Game.Prefabs.TransportStationData``：2×f32 + 4×``EnergyTypes``(u1) = 12 B。
TRANSPORT_STATION_DATA = np.dtype([
    ("m_ComfortFactor", "<f4"), ("m_LoadingFactor", "<f4"),
    ("m_CarRefuelTypes", "u1"), ("m_TrainRefuelTypes", "u1"),
    ("m_WatercraftRefuelTypes", "u1"), ("m_AircraftRefuelTypes", "u1"),
])


def _enum_dtype(width: int) -> np.dtype:
    return np.dtype("<i4") if width == 4 else np.dtype("u1")


def transport_stop_data_dtype(record_size: int) -> np.dtype:
    """``Game.Prefabs.TransportStopData``：``m_TransportType``、``m_PassengerTransport``、
    ``m_CargoTransport``（IL 只写这三个字段）。

    记录宽 3 → ``TransportType`` 为 u1（1.6.x 存档实测）；6 → i4（当前 ``Game.dll``）。
    """
    if record_size == 3:
        enum = "u1"
    elif record_size == 6:
        enum = "<i4"
    else:
        raise UnsupportedSaveFormat(
            "Game.Prefabs.TransportStopData: 未知的记录宽度 "
            f"{record_size}（预期 3 或 6），存档版本可能尚不支持")
    return np.dtype([("m_TransportType", enum), ("m_PassengerTransport", "u1"),
                     ("m_CargoTransport", "u1")])


def transport_line_data_dtype(record_size: int) -> np.dtype:
    """``Game.Prefabs.TransportLineData``：IL 写 ``m_PathfindPrefab``、``m_TransportType``、
    3×f32、``m_PassengerTransport``、``m_CargoTransport``、``m_SizeClass``
    （不写 ``m_VehicleNotification``）。

    记录宽 20 → 两个枚举都是 u1（1.6.x 存档实测）；26 → 都是 i4（当前 ``Game.dll``）；
    23 → 一个 u1 一个 i4，无法判定，按不支持处理。
    """
    if record_size == 20:
        enum = "u1"
    elif record_size == 26:
        enum = "<i4"
    else:
        raise UnsupportedSaveFormat(
            "Game.Prefabs.TransportLineData: 未知的记录宽度 "
            f"{record_size}（预期 20 或 26），存档版本可能尚不支持")
    return np.dtype([
        ("m_PathfindPrefab", "<i4"), ("m_TransportType", enum),
        ("m_DefaultVehicleInterval", "<f4"), ("m_DefaultUnbunchingFactor", "<f4"),
        ("m_StopDuration", "<f4"), ("m_PassengerTransport", "u1"), ("m_CargoTransport", "u1"),
        ("m_SizeClass", enum),
    ])


# ------------------------------------------------------------------ 缓冲区 ----


class PathElement(NamedTuple):
    """``Game.Pathfind.PathElement`` 的解码结果；``m_TargetDelta`` 的分量缺省为 0 或 1。"""

    target: int
    target_delta_x: float
    target_delta_y: float
    flags: int


#: ``PathElement`` 在内存中的形状（仅用于合成测试与说明，不是存档布局）。
PATH_ELEMENT_MEMORY = np.dtype([
    ("m_Target", "<i4"), ("m_TargetDelta", "<f4", (2,)), ("m_Flags", "u1"),
])


def decode_path_element_buffer(raw: bytes, entity_count: int) -> list[list[PathElement]]:
    """解码非滤波缓冲区 ``Game.Pathfind.PathElement`` 的整块数据。

    布局（``SerializeBufferElementDataJob`` ``stride == 0`` 分支）：逐实体交错的
    ``[i32 count][count × PathElement.Serialize]``。要求恰好覆盖整块，否则抛出
    :class:`~csmodernmap.cs2_offline.CorruptSaveData`。
    """
    data = memoryview(raw)
    pos = 0
    total = len(data)
    result: list[list[PathElement]] = []
    for row in range(entity_count):
        if pos + 4 > total:
            raise CorruptSaveData(
                f"Game.Pathfind.PathElement: 实体 {row} 的元素计数越界（偏移 {pos}/{total}）")
        (count,) = np.frombuffer(data, dtype="<i4", count=1, offset=pos)
        pos += 4
        if count < 0:
            raise CorruptSaveData(
                f"Game.Pathfind.PathElement: 实体 {row} 的元素计数为负（{int(count)}）")
        elements: list[PathElement] = []
        for index in range(int(count)):
            if pos + 5 > total:
                raise CorruptSaveData(
                    f"Game.Pathfind.PathElement: 实体 {row} 元素 {index} 头部越界"
                    f"（偏移 {pos}/{total}）")
            target = int(np.frombuffer(data, dtype="<i4", count=1, offset=pos)[0])
            code = data[pos + 4]
            pos += 5
            low, high = code & 0x0F, code >> 4
            if low > 2 or high > 2:
                raise CorruptSaveData(
                    f"Game.Pathfind.PathElement: 实体 {row} 元素 {index} 的分量编码非法"
                    f"（code=0x{code:02x}）")
            delta_x = 0.0 if low == 0 else 1.0
            delta_y = 0.0 if high == 0 else 1.0
            if low == 2:
                if pos + 4 > total:
                    raise CorruptSaveData(
                        f"Game.Pathfind.PathElement: 实体 {row} 元素 {index} 的 x 分量越界")
                delta_x = float(np.frombuffer(data, dtype="<f4", count=1, offset=pos)[0])
                pos += 4
            if high == 2:
                if pos + 4 > total:
                    raise CorruptSaveData(
                        f"Game.Pathfind.PathElement: 实体 {row} 元素 {index} 的 y 分量越界")
                delta_y = float(np.frombuffer(data, dtype="<f4", count=1, offset=pos)[0])
                pos += 4
            if pos + 1 > total:
                raise CorruptSaveData(
                    f"Game.Pathfind.PathElement: 实体 {row} 元素 {index} 的标志越界")
            flags = data[pos]
            pos += 1
            elements.append(PathElement(target, delta_x, delta_y, flags))
        result.append(elements)
    if pos != total:
        raise CorruptSaveData(
            f"Game.Pathfind.PathElement: 缓冲区有 {total - pos} 字节未被元素覆盖"
            f"（已解码 {pos}/{total}）")
    return result


def rebuild_owner_buffers(items: Iterable[tuple[int, int, int]]) -> dict[int, list[int | None]]:
    """复刻 ``RouteWaypointJob`` / ``RouteSegmentJob``：按 Owner 重建缓冲区。

    ``items`` 为 ``(owner, index, entity)`` 三元组（owner 为线路实体索引，index 为
    ``Waypoint.m_Index`` / ``Segment.m_Index``）。返回 ``{owner: [entity | None, ...]}``，
    列表长度为 ``max(index) + 1``，空位为 ``None``（对应 ``default``/``Entity.Null``）。
    负的 ``index`` 在游戏里会让 ``buffer[index]`` 抛异常，这里视为损坏数据。
    """
    slots: dict[int, dict[int, int]] = defaultdict(dict)
    for owner, index, entity in items:
        if owner < 0:
            continue
        if index < 0:
            raise CorruptSaveData(
                f"RouteWaypoint/RouteSegment: 实体 {entity} 的 m_Index 为负（{index}），"
                f"owner={owner}")
        slots[owner][index] = entity
    result: dict[int, list[int | None]] = {}
    for owner in sorted(slots):
        mapping = slots[owner]
        length = max(mapping) + 1
        buffer: list[int | None] = [None] * length
        for index, entity in mapping.items():
            buffer[index] = entity
        result[owner] = buffer
    return result


__all__ = [
    "ATTACHED",
    "BUILDING",
    "CONNECTED",
    "NET_CURVE",
    "NET_EDGE",
    "NET_NODE",
    "OWNER",
    "PATH_ELEMENT_MEMORY",
    "PREFAB_REF",
    "PathElement",
    "ROUTE",
    "ROUTE_COLOR",
    "ROUTE_NUMBER",
    "SEGMENT",
    "SIZE_CLASSES",
    "TRANSPORT_LINE",
    "TRANSPORT_STATION_DATA",
    "TRANSPORT_STOP",
    "TRANSPORT_TYPE_NAMES",
    "TRANSPORT_TYPES",
    "TRANSFORM",
    "WAYPOINT",
    "decode_path_element_buffer",
    "rebuild_owner_buffers",
    "transport_line_data_dtype",
    "transport_stop_data_dtype",
]
