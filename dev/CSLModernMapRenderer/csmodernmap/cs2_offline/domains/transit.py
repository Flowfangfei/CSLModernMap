"""公共交通域：复刻 ``codemod/CS2/Systems/TransitExport.cs``。

逐行对应上游规则：

- ``CollectStops``：站点 = 含 ``PrefabRef`` + ``TransportStop`` + ``Transform`` 的实体，
  其 Prefab 必须带 ``TransportStopData``；类型由 Prefab 的 ``m_TransportType`` 决定。
  名称只认自定义名（游戏生成的名称不随存档保存）；地铁站台的模板名不作站名。
  车站分组沿 ``AccessRestriction`` → ``Attached.Parent`` → ``Owner`` 链查找带
  ``TransportStationData`` 的建筑。``network_node_id`` 沿归属链锚定到已导出的网络节点。
- ``CollectLinesAndRoutes``：线路 = 同时含 ``Color/Route/RouteNumber/RouteSegment/
  RouteVehicle/RouteWaypoint/TransportLine/PrefabRef`` 的实体；货运线路只计数。
  Waypoint/RouteSegment 缓冲区按 ``Owner`` 重建（见 ``transit_layouts``）。
  方向：首末站相同或存在收尾路段即为 ``loop``，否则 ``outbound``。
- ``ReadRoutePath``：``CurveElement`` 显示曲线不随存档保存（Empty），离线只能走
  ``Pathfind.PathElement`` 分支：每个指向带 ``Game.Net.Curve`` 实体的路径元素生成一条
  ``STOP_LINE`` 派生网络，几何为 ``Cs2Geometry.BuildPath(bezier, m_TargetDelta)``。
- 派生节点/网络的 id 与网络域的轨道叠加层共用 ``Cs2DerivedNetworkState`` 的负数计数器
  （从 -1 递减），节点按三位小数坐标键去重；网络域先于交通域运行，因此交通域需要
  通过 :class:`TransitOptions` 接续计数器与坐标键表。

离线差异（无法复刻的部分）：

- ``NameSystem.GetRenderedLabelName`` 会返回游戏生成的名称（``source="game"``），
  离线只有 ``NameSystem`` 段里的自定义名。
- 线路默认名来自本地化表 ``Assets.ROUTE_NAME[...]``，离线不可得；无自定义名时为空串。
- ``CurveElement`` 显示曲线为运行时数据，离线使用寻路曲线（与上游回退分支一致）。
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .. import CorruptSaveData, UnsupportedSaveFormat
from ..issues import DomainResult, IssueCollector
from ..names import CustomNames
from ..prefabs import PrefabCatalog
from ..savegame import ComponentBlock, SaveGameData
from .transit_layouts import (
    ATTACHED,
    BUILDING,
    CONNECTED,
    NET_CURVE,
    NET_EDGE,
    NET_NODE,
    OWNER,
    PATH_ELEMENT_MEMORY,
    PREFAB_REF,
    ROUTE,
    ROUTE_COLOR,
    ROUTE_NUMBER,
    SEGMENT,
    TRANSFORM,
    TRANSPORT_LINE,
    TRANSPORT_STATION_DATA,
    TRANSPORT_STOP,
    TRANSPORT_TYPE_NAMES,
    WAYPOINT,
    PathElement,
    decode_path_element_buffer,
    rebuild_owner_buffers,
    transport_line_data_dtype,
    transport_stop_data_dtype,
)

MAX_OWNER_HOPS = 8

EXPORTABLE_TYPES = frozenset({"Bus", "Ferry", "Train", "Tram", "Ship", "Subway"})

PREFAB_REF_NAME = "Game.Prefabs.PrefabRef"
OWNER_NAME = "Game.Common.Owner"
TRANSFORM_NAME = "Game.Objects.Transform"
ATTACHED_NAME = "Game.Objects.Attached"
BUILDING_NAME = "Game.Buildings.Building"
TRANSPORT_STOP_NAME = "Game.Routes.TransportStop"
TRANSPORT_LINE_NAME = "Game.Routes.TransportLine"
COLOR_NAME = "Game.Routes.Color"
ROUTE_NAME = "Game.Routes.Route"
ROUTE_NUMBER_NAME = "Game.Routes.RouteNumber"
ROUTE_WAYPOINT_NAME = "Game.Routes.RouteWaypoint"
ROUTE_SEGMENT_NAME = "Game.Routes.RouteSegment"
ROUTE_VEHICLE_NAME = "Game.Routes.RouteVehicle"
WAYPOINT_NAME = "Game.Routes.Waypoint"
SEGMENT_NAME = "Game.Routes.Segment"
CONNECTED_NAME = "Game.Routes.Connected"
TAXI_STAND_NAME = "Game.Routes.TaxiStand"
CURVE_ELEMENT_NAME = "Game.Routes.CurveElement"
PATH_ELEMENT_NAME = "Game.Pathfind.PathElement"
OUTSIDE_CONNECTION_NAME = "Game.Objects.OutsideConnection"
NET_EDGE_NAME = "Game.Net.Edge"
NET_CURVE_NAME = "Game.Net.Curve"
NET_NODE_NAME = "Game.Net.Node"
NET_MARKER_NAME = "Game.Net.Marker"
WATERWAY_DATA_NAME = "Game.Prefabs.WaterwayData"
TRANSPORT_LINE_DATA_NAME = "Game.Prefabs.TransportLineData"
TRANSPORT_STOP_DATA_NAME = "Game.Prefabs.TransportStopData"
TRANSPORT_STATION_DATA_NAME = "Game.Prefabs.TransportStationData"
CUSTOM_NAME = "Game.UI.CustomName"
DELETED_NAME = "Game.Common.Deleted"
TEMP_NAME = "Game.Tools.Temp"

#: 上游线路查询的全部组件（含 Empty 类型，它们仍列在原型的序列化器表中）。
LINE_COMPONENTS = (
    COLOR_NAME, PREFAB_REF_NAME, ROUTE_NAME, ROUTE_NUMBER_NAME, ROUTE_SEGMENT_NAME,
    ROUTE_VEHICLE_NAME, ROUTE_WAYPOINT_NAME, TRANSPORT_LINE_NAME,
)

_F32 = np.float32


# ====================================================================== 选项 ==


@dataclass(frozen=True)
class TransitOptions:
    """网络域向交通域传递的共享状态。

    - ``node_ids`` / ``network_ids``：网络域**实际导出**的节点与网络实体索引
      （对应上游 ``exportedNodes`` / ``exportedNetworks``）。缺省时节点取全部含
      ``Game.Net.Node`` 的实体（与上游 ``AppendNodes`` 一致），网络取两端点均为节点且
      带 ``Game.Net.Curve`` 的边（上游还要求横断面类型非空且中心线点数 ≥ 2，
      该判定属于网络域，故只能近似）。
    - ``derived_node_keys`` / ``next_node_id`` / ``next_network_id``：
      ``Cs2DerivedNetworkState`` 在网络域添加轨道叠加层之后的坐标键表与计数器，
      交通域从中继续分配负数 id，避免与轨道叠加层冲突。
    """

    node_ids: Iterable[int] | None = None
    network_ids: Iterable[int] | None = None
    derived_node_keys: Mapping[str, int] = field(default_factory=dict)
    next_node_id: int = -1
    next_network_id: int = -1


def _as_options(options: TransitOptions | Mapping[str, Any] | None) -> TransitOptions:
    if options is None:
        return TransitOptions()
    if isinstance(options, TransitOptions):
        return options
    if isinstance(options, Mapping):
        # 组装层会向所有域传递通用键（城市名等）；这里只取本域关心的字段。
        allowed = TransitOptions.__dataclass_fields__
        return TransitOptions(**{key: value for key, value in options.items() if key in allowed})
    raise TypeError(f"options 必须是 TransitOptions、Mapping 或 None，而不是 {type(options)!r}")


# ================================================================== 纯函数 ====


def map_stop_kind(transport_type: int) -> str:
    """上游 ``MapStopKind``：``TransportType`` → CMM ``StopKind``/``TransitKind``。"""
    names = {
        0: "BUS", 3: "TRAM", 8: "METRO", 1: "TRAIN", 4: "SHIP", 11: "FERRY",
        7: "AIRPLANE", 6: "HELICOPTER",
    }
    return names.get(int(transport_type), "OTHER")


def map_line_type_keyword(transport_type: int) -> str:
    """上游 ``MapLineTypeKeyword``：``TransportType`` → ``source_raw`` 关键字。"""
    names = {
        0: "Bus", 3: "Tram", 8: "Metro", 1: "Train", 4: "Ship", 11: "Ferry",
        7: "Airplane", 6: "Helicopter",
    }
    return names.get(int(transport_type), "")


def build_route_intervals(
    stop_waypoints: Sequence[int], waypoint_count: int, closed: bool,
) -> list[tuple[int, int, list[int]]]:
    """复刻 ``TransitRouteIntervals.Build``。

    以原始 waypoint 下标划分停靠区间，重复停靠保留独立序号。返回
    ``(from, to, segment_indices)``；``closed`` 且停靠数大于 1 时追加收尾区间。
    """
    result: list[tuple[int, int, list[int]]] = []
    count = max(0, len(stop_waypoints) - 1) + (1 if closed and len(stop_waypoints) > 1 else 0)
    for i in range(count):
        next_index = (i + 1) % len(stop_waypoints)
        end = stop_waypoints[next_index] + (waypoint_count if next_index == 0 else 0)
        indices = [index % waypoint_count for index in range(stop_waypoints[i], end)]
        result.append((i, next_index, indices))
    return result


def classify_route(
    stop_ids: Sequence[int], segment_indices: Iterable[int], waypoint_count: int,
) -> tuple[bool, bool, bool]:
    """上游的方向判定：返回 ``(repeated_first, closes_route, is_closed)``。"""
    repeated_first = len(stop_ids) > 1 and stop_ids[0] == stop_ids[-1]
    closes_route = len(stop_ids) > 1 and (waypoint_count - 1) in set(segment_indices)
    return repeated_first, closes_route, repeated_first or closes_route


def format_float(value: Any) -> float:
    """上游 ``CmmJson.FormatFloat``（``"0.###"``）：保留至多三位小数，拒绝非有限值。"""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"Exported numeric values must be finite: {number}")
    number = round(number, 3)
    return 0.0 if number == 0 else number


def coordinate_key(position: Sequence[float]) -> str:
    """上游 ``Cs2DerivedNetworkState.CoordinateKey``：三位小数的 ``x|y|z``。

    ``FormatCoordinate`` 先把绝对值小于 0.0005 的分量归零，再按 ``"0.000"`` 格式化。
    """
    parts = []
    for value in position:
        number = float(value)
        if abs(number) < 0.0005:
            number = 0.0
        parts.append(f"{number:.3f}")
    return "|".join(parts)


# ================================================================== 几何 ======
# 复刻 Cs2Geometry.BuildPath / Trim / Interpolate / IsStraightLine 与
# Colossal.Mathematics.MathUtils.Position / Length(Bezier4x3) / Line / Distance(Line2)。
# 全部按 float32 运算并保持与 IL 相同的运算顺序，输出最终由 CMM 四舍五入到毫米。


def _bezier_positions(curve: np.ndarray, ts: np.ndarray) -> np.ndarray:
    """``MathUtils.Position(Bezier4x3, t)`` 的向量化版本，返回 ``(len(ts), 3)``。"""
    t = ts.astype(np.float32)
    s = _F32(1) - t
    three_t = _F32(3) * t
    w0 = s * s * s
    w1 = three_t * s * s
    w2 = three_t * t * s
    w3 = t * t * t
    a, b, c, d = (curve[i].astype(np.float32) for i in range(4))
    return ((a * w0[:, None] + b * w1[:, None]) + c * w2[:, None]) + d * w3[:, None]


def bezier_position(curve: np.ndarray, t: float) -> np.ndarray:
    return _bezier_positions(np.asarray(curve, dtype=np.float32), np.array([t], dtype=np.float32))[0]


def bezier_length(curve: np.ndarray) -> np.float32:
    """``MathUtils.Length(Bezier4x3)``：16 段折线长度。"""
    curve = np.asarray(curve, dtype=np.float32)
    samples = _bezier_positions(curve, np.arange(1, 17, dtype=np.float32) / _F32(16))
    previous = curve[0].astype(np.float32)
    total = _F32(0)
    for position in samples:
        delta = position - previous
        total = _F32(total + _F32(np.sqrt(delta[0] * delta[0] + delta[1] * delta[1] + delta[2] * delta[2])))
        previous = position
    return total


def trim_bezier(curve: np.ndarray, t0: float, t1: float) -> np.ndarray:
    """上游 ``Cs2Geometry.Trim``（与 ``MathUtils.Trim`` 等价）。"""
    curve = np.asarray(curve, dtype=np.float32)
    t0 = _F32(t0)
    t1 = _F32(t1)
    u0 = _F32(1) - t0
    u1 = _F32(1) - t1
    a, b, c, d = curve
    q1 = u0 * u0 * u0 * a + _F32(3) * t0 * u0 * u0 * b + _F32(3) * t0 * t0 * u0 * c + t0 * t0 * t0 * d
    q2 = (u0 * u0 * u1 * a + (_F32(2) * t0 * u0 * u1 + t1 * u0 * u0) * b
          + (_F32(2) * t0 * t1 * u0 + t0 * t0 * u1) * c + t0 * t0 * t1 * d)
    q3 = (u0 * u1 * u1 * a + (_F32(2) * t1 * u0 * u1 + t0 * u1 * u1) * b
          + (_F32(2) * t0 * t1 * u1 + t1 * t1 * u0) * c + t0 * t1 * t1 * d)
    q4 = u1 * u1 * u1 * a + _F32(3) * t1 * u1 * u1 * b + _F32(3) * t1 * t1 * u1 * c + t1 * t1 * t1 * d
    return np.stack([q1, q2, q3, q4]).astype(np.float32)


def _point_segment_distance_2d(a: np.ndarray, b: np.ndarray, point: np.ndarray) -> np.float32:
    """``MathUtils.Distance(Line2, float2)``：点到线段的最短距离（直线段的 16 段
    折线近似与解析解相同）。"""
    direction = (b - a).astype(np.float32)
    length_sq = _F32(direction[0] * direction[0] + direction[1] * direction[1])
    if length_sq == 0:
        t = _F32(0)
    else:
        offset = (point - a).astype(np.float32)
        t = _F32(_F32(offset[0] * direction[0] + offset[1] * direction[1]) / length_sq)
        t = _F32(min(max(t, _F32(0)), _F32(1)))
    closest = a + t * direction
    delta = (point - closest).astype(np.float32)
    return _F32(np.sqrt(delta[0] * delta[0] + delta[1] * delta[1]))


def is_straight_line(curve: np.ndarray, threshold: float) -> bool:
    """上游 ``IsStraightLine``：控制点 b、c 到弦 ad 的 XZ 距离都不超过阈值。"""
    curve = np.asarray(curve, dtype=np.float32)
    line_a = curve[0][[0, 2]]
    line_d = curve[3][[0, 2]]
    limit = _F32(threshold)
    return (bool(_point_segment_distance_2d(line_a, line_d, curve[1][[0, 2]]) <= limit)
            and bool(_point_segment_distance_2d(line_a, line_d, curve[2][[0, 2]]) <= limit))


def _add_distinct(points: list[np.ndarray], point: np.ndarray) -> None:
    if not points or not np.array_equal(points[-1], point):
        points.append(point)


def interpolate_bezier(
    curve: np.ndarray, threshold: float, gap: float, include_last: bool,
) -> list[np.ndarray]:
    """上游 ``Cs2Geometry.Interpolate``：直线取两端点，否则按 ``gap`` 等参数采样。"""
    curve = np.asarray(curve, dtype=np.float32)
    points: list[np.ndarray] = []
    if is_straight_line(curve, threshold):
        _add_distinct(points, curve[0])
        if include_last:
            _add_distinct(points, curve[3])
        return points
    sections = int(math.ceil(float(_F32(bezier_length(curve) / _F32(gap)))))
    steps = sections + 1
    # 上游循环 i = 0 .. sections+1；不含末点时在 i == sections+1 处 break。
    count = steps + 1 if include_last else steps
    ts = np.arange(count, dtype=np.float32) / _F32(steps)
    for position in _bezier_positions(curve, ts):
        _add_distinct(points, position)
    return points


def build_path(curve: np.ndarray, target_delta_x: float, target_delta_y: float) -> list[np.ndarray]:
    """上游 ``Cs2Geometry.BuildPath``：``Trim(curve, delta.x, delta.y)`` 后以 2 m / 4 m 采样。"""
    trimmed = trim_bezier(curve, target_delta_x, target_delta_y)
    return interpolate_bezier(trimmed, 2.0, 4.0, True)


# ============================================================== 派生状态 ======


class DerivedState:
    """``Cs2DerivedNetworkState`` 中与路径段相关的部分（节点去重 + 负数 id）。"""

    def __init__(self, node_keys: Mapping[str, int] | None = None, next_node_id: int = -1,
                 next_network_id: int = -1) -> None:
        self._node_ids: dict[str, int] = dict(node_keys or {})
        self._nodes: list[tuple[int, tuple[float, float, float]]] = []
        self._networks: list[dict[str, Any]] = []
        self.next_node_id = int(next_node_id)
        self.next_network_id = int(next_network_id)

    @property
    def node_count(self) -> int:
        return len(self._nodes)

    @property
    def network_count(self) -> int:
        return len(self._networks)

    def get_node_id(self, position: Sequence[float]) -> int:
        key = coordinate_key(position)
        existing = self._node_ids.get(key)
        if existing is not None:
            return existing
        node_id = self.next_node_id
        self.next_node_id -= 1
        self._node_ids[key] = node_id
        self._nodes.append((node_id, tuple(float(v) for v in position)))
        return node_id

    def add_route_segment(self, source_entity: int, transit_kind: str,
                          points: Sequence[Sequence[float]]) -> int:
        """``AddRouteSegment``：少于两个点的路径段返回 0（上游视为未生成）。"""
        if points is None or len(points) < 2:
            return 0
        start_id = self.get_node_id(points[0])
        end_id = self.get_node_id(points[-1])
        network_id = self.next_network_id
        self.next_network_id -= 1
        self._networks.append({
            "id": network_id,
            "source_entity": int(source_entity),
            "role": "route_path",
            "kind": "STOP_LINE",
            "mode": "GROUND",
            "transit_kind": transit_kind,
            "start_id": start_id,
            "end_id": end_id,
            "points": [tuple(float(v) for v in point) for point in points],
        })
        return network_id

    def nodes_payload(self) -> list[dict[str, Any]]:
        return [{
            "id": node_id,
            "pos": _vec3(position),
            "mode_hint": "GROUND",
            "station_service": None,
            "source_raw": "derived",
        } for node_id, position in self._nodes]

    def networks_payload(self) -> list[dict[str, Any]]:
        payload = []
        for item in self._networks:
            payload.append({
                "id": item["id"],
                "kind": item["kind"],
                "start_id": item["start_id"],
                "end_id": item["end_id"],
                "geometry": {"points": [_vec3(point) for point in item["points"]]},
                "mode": item["mode"],
                "width": 0.0,
                "lane_summary": None,
                "transit_for": item["transit_kind"],
                "path_segment_ids": [],
                "platform": False,
                "name": "",
                "display_name": "",
                "source_raw": item["role"],
            })
        return payload

    def derived_networks(self) -> dict[str, dict[str, Any]]:
        """``BuildDerivedNetworksJson`` 中由交通域产生的条目（``route_path``）。"""
        return {
            str(item["id"]): {
                "source_entity": item["source_entity"],
                "role": item["role"],
                "mode": item["transit_kind"],
            } for item in self._networks
        }


def _vec3(position: Sequence[float]) -> dict[str, float]:
    return {"x": format_float(position[0]), "y": format_float(position[1]),
            "z": format_float(position[2])}


# ============================================================== 问题收集 ======


class _GroupedIssues:
    """上游 ``CmmIssueCollector.WarnGrouped``：同 ``(code, reason)`` 合并为一条，
    消息附出现次数与前三个示例；保持首次出现的顺序。"""

    def __init__(self) -> None:
        self._entries: list[dict[str, Any]] = []
        self._by_key: dict[tuple[str, str], dict[str, Any]] = {}

    def warn_grouped(self, code: str, reason: str, example: str,
                     refs: tuple[tuple[str, int], ...] = ()) -> None:
        key = (code, reason)
        entry = self._by_key.get(key)
        if entry is None:
            entry = {"code": code, "reason": reason, "occurrences": 0, "examples": [], "refs": []}
            self._by_key[key] = entry
            self._entries.append(entry)
        entry["occurrences"] += 1
        if len(entry["examples"]) < 3:
            entry["examples"].append(example)
            entry["refs"].extend(refs)

    def warn(self, code: str, message: str, refs: tuple[tuple[str, int], ...] = ()) -> None:
        self._entries.append({"code": code, "message": message, "refs": list(refs)})

    def error(self, code: str, message: str, refs: tuple[tuple[str, int], ...] = ()) -> None:
        self._entries.append({"code": code, "message": message, "refs": list(refs), "severity": "error"})

    def flush(self, issues: IssueCollector) -> None:
        for entry in self._entries:
            refs = tuple(entry.get("refs", []))
            if "severity" in entry:
                issues.error(entry["code"], entry["message"], *refs)
            elif "reason" in entry:
                text = (f"{entry['reason']} ({entry['occurrences']} occurrences). "
                        "Examples: " + "; ".join(entry["examples"]))
                issues.warn(entry["code"], text, *refs)
            else:
                issues.warn(entry["code"], entry["message"], *refs)


# ================================================================ 组件读取 =====


class _Components:
    """按原型缓存解码后的组件数组；``None`` 表示该原型没有此组件。"""

    def __init__(self, save: SaveGameData) -> None:
        self._save = save
        self._indices: dict[str, int | None] = {}
        self._blocks: dict[int, dict[str, ComponentBlock]] = {}
        self._arrays: dict[tuple[int, str], np.ndarray | None] = {}

    def index(self, name: str) -> int | None:
        if name not in self._indices:
            try:
                self._indices[name] = self._save.component_index(name)
            except KeyError:
                self._indices[name] = None
        return self._indices[name]

    def blocks(self, archetype: int) -> dict[str, ComponentBlock]:
        cached = self._blocks.get(archetype)
        if cached is None:
            cached = self._save.archetype_blocks(archetype)
            self._blocks[archetype] = cached
        return cached

    def _archetype(self, entity: int, context: str) -> int:
        if not 0 <= entity < self._save.entity_count:
            raise CorruptSaveData(f"{context}: 实体索引 {entity} 越界")
        return self._save.archetype_of(entity)

    def has(self, entity: int, name: str) -> bool:
        if entity is None or entity < 0:
            return False
        index = self.index(name)
        if index is None:
            return False
        return self._save.archetypes[self._archetype(entity, name)].has(index)

    def block(self, entity: int, name: str) -> ComponentBlock | None:
        if entity is None or entity < 0:
            return None
        return self.blocks(self._archetype(entity, name)).get(name)

    def array(self, archetype: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        key = (archetype, name)
        if key in self._arrays:
            return self._arrays[key]
        block = self.blocks(archetype).get(name)
        if block is None:
            self._arrays[key] = None
            return None
        block.require()
        try:
            records = block.records(dtype)
        except ValueError as error:
            raise CorruptSaveData(f"原型 {archetype} {name}: {error}") from None
        entity_count = self._save.archetypes[archetype].entity_count
        if block.enabled is None:
            full = records
        else:
            full = np.zeros(entity_count, dtype=dtype)
            full[block.active_rows(entity_count)] = records
        self._arrays[key] = full
        return full

    def record(self, entity: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        if entity is None or entity < 0:
            return None
        archetype = self._archetype(entity, name)
        array = self.array(archetype, name, dtype)
        if array is None:
            return None
        return array[entity - self._save.archetypes[archetype].entity_start]


# ================================================================ 上下文 =======


@dataclass
class _StopRecord:
    id: int
    network_node_id: int | None
    kind: str
    name_text: str
    name_source: str
    position: np.ndarray
    source_raw: str
    serving_line_ids: list[int] = field(default_factory=list)
    station_group: int | None = None
    station_group_source: str | None = None
    name_kind: str = "unknown"
    name_entity_id: int = 0


class _Context:
    def __init__(self, save: SaveGameData, catalog: PrefabCatalog, names: CustomNames,
                 options: TransitOptions) -> None:
        self.save = save
        self.catalog = catalog
        self.names = names
        self.components = _Components(save)
        self.grouped = _GroupedIssues()
        self.derived = DerivedState(options.derived_node_keys, options.next_node_id,
                                    options.next_network_id)
        self._excluded = {index for index in (
            self.components.index(DELETED_NAME), self.components.index(TEMP_NAME))
            if index is not None}
        self.node_ids: frozenset[int] = self._resolve_node_ids(options.node_ids)
        self.network_ids: frozenset[int] = self._resolve_network_ids(options.network_ids)
        self._prefab_arrays: dict[tuple[int, str], np.ndarray] = {}
        self._path_elements: dict[int, list[list[PathElement]]] = {}

    # -- 实体集合 ---------------------------------------------------------

    def _living_archetypes(self, *names: str) -> list[int]:
        try:
            candidates = self.save.archetypes_with(*names)
        except KeyError as error:
            raise UnsupportedSaveFormat(
                f"存档缺少公共交通所需的组件类型（{error}），可能是不支持的游戏版本") from None
        result = []
        for archetype in candidates:
            if any(self.save.archetypes[archetype].has(index) for index in self._excluded):
                continue
            result.append(archetype)
        return result

    def _resolve_node_ids(self, node_ids: Iterable[int] | None) -> frozenset[int]:
        if node_ids is not None:
            return frozenset(int(value) for value in node_ids)
        members: set[int] = set()
        for archetype in self._living_archetypes(NET_NODE_NAME):
            arch = self.save.archetypes[archetype]
            members.update(range(arch.entity_start, arch.entity_end))
        return frozenset(members)

    def _resolve_network_ids(self, network_ids: Iterable[int] | None) -> frozenset[int]:
        """默认近似的 ``exportedNetworks``：带 ``Game.Net.Curve`` 且两端点均为已导出节点的边，
        再排除 ``Game.Net.Marker`` 与 Prefab 含 ``WaterwayData`` 的边
        （对应上游 ``GetNetworkKind`` 对标记物与水道返回 null）。

        上游还依据横断面 Prefab（不在存档中）排除空域、管线等并要求中心线点数 ≥ 2，
        这些判定属于网络域；需要精确结果时应由网络域通过 ``TransitOptions.network_ids``
        传入其实际导出集合。
        """
        if network_ids is not None:
            return frozenset(int(value) for value in network_ids)
        members: set[int] = set()
        marker_index = self.components.index(NET_MARKER_NAME)
        for archetype in self._living_archetypes(NET_EDGE_NAME, NET_CURVE_NAME):
            arch = self.save.archetypes[archetype]
            if marker_index is not None and arch.has(marker_index):
                continue
            edges = self.components.array(archetype, NET_EDGE_NAME, NET_EDGE)
            refs = self.components.array(archetype, PREFAB_REF_NAME, PREFAB_REF)
            for row, edge in enumerate(edges):
                entity = arch.entity_start + row
                if int(edge["m_Start"]) not in self.node_ids or int(edge["m_End"]) not in self.node_ids:
                    continue
                prefab = int(refs[row]["m_Prefab"]) if refs is not None else -1
                if prefab >= 0 and self.prefab_has(prefab, WATERWAY_DATA_NAME):
                    continue
                members.add(entity)
        return frozenset(members)

    # -- 组件访问 ---------------------------------------------------------

    def has(self, entity: int, name: str) -> bool:
        return self.components.has(entity, name)

    def record(self, entity: int, name: str, dtype: np.dtype) -> np.ndarray | None:
        return self.components.record(entity, name, dtype)

    def prefab_record(self, prefab_entity: int, name: str, dtype_fn) -> np.ndarray | None:
        prefab_id = self.catalog.prefab_id_of(prefab_entity)
        if prefab_id is None:
            return None
        block = self.catalog.component(prefab_id, name)
        if block is None:
            return None
        entity = self.catalog.entity_of(prefab_id)
        if entity is None:
            return None
        archetype = self.save.archetype_of(entity)
        key = (archetype, name)
        array = self._prefab_arrays.get(key)
        if array is None:
            block.require()
            dtype = dtype_fn(block.record_size)
            try:
                records = block.records(dtype)
            except ValueError as error:
                raise CorruptSaveData(f"Prefab {prefab_id} {name}: {error}") from None
            entity_count = self.save.archetypes[archetype].entity_count
            if block.enabled is None:
                array = records
            else:
                array = np.zeros(entity_count, dtype=dtype)
                array[block.active_rows(entity_count)] = records
            self._prefab_arrays[key] = array
        return array[entity - self.save.archetypes[archetype].entity_start]

    def prefab_has(self, prefab_entity: int, name: str) -> bool:
        prefab_id = self.catalog.prefab_id_of(prefab_entity) if prefab_entity >= 0 else None
        return prefab_id is not None and self.catalog.has(prefab_id, name)

    def prefab_name(self, prefab_entity: int) -> str:
        return self.catalog.name_of(prefab_entity)

    def path_elements(self, segment: int) -> list[PathElement]:
        archetype = self.save.archetype_of(segment)
        cache = self._path_elements.get(archetype)
        if cache is None:
            block = self.components.blocks(archetype).get(PATH_ELEMENT_NAME)
            if block is None:
                cache = None
            elif block.decoded:
                raise UnsupportedSaveFormat(
                    "Game.Pathfind.PathElement: 缓冲区已被核心层按定长元素解码，"
                    "但该元素是变长序列化，需保留原始字节")
            else:
                cache = decode_path_element_buffer(
                    block.raw, self.save.archetypes[archetype].entity_count)
            self._path_elements[archetype] = cache
        if cache is None:
            return []
        return cache[segment - self.save.archetypes[archetype].entity_start]

    # -- 名称 -------------------------------------------------------------

    def resolve_entity_name(self, entity: int | None) -> tuple[str, str]:
        """上游 ``ResolveEntityName``：离线只有 NameSystem 段中的自定义名。"""
        if entity is None or entity < 0:
            return "", "empty"
        rendered = self.names.get(entity)
        if rendered:
            return rendered, "custom" if self.has(entity, CUSTOM_NAME) else "game"
        generated = self.generated_name(entity)
        if generated:
            return generated, "game"
        return "", "empty"

    def generated_name(self, entity: int) -> str:
        """游戏生成名（车站、线路）；没有名称表或无记录时为空串。"""
        generated = getattr(self, "generated_names", None)
        if generated is None:
            return ""
        for records in ("stop_records", "line_records"):
            record = getattr(generated, records)().get(entity)
            if record and record.get("name"):
                return str(record["name"])
        return ""


# ================================================================ 站点 =======


def _is_station_building(ctx: _Context, entity: int | None) -> bool:
    if entity is None or entity < 0:
        return False
    if not ctx.has(entity, PREFAB_REF_NAME) or not ctx.has(entity, BUILDING_NAME):
        return False
    return ctx.prefab_has(_entity_ref(ctx, entity, PREFAB_REF_NAME), TRANSPORT_STATION_DATA_NAME)


def _entity_ref(ctx: _Context, entity: int, name: str) -> int:
    record = ctx.record(entity, name, PREFAB_REF)
    if record is None:
        return -1
    return int(record["m_Prefab"])


def resolve_station_group(ctx: _Context, stop: int) -> tuple[int | None, str | None]:
    """上游 ``ResolveStationGroup``：AccessRestriction → Attached.Parent → Owner 链。"""
    restriction = int(ctx.record(stop, TRANSPORT_STOP_NAME, TRANSPORT_STOP)["m_AccessRestriction"])
    if _is_station_building(ctx, restriction):
        return restriction, "AccessRestriction"
    current: int | None = stop
    for _ in range(MAX_OWNER_HOPS):
        parent = -1
        if ctx.has(current, ATTACHED_NAME):
            parent = int(ctx.record(current, ATTACHED_NAME, ATTACHED)["m_Parent"])
        if _is_station_building(ctx, parent):
            return parent, "Parent"
        current = (int(ctx.record(current, OWNER_NAME, OWNER)["m_Owner"])
                   if ctx.has(current, OWNER_NAME) else -1)
        if current < 0:
            break
        if _is_station_building(ctx, current):
            return current, "Owner"
    return None, None


def anchor_to_network_node(ctx: _Context, stop: int) -> tuple[int | None, str | None]:
    """上游 ``AnchorToNetworkNode``：沿归属链锚定已导出网络节点（不查找最近节点）。"""
    source: str | None = None
    current: int | None = stop
    for hop in range(MAX_OWNER_HOPS):
        edge = -1
        curve_position = 0.0
        if ctx.has(current, BUILDING_NAME):
            building = ctx.record(current, BUILDING_NAME, BUILDING)
            if int(building["m_RoadEdge"]) >= 0:
                edge = int(building["m_RoadEdge"])
                curve_position = float(building["m_CurvePosition"])
                source = "self_building" if hop == 0 else "owner_building"
        if edge < 0 and ctx.has(current, ATTACHED_NAME):
            attached = ctx.record(current, ATTACHED_NAME, ATTACHED)
            parent = int(attached["m_Parent"])
            if parent >= 0 and parent in ctx.network_ids:
                edge = parent
                curve_position = float(attached["m_CurvePosition"])
                source = "attached_edge"
        if edge >= 0 and edge in ctx.network_ids:
            edge_data = ctx.record(edge, NET_EDGE_NAME, NET_EDGE)
            if edge_data is not None:
                node = int(edge_data["m_End"] if curve_position >= 0.5 else edge_data["m_Start"])
                if node >= 0 and node in ctx.node_ids:
                    return node, source
        if not ctx.has(current, OWNER_NAME):
            break
        owner = int(ctx.record(current, OWNER_NAME, OWNER)["m_Owner"])
        if owner < 0 or owner == current:
            break
        current = owner
    return None, None


def _collect_stops(ctx: _Context) -> list[_StopRecord]:
    records: list[_StopRecord] = []
    for archetype in ctx._living_archetypes(PREFAB_REF_NAME, TRANSPORT_STOP_NAME, TRANSFORM_NAME):
        arch = ctx.save.archetypes[archetype]
        for row in range(arch.entity_count):
            entity = arch.entity_start + row
            prefab = _entity_ref(ctx, entity, PREFAB_REF_NAME)
            if prefab < 0 or not ctx.prefab_has(prefab, TRANSPORT_STOP_DATA_NAME):
                continue
            stop_data = ctx.prefab_record(prefab, TRANSPORT_STOP_DATA_NAME, transport_stop_data_dtype)
            kind = map_stop_kind(int(stop_data["m_TransportType"]))
            source_raw = ctx.prefab_name(prefab)

            node, _ = anchor_to_network_node(ctx, entity)
            name_text, name_source = ctx.resolve_entity_name(entity)
            station_group, group_source = resolve_station_group(ctx, entity)
            name_entity = entity
            name_kind = "template" if kind == "METRO" else "unknown"
            if name_source == "custom":
                name_kind = "station"
            elif station_group is not None:
                group_name, group_source_name = ctx.resolve_entity_name(station_group)
                if group_name.strip():
                    name_text = group_name
                    name_source = group_source_name
                    name_kind = "station"
                    name_entity = station_group
            if name_kind == "template" or not name_text.strip():
                name_text, name_source = "", "empty"
                ctx.grouped.warn(
                    "TRANSIT_STOP_NAME_UNRESOLVED",
                    f"Stop {entity}: 无有效车站显示名，站台模板名不作为站名导出",
                    (("stop", entity),))
            position = ctx.record(entity, TRANSFORM_NAME, TRANSFORM)["m_Position"]
            records.append(_StopRecord(
                id=entity,
                network_node_id=None if node is None else int(node),
                kind=kind,
                name_text=name_text,
                name_source=name_source,
                position=np.asarray(position, dtype=np.float32),
                source_raw=source_raw,
                station_group=station_group,
                station_group_source=group_source,
                name_kind=name_kind,
                name_entity_id=name_entity,
            ))
    records.sort(key=lambda item: item.id)
    return records


# ================================================================ 线路 =======


def _read_route_path(ctx: _Context, segment: int, kind: str) -> list[int]:
    """上游 ``ReadRoutePath``：优先 ``CurveElement``，否则 ``Pathfind.PathElement``。"""
    ids: list[int] = []
    curve_block = ctx.components.block(segment, CURVE_ELEMENT_NAME)
    if curve_block is not None and curve_block.decoded and curve_block.element_count(
            ctx.save.row_of(segment)) > 0:
        for curve in curve_block.elements(ctx.save.row_of(segment), np.dtype([("m_Curve", "<f4", (4, 3))])):
            network_id = ctx.derived.add_route_segment(
                segment, kind, build_path(curve["m_Curve"], 0.0, 1.0))
            if network_id != 0:
                ids.append(network_id)
    elif ctx.has(segment, PATH_ELEMENT_NAME):
        for index, element in enumerate(ctx.path_elements(segment)):
            if ctx.has(element.target, OUTSIDE_CONNECTION_NAME):
                continue
            if not ctx.has(element.target, NET_CURVE_NAME):
                ctx.grouped.warn(
                    "TRANSIT_PATH_CURVE_MISSING",
                    f"Segment {segment}, path element {index}: 缺少路径曲线",
                    (("segment", segment),))
                continue
            bezier = ctx.record(element.target, NET_CURVE_NAME, NET_CURVE)["m_Bezier"]
            network_id = ctx.derived.add_route_segment(
                element.target, kind, build_path(bezier, element.target_delta_x, element.target_delta_y))
            if network_id != 0:
                ids.append(network_id)
    if not ids:
        ctx.grouped.warn("TRANSIT_PATH_MISSING", f"Segment {segment}: 缺少线路曲线",
                         (("segment", segment),))
    return ids


def _line_name(ctx: _Context, entity: int) -> str:
    custom = ctx.names.get(entity)
    return custom if custom else ctx.generated_name(entity)


def _collect_lines_and_routes(ctx: _Context, stops: list[_StopRecord]) -> dict[str, Any]:
    save = ctx.save
    stop_by_id = {stop.id: stop for stop in stops}

    waypoint_items: list[tuple[int, int, int]] = []
    for archetype in ctx._living_archetypes(WAYPOINT_NAME, OWNER_NAME):
        arch = save.archetypes[archetype]
        indices = ctx.components.array(archetype, WAYPOINT_NAME, WAYPOINT)
        owners = ctx.components.array(archetype, OWNER_NAME, OWNER)
        for row in range(arch.entity_count):
            waypoint_items.append((int(owners[row]["m_Owner"]), int(indices[row]["m_Index"]),
                                   arch.entity_start + row))
    segment_items: list[tuple[int, int, int]] = []
    for archetype in ctx._living_archetypes(SEGMENT_NAME, OWNER_NAME):
        arch = save.archetypes[archetype]
        indices = ctx.components.array(archetype, SEGMENT_NAME, SEGMENT)
        owners = ctx.components.array(archetype, OWNER_NAME, OWNER)
        for row in range(arch.entity_count):
            segment_items.append((int(owners[row]["m_Owner"]), int(indices[row]["m_Index"]),
                                  arch.entity_start + row))
    waypoint_buffers = rebuild_owner_buffers(waypoint_items)
    segment_buffers = rebuild_owner_buffers(segment_items)

    lines: list[dict[str, Any]] = []
    routes: list[dict[str, Any]] = []
    line_prefabs: dict[str, str] = {}
    cargo_routes = 0

    line_entities: list[int] = []
    for archetype in ctx._living_archetypes(*LINE_COMPONENTS):
        arch = save.archetypes[archetype]
        line_entities.extend(range(arch.entity_start, arch.entity_end))
    line_entities.sort()

    for entity in line_entities:
        prefab = _entity_ref(ctx, entity, PREFAB_REF_NAME)
        if prefab < 0 or not ctx.prefab_has(prefab, TRANSPORT_LINE_DATA_NAME):
            continue
        line_data = ctx.prefab_record(prefab, TRANSPORT_LINE_DATA_NAME, transport_line_data_dtype)
        if not int(line_data["m_PassengerTransport"]):
            cargo_routes += 1
            continue
        transport_type = int(line_data["m_TransportType"])
        if TRANSPORT_TYPE_NAMES.get(transport_type) not in EXPORTABLE_TYPES:
            continue

        prefab_name = ctx.prefab_name(prefab)
        line_keyword = map_line_type_keyword(transport_type)
        transit_kind = map_stop_kind(transport_type)
        waypoints = waypoint_buffers.get(entity, [])
        waypoint_count = len(waypoints)

        stop_ids: list[int] = []
        stop_waypoints: list[int] = []
        for w, waypoint in enumerate(waypoints):
            if waypoint is None or not ctx.has(waypoint, CONNECTED_NAME):
                if waypoint is None:
                    ctx.grouped.error(
                        "TRANSIT_WAYPOINT_REFERENCE",
                        f"Line {entity}, waypoint {w}: 停靠引用缺失",
                        (("line", entity),))
                continue
            connected = int(ctx.record(waypoint, CONNECTED_NAME, CONNECTED)["m_Connected"])
            if (connected < 0 or not ctx.has(connected, TRANSPORT_STOP_NAME)
                    or ctx.has(connected, TAXI_STAND_NAME)):
                continue
            if connected not in stop_by_id:
                ctx.grouped.warn_grouped(
                    "TRANSIT_ROUTE_STOP_UNRESOLVED", "线路停靠点未导出，已跳过引用",
                    f"Line {entity}, waypoint {w}: stop {connected}",
                    (("line", entity), ("stop", connected)))
                continue
            stop_ids.append(connected)
            stop_waypoints.append(w)

        source_segments: dict[int, int] = {}
        for segment in segment_buffers.get(entity, []):
            if segment is None or not ctx.has(segment, SEGMENT_NAME):
                ctx.grouped.warn_grouped(
                    "TRANSIT_SEGMENT_MISSING", "线路路段引用不可读取，已跳过",
                    f"Line {entity}, segment {0 if segment is None else segment}",
                    (("line", entity),))
                continue
            index = int(ctx.record(segment, SEGMENT_NAME, SEGMENT)["m_Index"])
            if index in source_segments:
                ctx.grouped.warn_grouped(
                    "TRANSIT_SEGMENT_DUPLICATE", "线路路段索引重复，保留首个路段",
                    f"Line {entity}, waypoint {index}", (("line", entity),))
                continue
            source_segments[index] = segment

        repeated_first, closes_route, is_closed = classify_route(stop_ids, source_segments, waypoint_count)
        intervals = build_route_intervals(stop_waypoints, waypoint_count, closes_route and not repeated_first)
        legs: list[dict[str, Any]] = []
        path_segment_ids: list[int] = []
        for from_index, to_index, segment_indices in intervals:
            leg_ids: list[int] = []
            for index in segment_indices:
                segment = source_segments.get(index)
                if segment is None:
                    ctx.grouped.warn(
                        "TRANSIT_SEGMENT_MISSING",
                        f"Line {entity}, waypoint {index}: 缺少线路路段",
                        (("line", entity),))
                    continue
                try:
                    leg_ids.extend(_read_route_path(ctx, segment, transit_kind))
                except (ValueError, IndexError, KeyError) as error:
                    ctx.grouped.warn_grouped(
                        "TRANSIT_PATH_UNAVAILABLE", "线路路段路径无法读取，已跳过",
                        f"Line {entity}, segment {segment}: {error}",
                        (("line", entity), ("segment", segment)))
            path_segment_ids.extend(leg_ids)
            legs.append({
                "from_stop_index": from_index,
                "to_stop_index": to_index,
                "path_segment_ids": leg_ids,
            })

        geometry_kind = "path_chain" if path_segment_ids else "stop_direct"
        for stop_id in dict.fromkeys(stop_ids):
            stop = stop_by_id.get(stop_id)
            if stop is not None:
                stop.serving_line_ids.append(entity)

        color = ctx.record(entity, COLOR_NAME, ROUTE_COLOR)
        lines.append({
            "id": entity,
            "name": _line_name(ctx, entity),
            "kind": transit_kind,
            "user_color": [int(color["r"]), int(color["g"]), int(color["b"]), int(color["a"])],
            "bidirectional": None,
            "branch": "",
            "source_raw": line_keyword,
        })
        line_prefabs[str(entity)] = prefab_name
        routes.append({
            "id": entity,
            "line_id": entity,
            "direction": "loop" if is_closed else "outbound",
            "stop_ids": stop_ids,
            "is_closed": is_closed,
            "geometry_kind": geometry_kind,
            "path_segment_ids": path_segment_ids,
            "legs": legs,
            "source_raw": prefab_name,
            "group_id": None,
        })

    return {
        "lines": lines,
        "routes": routes,
        "line_prefabs": line_prefabs,
        "cargo_routes": cargo_routes,
    }


# ================================================================== 入口 ======


def build(save: SaveGameData, catalog: PrefabCatalog, names: CustomNames,
          options: TransitOptions | Mapping[str, Any] | None = None) -> DomainResult:
    """构建公共交通域：站点、线路、路线，以及追加的 ``STOP_LINE`` 派生节点与网络。"""
    opts = _as_options(options)
    ctx = _Context(save, catalog, names, opts)
    ctx.generated_names = (options or {}).get("generated_names")
    stops = _collect_stops(ctx)
    result = _collect_lines_and_routes(ctx, stops)

    for stop in stops:
        stop.serving_line_ids.sort()

    payload = {
        "stops": [{
            "id": stop.id,
            "network_node_id": stop.network_node_id,
            "kind": stop.kind,
            "name": {"text": stop.name_text, "source": stop.name_source},
            "position": _vec3(stop.position),
            "platform_hint": "",
            "source_raw": stop.source_raw,
            "name_kind": stop.name_kind,
            "name_entity_id": stop.name_entity_id,
            **({"station_group": {"entity_id": stop.station_group, "source": stop.station_group_source}}
               if stop.station_group is not None else {}),
            "serving_line_ids": stop.serving_line_ids,
            "serving_group_ids": [],
        } for stop in stops],
        "transit_lines": result["lines"],
        "routes": result["routes"],
        "nodes": ctx.derived.nodes_payload(),
        "networks": ctx.derived.networks_payload(),
    }

    issues = IssueCollector()
    ctx.grouped.flush(issues)

    extensions: dict[str, Any] = {
        "cargo_routes": result["cargo_routes"],
        "derived_networks": ctx.derived.derived_networks(),
    }
    if result["line_prefabs"]:
        extensions["transit_line_prefabs"] = result["line_prefabs"]

    return DomainResult(
        name="transit",
        payload=payload,
        counters={
            "stops": len(stops),
            "transit_lines": len(result["lines"]),
            "routes": len(result["routes"]),
        },
        issues=issues,
        extensions=extensions,
    )


__all__ = [
    "DerivedState",
    "EXPORTABLE_TYPES",
    "LINE_COMPONENTS",
    "MAX_OWNER_HOPS",
    "TransitOptions",
    "anchor_to_network_node",
    "build",
    "build_path",
    "build_route_intervals",
    "bezier_length",
    "bezier_position",
    "classify_route",
    "coordinate_key",
    "format_float",
    "interpolate_bezier",
    "is_straight_line",
    "map_line_type_keyword",
    "map_stop_kind",
    "resolve_station_group",
    "trim_bezier",
]
