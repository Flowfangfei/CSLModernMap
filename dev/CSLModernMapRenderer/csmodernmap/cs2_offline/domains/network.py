"""网络数据域：节点与道路/轨道/步道（复刻 ``MapExportUISystem.Network.cs`` 等导出逻辑）。

离线差异（组合实体不随存档保存）：

- 宽度取网络 Prefab 的 ``Game.Prefabs.NetGeometryData.m_DefaultWidth``（高架用 ``m_ElevatedWidth``），
  与上游的组合宽度一致（Small Road 16 / Medium Road 24 / Large Road 32 …）。
- 横断面统计（车行道/自行车道/公交专用道/轨道/人行道数量）取该 Prefab 全部边的**中位数**：
  每条边的车道实体通过 ``Game.Common.Owner`` 归属，车道类型来自车道 Prefab 的
  ``NetLaneData.m_Flags``、``CarLaneData.m_RoadTypes``、``TrackLaneData.m_TrackTypes``；路口附近的边
  带有连接车道与标线车道，中位数能剔除这些附加车道。
- 方向取 ``RoadData.m_Flags`` 的 ``DefaultIsForward/DefaultIsBackward``；轨道按车道 ``Twoway`` 标志与名称判断。
- 形态（地面/高架/隧道）：``Game.Net.Upgraded`` 的组合标志 ``Elevated/Tunnel`` → ``Game.Net.Elevation``
  抬高量（与上游节点规则一致）→ 带 ``BridgeData`` 的 Prefab 视为高架。
- 道路尺寸组：上游取 ``UIObjectData.m_Group``（不存盘）；离线按 Prefab 名称前缀 Large/Medium/Small 推断，
  否则沿用上游的宽度阈值规则。
- 足迹（路面多边形）：移植上游 ``Cs2Geometry.BuildRoadFootprint``（:mod:`csmodernmap.cs2_offline.road_outline`）。
  上游用的 ``EdgeGeometry/NodeGeometry/Roundabout`` 不存盘，离线按存档车道重建边界偏移，节点转角取到节点
  中心的直线，环岛端沿外圈展开并按内圈半径裁出内圈；重建失败时退回中心线 ± 宽/2 的法线偏移多边形。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..issues import DomainResult, IssueCollector
from ..lanes import CAR_LANE_FLAGS, LaneIndex, LaneRecord, edge_delta_is_usable
from ..names import CustomNames
from ..prefabs import PrefabCatalog
from ..road_outline import RoadOutlineBuilder
from ..savegame import SaveGameData

# ---------------------------------------------------------------- 布局（IL 依据见各 Serialize） --

NODE = np.dtype([("pos", "<f4", 3), ("rot", "<f4", 4)])          # Node: m_Position, m_Rotation
EDGE = np.dtype([("start", "<i4"), ("end", "<i4")])              # Edge: m_Start, m_End
CURVE = np.dtype([("pts", "<f4", (4, 3))])                       # Curve: m_Bezier (Bezier4x3)
ELEVATION = np.dtype([("start", "<f4"), ("end", "<f4")])         # Elevation: m_Elevation (float2)
UPGRADED = np.dtype([("general", "<u4"), ("left", "<u4"), ("right", "<u4")])  # Upgraded: CompositionFlags
NET_GEOMETRY = np.dtype(                                          # NetGeometryData::Serialize
    [(name, "<f4") for name in ("dh_min", "dh_max", "eh_min", "eh_max", "dsh_min", "dsh_max",
                                "el_min", "el_max")]
    + [("merge_layers", "<u4"), ("intersect_layers", "<u4"), ("flags", "<u4")]
    + [(name, "<f4") for name in ("default_width", "elevated_width", "min_node_offset",
                                  "elevation_limit", "max_slope", "hanging")])
ROAD_DATA = np.dtype([("speed", "<f4"), ("flags", "<i4")])       # RoadData: m_SpeedLimit, m_Flags
TRACK_DATA = np.dtype([("type", "u1"), ("speed", "<f4")])        # TrackData: m_TrackType, m_SpeedLimit
TAXIWAY_DATA = np.dtype([("speed", "<f4"), ("flags", "<i4")])
NET_LANE = np.dtype([("pathfind", "<i4"),("flags", "<u4"), ("width", "<f4")])  # NetLaneData
CAR_LANE = np.dtype([("road_types", "u1"), ("max_size", "u1")])               # CarLaneData
PREFAB_REF = "<i4"

LANE_FLAG_MASTER = 0x4
LANE_FLAG_PEDESTRIAN = 0x10
LANE_FLAG_PUBLIC_ONLY = 0x4000
LANE_FLAG_TWOWAY = 0x80
LANE_FLAG_ON_WATER = 0x8000
ROAD_TYPE_CAR = 0x1
ROAD_TYPE_BICYCLE = 0x10
TRACK_TYPE_TRAIN = 0x1
TRACK_TYPE_TRAM = 0x2
TRACK_TYPE_SUBWAY = 0x4
ROAD_FLAG_DEFAULT_FORWARD = 0x8
ROAD_FLAG_DEFAULT_BACKWARD = 0x20
ROAD_FLAG_HIGHWAY_RULES = 0x10
GENERAL_ELEVATED = 0x10000
GENERAL_TUNNEL = 0x20000
TAXIWAY_RUNWAY = 0x1
TAXIWAY_AIRSPACE = 0x2

C_NODE = "Game.Net.Node"
C_EDGE = "Game.Net.Edge"
C_CURVE = "Game.Net.Curve"
C_ELEVATION = "Game.Net.Elevation"
C_UPGRADED = "Game.Net.Upgraded"
C_PREFAB_REF = "Game.Prefabs.PrefabRef"
C_OWNER = "Game.Common.Owner"
C_LANE = "Game.Net.Lane"
C_EDGE_LANE = "Game.Net.EdgeLane"
C_MASTER_LANE = "Game.Net.MasterLane"
C_ROAD = "Game.Net.Road"
C_MARKER = "Game.Net.Marker"
C_TRAIN_TRACK = "Game.Net.TrainTrack"
C_SUBWAY_TRACK = "Game.Net.SubwayTrack"
C_TRAM_TRACK = "Game.Net.TramTrack"
P_NET_GEOMETRY = "Game.Prefabs.NetGeometryData"
P_ROAD_DATA = "Game.Prefabs.RoadData"
P_TRACK_DATA = "Game.Prefabs.TrackData"
P_TAXIWAY_DATA = "Game.Prefabs.TaxiwayData"
P_PATHWAY_DATA = "Game.Prefabs.PathwayData"
P_WATERWAY_DATA = "Game.Prefabs.WaterwayData"
P_BRIDGE_DATA = "Game.Prefabs.BridgeData"
P_NET_LANE = "Game.Prefabs.NetLaneData"
P_CAR_LANE = "Game.Prefabs.CarLaneData"
P_TRACK_LANE = "Game.Prefabs.TrackLaneData"

# 车道类别位（用于按边汇总）
CAT_CAR, CAT_BIKE, CAT_BUS, CAT_TRAM, CAT_TRAIN, CAT_SUBWAY, CAT_PED = (1 << i for i in range(7))

INTERPOLATE_THRESHOLD = 1.0
INTERPOLATE_GAP = 1.0


# ------------------------------------------------------------------ Prefab 信息 --


@dataclass(frozen=True)
class NetPrefabInfo:
    prefab_id: int
    type_name: str
    name: str = ""
    default_width: float = 0.0
    elevated_width: float = 0.0
    road_flags: int = 0
    track_type: int = 0
    taxiway_flags: int | None = None
    pathway: bool = False
    waterway: bool = False
    bridge: bool = False

    @property
    def highway(self) -> bool:
        return bool(self.road_flags & ROAD_FLAG_HIGHWAY_RULES)

    @property
    def runway(self) -> bool:
        return self.taxiway_flags is not None and bool(self.taxiway_flags & TAXIWAY_RUNWAY)

    @property
    def taxiway(self) -> bool:
        return self.taxiway_flags is not None and not self.runway

    @property
    def airspace_only(self) -> bool:
        return self.taxiway_flags is not None and self.taxiway_flags == TAXIWAY_AIRSPACE

    @property
    def default_direction(self) -> int | None:
        """道路默认方向：1 仅正向、-1 仅反向、0 双向；非道路为 None。"""
        forward = bool(self.road_flags & ROAD_FLAG_DEFAULT_FORWARD)
        backward = bool(self.road_flags & ROAD_FLAG_DEFAULT_BACKWARD)
        if forward and not backward:
            return 1
        if backward and not forward:
            return -1
        return 0

    @property
    def size_class(self) -> str:
        lowered = self.name.lower()
        if lowered.startswith("large"):
            return "LARGE"
        if lowered.startswith("medium"):
            return "MEDIUM"
        if lowered.startswith("small"):
            return "SMALL"
        return ""


@dataclass(frozen=True)
class LanePrefabInfo:
    prefab_id: int
    flags: int = 0
    width: float = 0.0
    road_types: int = 0
    track_types: int = 0

    @property
    def master(self) -> bool:
        return bool(self.flags & LANE_FLAG_MASTER)

    @property
    def category(self) -> int:
        bits = 0
        if self.road_types & ROAD_TYPE_CAR:
            bits |= CAT_CAR
        if self.road_types == ROAD_TYPE_BICYCLE:
            bits |= CAT_BIKE
        if self.flags & LANE_FLAG_PUBLIC_ONLY:
            bits |= CAT_BUS
        if self.track_types & TRACK_TYPE_TRAM:
            bits |= CAT_TRAM
        if self.track_types & TRACK_TYPE_TRAIN:
            bits |= CAT_TRAIN
        if self.track_types & TRACK_TYPE_SUBWAY:
            bits |= CAT_SUBWAY
        if self.flags & LANE_FLAG_PEDESTRIAN:
            bits |= CAT_PED
        return bits

    @property
    def on_water(self) -> bool:
        return bool(self.flags & LANE_FLAG_ON_WATER)


# ------------------------------------------------------------------ 几何工具 --


def _bezier_point(pts: np.ndarray, t: float) -> np.ndarray:
    u = 1.0 - t
    return (u ** 3) * pts[0] + 3 * (u ** 2) * t * pts[1] + 3 * u * (t ** 2) * pts[2] + (t ** 3) * pts[3]


def _polyline_length(pts: np.ndarray) -> float:
    return float(np.linalg.norm(np.diff(pts, axis=0), axis=1).sum())


def _is_straight(pts: np.ndarray, threshold: float) -> bool:
    """控制点 b、c 到弦 a-d 的距离均不超过阈值（XZ 平面）。"""
    a, d = pts[0, [0, 2]], pts[3, [0, 2]]
    chord = d - a
    length = float(np.linalg.norm(chord))
    if length < 1e-6:
        return False
    normal = np.array([-chord[1], chord[0]]) / length
    return all(abs(float(np.dot(pts[i, [0, 2]] - a, normal))) <= threshold for i in (1, 2))


def _append_distinct(points: list, point: np.ndarray) -> None:
    if not points or not np.array_equal(points[-1], point):
        points.append(point)


def interpolate(pts: np.ndarray, threshold: float, gap: float, include_last: bool) -> list[np.ndarray]:
    """复刻 ``Cs2Geometry.Interpolate``：直线取端点，否则按弧长分段采样。"""
    points: list[np.ndarray] = []
    if _is_straight(pts, threshold):
        _append_distinct(points, pts[0].copy())
        if include_last:
            _append_distinct(points, pts[3].copy())
        return points
    approximate = _polyline_length(pts)
    sections = max(1, int(math.ceil(approximate / gap)))
    for i in range(sections + 2):
        if not include_last and i == sections + 1:
            break
        _append_distinct(points, _bezier_point(pts, i / (sections + 1)))
    return points


def build_centerline(pts: np.ndarray) -> list[np.ndarray]:
    return interpolate(pts, INTERPOLATE_THRESHOLD, INTERPOLATE_GAP, True)


def build_footprint(center: list[np.ndarray], width: float) -> list[tuple[float, float]]:
    """回退轮廓：按中心线 ±宽/2 的法线偏移生成闭合多边形（XZ 平面），``[(x, z), ...]``。

    正常情况下用 :class:`RoadOutlineBuilder`（移植 ``BuildRoadFootprint``）；只有重建失败时才用本函数。
    """
    if width <= 0 or len(center) < 2:
        return []
    xs = np.array([[p[0], p[2]] for p in center], dtype=np.float64)
    # 每个采样点的切向：相邻点差分（首尾用单侧差分）。
    tangents = np.zeros_like(xs)
    tangents[1:-1] = xs[2:] - xs[:-2]
    tangents[0] = xs[1] - xs[0]
    tangents[-1] = xs[-1] - xs[-2]
    norms = np.linalg.norm(tangents, axis=1, keepdims=True)
    norms[norms < 1e-9] = 1.0
    tangents /= norms
    normals = np.stack([-tangents[:, 1], tangents[:, 0]], axis=1)
    half = width / 2.0
    left = xs + normals * half
    right = xs - normals * half
    polygon = [tuple(point) for point in left] + [tuple(point) for point in right[::-1]]
    polygon.append(polygon[0])
    return [(round(float(x), 3) + 0.0, round(float(z), 3) + 0.0) for x, z in polygon]


# ------------------------------------------------------------------ 域实现 --


class _Context:
    def __init__(self, save: SaveGameData, catalog: PrefabCatalog) -> None:
        self.save = save
        self.catalog = catalog
        self.net_prefabs: dict[int, NetPrefabInfo] = {}
        self.lane_prefabs: dict[int, LanePrefabInfo] = {}
        self.lanes = LaneIndex(save)
        self._load_prefabs()

    def _load_prefabs(self) -> None:
        save, catalog = self.save, self.catalog
        for pid in catalog.ids_with(P_NET_GEOMETRY):
            blocks = catalog.blocks_of_id(pid)
            entity = catalog.entity_of(pid)
            archetype = save.archetype_of(entity)
            row = entity - save.archetypes[archetype].entity_start
            geometry = blocks[P_NET_GEOMETRY].records(NET_GEOMETRY)[row]
            road_flags = track_type = 0
            taxiway_flags = None
            if P_ROAD_DATA in blocks:
                road_flags = int(blocks[P_ROAD_DATA].records(ROAD_DATA)[row]["flags"])
            if P_TRACK_DATA in blocks:
                track_type = int(blocks[P_TRACK_DATA].records(TRACK_DATA)[row]["type"])
            if P_TAXIWAY_DATA in blocks:
                taxiway_flags = int(blocks[P_TAXIWAY_DATA].records(TAXIWAY_DATA)[row]["flags"])
            entry = catalog.entry(pid)
            self.net_prefabs[pid] = NetPrefabInfo(
                pid, entry.type_name, entry.name,
                float(geometry["default_width"]), float(geometry["elevated_width"]),
                road_flags, track_type, taxiway_flags,
                pathway=P_PATHWAY_DATA in blocks, waterway=P_WATERWAY_DATA in blocks,
                bridge=P_BRIDGE_DATA in blocks)
        for pid in catalog.ids_with(P_NET_LANE):
            blocks = catalog.blocks_of_id(pid)
            entity = catalog.entity_of(pid)
            archetype = save.archetype_of(entity)
            row = entity - save.archetypes[archetype].entity_start
            lane = blocks[P_NET_LANE].records(NET_LANE)[row]
            road_types = track_types = 0
            decoded_car = car_lane_data(blocks.get(P_CAR_LANE), row) if P_CAR_LANE in blocks else None
            if decoded_car is not None:
                road_types = decoded_car[0]
            if P_TRACK_LANE in blocks and blocks[P_TRACK_LANE].record_size == 1:
                track_types = int(blocks[P_TRACK_LANE].records("u1")[row])
            self.lane_prefabs[pid] = LanePrefabInfo(
                pid, int(lane["flags"]), float(lane["width"]), road_types, track_types)

    # -- 车道索引 ---------------------------------------------------------

    def lane_index(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """返回按 owner 排序的 (owner, 车道类别位, 车道 PrefabID)。

        只收录带 ``Game.Net.EdgeLane`` 的车道（边本体车道）；节点区域车道（``NodeLane``）与主车道不计。
        """
        owners: list[np.ndarray] = []
        codes: list[np.ndarray] = []
        prefabs: list[np.ndarray] = []
        for archetype in self.save.archetypes_with(C_LANE, C_OWNER, C_PREFAB_REF, C_EDGE_LANE):
            blocks = self.save.archetype_blocks(archetype)
            owner = blocks[C_OWNER].require().records("<i4")
            prefab_ref = blocks[C_PREFAB_REF].require().records(PREFAB_REF)
            master = C_MASTER_LANE in self.save.archetypes[archetype].serializers
            code = np.full(len(owner), -1, dtype=np.int32)
            pref = np.full(len(owner), -1, dtype=np.int64)
            for i, ref in enumerate(prefab_ref.tolist()):
                pid = self.catalog.prefab_id_of(ref)
                info = self.lane_prefabs.get(pid) if pid is not None else None
                if info is None or info.master or master:
                    continue
                code[i] = info.category
                pref[i] = pid
            owners.append(owner)
            codes.append(code)
            prefabs.append(pref)
        if not owners:
            empty_i = np.zeros(0, dtype=np.int64)
            return empty_i, np.zeros(0, dtype=np.int32), empty_i
        owner = np.concatenate(owners)
        code = np.concatenate(codes)
        pref = np.concatenate(prefabs)
        order = np.argsort(owner, kind="stable")
        return owner[order], code[order], pref[order]

    def per_edge_lane_stats(self, edges: np.ndarray, lane_owner: np.ndarray, lane_code: np.ndarray) -> np.ndarray:
        """每条边一行：各车道类别计数（列顺序同 CAT_*）。"""
        counts = np.zeros((len(edges), 7), dtype=np.int32)
        if len(lane_owner) == 0:
            return counts
        starts = np.searchsorted(lane_owner, edges, side="left")
        ends = np.searchsorted(lane_owner, edges, side="right")
        bits = [CAT_CAR, CAT_BIKE, CAT_BUS, CAT_TRAM, CAT_TRAIN, CAT_SUBWAY, CAT_PED]
        for row, (start, end) in enumerate(zip(starts, ends)):
            codes = lane_code[start:end]
            codes = codes[codes >= 0]
            for column, bit in enumerate(bits):
                counts[row, column] = int(np.count_nonzero(codes & bit))
        return counts


@dataclass
class _Edge:
    entity: int
    start: int
    end: int
    curve: np.ndarray
    prefab_id: int | None
    upgraded: int
    elevation: tuple[float, float] | None
    components: frozenset[int]


def _elevation_mode(elevation: tuple[float, float] | None) -> str:
    """与上游 ``GetNodeModeHint`` 一致：抬高量均值 < -1 为隧道、> 1 为高架。"""
    if elevation is None:
        return "GROUND"
    average = (elevation[0] + elevation[1]) * 0.5
    if average < -1.0:
        return "TUNNEL"
    if average > 1.0:
        return "ELEVATED"
    return "GROUND"


def _edge_mode(edge: _Edge, info: NetPrefabInfo) -> str:
    if edge.upgraded & GENERAL_TUNNEL:
        return "TUNNEL"
    if edge.upgraded & GENERAL_ELEVATED:
        return "ELEVATED"
    mode = _elevation_mode(edge.elevation)
    if mode != "GROUND":
        return mode
    return "ELEVATED" if info.bridge else "GROUND"


def _track_direction(info: NetPrefabInfo, track_twoway: bool) -> int:
    lowered = info.name.lower()
    if track_twoway or lowered.startswith("double") or "twoway" in lowered or "two-way" in lowered:
        return 0
    return 1




def car_lane_data(block, row: int) -> tuple[int, int, int] | None:
    """解码 ``Game.Prefabs.CarLaneData``：``(m_RoadTypes, m_MaxSize, m_RestrictedCarTypes)``。

    1.6.4f1 只序列化前两个字段（记录 2 B）；1.7.0f1 起追加 ``m_RestrictedCarTypes``（u16，记录 4 B）。
    """
    if block is None or not block.decoded:
        return None
    if block.record_size == 2:
        rec = block.records([("m_RoadTypes", "u1"), ("m_MaxSize", "u1")])[row]
        return int(rec["m_RoadTypes"]), int(rec["m_MaxSize"]), 0
    if block.record_size == 4:
        rec = block.records([("m_RoadTypes", "u1"), ("m_MaxSize", "u1"), ("m_RestrictedCarTypes", "<u2")])[row]
        return int(rec["m_RoadTypes"]), int(rec["m_MaxSize"]), int(rec["m_RestrictedCarTypes"])
    return None

# ------------------------------------------------------------------ 汽车通行事实 --

#: 上游 ``CarNavigationExport`` 排除的车道标志位。
_CAR_EXCLUDED_FLAGS = CAR_LANE_FLAGS["Runway"] | CAR_LANE_FLAGS["Forbidden"] | CAR_LANE_FLAGS["PublicOnly"]
_CAR_PERSONAL_CAR_TYPES = 0x1   # Game.Vehicles.CarTypes.PersonalCar


@dataclass
class CarNavigationFacts:
    """复刻上游 ``CarNavigationExport``：仅统计允许小客车的有效车行道。"""

    road_id: int
    forward: bool | None = None
    backward: bool | None = None
    forward_speed: float | None = None
    backward_speed: float | None = None
    forward_speed_incomplete: bool = False
    backward_speed_incomplete: bool = False

    def mark_direction_unknown(self) -> None:
        if self.forward is not True:
            self.forward = None
        if self.backward is not True:
            self.backward = None
        # 未知方向的车道可能提高任一方向的有效限速，不能发布不完整的最大值。
        self.forward_speed = self.backward_speed = None
        self.forward_speed_incomplete = self.backward_speed_incomplete = True

    def omit_speed(self, forward: bool, backward: bool) -> None:
        if forward:
            self.forward_speed = None
            self.forward_speed_incomplete = True
        if backward:
            self.backward_speed = None
            self.backward_speed_incomplete = True

    def capture_speed(self, lane: LaneRecord, forward: bool, backward: bool,
                      issues: IssueCollector) -> None:
        speed = lane.speed_limit
        if speed is None or not math.isfinite(speed) or speed <= 0:
            self.omit_speed(forward, backward)
            issues.warn("CAR_SPEED_UNAVAILABLE",
                        f"Segment {self.road_id}, lane {lane.entity} speed omitted: "
                        f"missing or invalid speed limit", ("network", self.road_id))
            return
        if forward and not self.forward_speed_incomplete:
            self.forward_speed = max(self.forward_speed or 0.0, speed)
        if backward and not self.backward_speed_incomplete:
            self.backward_speed = max(self.backward_speed or 0.0, speed)

    def complete(self, issues: IssueCollector) -> "CarNavigationFacts":
        if self.forward is None or self.backward is None:
            issues.warn("CAR_DIRECTION_ASSUMED",
                        f"Segment {self.road_id} missing car direction; unknown directions allowed.",
                        ("network", self.road_id))
        if ((self.forward is None and not self.forward_speed_incomplete)
                or (self.backward is None and not self.backward_speed_incomplete)):
            issues.warn("CAR_SPEED_UNAVAILABLE",
                        f"Segment {self.road_id} speed omitted for assumed car direction.",
                        ("network", self.road_id))
        return self

    def access(self) -> dict[str, str]:
        unknown = self.forward is None or self.backward is None
        return {
            "forward": "allowed" if (self.forward is None or self.forward) else "forbidden",
            "backward": "allowed" if (self.backward is None or self.backward) else "forbidden",
            "source": "cs2-default-allow-v1" if unknown else "cs2-native-lanes-v1",
        }

    def speed(self) -> dict[str, Any]:
        return {
            "forward": self.forward_speed, "backward": self.backward_speed,
            "unit": "m/s", "source": "cs2-effective-car-lanes-v1",
        }


def car_navigation(lanes: list[LaneRecord], catalog: PrefabCatalog, lane_index: LaneIndex,
                   road_id: int, issues: IssueCollector) -> CarNavigationFacts:
    """复刻 ``CarNavigationExport.Capture``：方向与有效限速来自边的本体车行道。"""
    facts = CarNavigationFacts(road_id)
    if not lanes:
        return facts.complete(issues)
    facts.forward = facts.backward = False
    seen: set[int] = set()
    for lane in lanes:
        if lane.entity in seen:
            continue
        seen.add(lane.entity)
        # NodeLane 是路口或出入口连接，不参与路段方向与限速汇总。
        if lane.master or lane.secondary or lane.node_lane or lane.deleted or lane.temp:
            continue
        if lane.car_flags is None:
            continue
        if lane.car_flags & _CAR_EXCLUDED_FLAGS:
            continue
        prefab_id = lane_index.prefab_id(catalog, lane)
        if prefab_id is None or lane.delta is None:
            facts.mark_direction_unknown()
            issues.warn("CAR_DIRECTION_UNAVAILABLE",
                        f"Segment {road_id}, lane {lane.entity} direction omitted: "
                        f"missing car lane prefab or edge direction", ("network", road_id))
            continue
        car_data = catalog.component(prefab_id, P_CAR_LANE)
        decoded = (car_lane_data(car_data, catalog.row_of(prefab_id) or 0)
                   if car_data is not None else None)
        if decoded is None:
            facts.mark_direction_unknown()
            issues.warn("CAR_DIRECTION_UNAVAILABLE",
                        f"Segment {road_id}, lane {lane.entity} direction omitted: "
                        f"missing car lane road types", ("network", road_id))
            continue
        road_types, _max_size, restricted = decoded
        if not road_types & ROAD_TYPE_CAR or restricted & _CAR_PERSONAL_CAR_TYPES:
            continue
        if not all(math.isfinite(v) for v in lane.delta):
            facts.mark_direction_unknown()
            issues.warn("CAR_DIRECTION_UNAVAILABLE",
                        f"Segment {road_id}, lane {lane.entity} direction omitted: "
                        f"invalid car lane edge direction", ("network", road_id))
            continue
        if not edge_delta_is_usable(lane.delta):
            continue
        dx, dy = lane.delta
        twoway = bool(lane.car_flags & CAR_LANE_FLAGS["Twoway"])
        forward = twoway or dy > dx
        backward = twoway or dy < dx
        if forward:
            facts.forward = True
        if backward:
            facts.backward = True
        facts.capture_speed(lane, forward, backward, issues)
    return facts.complete(issues)



def _network_kind(edge: _Edge, info: NetPrefabInfo, stats: dict[str, int],
                  idx: dict[str, int]) -> str | None:
    """复刻上游 ``GetNetworkKind``。返回 None 表示不导出。"""
    if info.airspace_only:
        return None
    if info.waterway or stats.get("on_water", 0):
        return None
    if idx[C_MARKER] in edge.components and not (info.runway or info.taxiway):
        return None
    if info.runway or info.taxiway:
        return "ROAD"
    if info.pathway:
        return "BEAUTIFICATION"
    if idx[C_ROAD] in edge.components:
        return "ROAD"
    if stats.get("tram", 0) or idx[C_TRAM_TRACK] in edge.components:
        return "TRAM"
    if stats.get("subway", 0) or idx[C_SUBWAY_TRACK] in edge.components:
        return "METRO"
    if stats.get("train", 0) or idx[C_TRAIN_TRACK] in edge.components:
        return "RAIL"
    return None


def _road_level(info: NetPrefabInfo, car_lanes: int, has_pedestrian: bool) -> str:
    if info.highway:
        return "HIGHWAY"
    if car_lanes == 0 and has_pedestrian:
        return "BEAUTIFICATION"
    if info.size_class in {"LARGE", "MEDIUM"}:
        return "MAIN"
    if not info.size_class and info.default_width >= 24.0:
        return "MAIN"
    return "BRANCH"


def build(save: SaveGameData, catalog: PrefabCatalog, names: CustomNames, options: dict) -> DomainResult:
    issues = IssueCollector()
    context = _Context(save, catalog)
    context.lanes = options.get("lane_index") or context.lanes   # 与交通域共用
    # 街道名（自定义或按存档随机本地化索引查表）；没有名称表时为空。
    context.edge_streets = (options.get("generated_names").edge_streets()
                            if options.get("generated_names") else {})
    context.road_segments_game_named = 0
    node_index = save.component_index(C_NODE)
    component_indices = {name: save.component_index(name) for name in (
        C_ELEVATION, C_UPGRADED, C_ROAD, C_MARKER, C_TRAIN_TRACK, C_SUBWAY_TRACK, C_TRAM_TRACK)}
    exported_nodes: set[int] = set()

    # -- 节点 -------------------------------------------------------------
    nodes_payload: list[dict[str, Any]] = []
    for archetype in save.archetypes_with(C_NODE):
        arch = save.archetypes[archetype]
        blocks = save.archetype_blocks(archetype)
        positions = blocks[C_NODE].require().records(NODE)
        elevations = None
        if component_indices[C_ELEVATION] in arch.serializers and blocks[C_ELEVATION].decoded \
                and blocks[C_ELEVATION].record_size == 8:
            elevations = blocks[C_ELEVATION].records(ELEVATION)
        for row in range(arch.entity_count):
            entity = arch.entity_start + row
            exported_nodes.add(entity)
            hint = "GROUND"
            if elevations is not None:
                hint = _elevation_mode((float(elevations[row]["start"]), float(elevations[row]["end"])))
            pos = positions[row]["pos"]
            nodes_payload.append({"id": entity, "pos": {"x": round(float(pos[0]), 3), "y": round(float(pos[1]), 3),
                                                        "z": round(float(pos[2]), 3)},
                                  "mode_hint": hint, "station_service": None, "source_raw": ""})

    # -- 边 ------------------------------------------------------------------
    edges: list[_Edge] = []
    for archetype in save.archetypes_with(C_EDGE, C_CURVE):
        arch = save.archetypes[archetype]
        blocks = save.archetype_blocks(archetype)
        edge_rows = blocks[C_EDGE].require().records(EDGE)
        curves = blocks[C_CURVE].require().records(CURVE)["pts"]
        refs = blocks[C_PREFAB_REF].records(PREFAB_REF) if C_PREFAB_REF in blocks else None
        upgraded = None
        if component_indices[C_UPGRADED] in arch.serializers and blocks[C_UPGRADED].decoded \
                and blocks[C_UPGRADED].record_size == 12:
            upgraded = blocks[C_UPGRADED].records(UPGRADED)
        elevation = None
        if component_indices[C_ELEVATION] in arch.serializers and blocks[C_ELEVATION].decoded \
                and blocks[C_ELEVATION].record_size == 8:
            elevation = blocks[C_ELEVATION].records(ELEVATION)
        components = frozenset(arch.serializers)
        for row in range(arch.entity_count):
            start, end = int(edge_rows[row]["start"]), int(edge_rows[row]["end"])
            if start not in exported_nodes or end not in exported_nodes:
                continue
            up = int(upgraded[row]["general"]) if upgraded is not None else 0
            el = (float(elevation[row]["start"]), float(elevation[row]["end"])) if elevation is not None else None
            prefab_id = catalog.prefab_id_of(int(refs[row])) if refs is not None else None
            edges.append(_Edge(arch.entity_start + row, start, end, curves[row].astype(np.float64),
                               prefab_id, up, el, components))

    # -- 每条边的横断面统计 → 每个 Prefab 取“最干净的边”（车道总数最少）------------
    lane_owner, lane_code, lane_pref = context.lane_index()
    edge_ids = np.array([edge.entity for edge in edges], dtype=np.int64)
    counts = context.per_edge_lane_stats(edge_ids, lane_owner, lane_code)
    by_prefab: dict[int, list[int]] = {}
    for row, edge in enumerate(edges):
        if edge.prefab_id is not None:
            by_prefab.setdefault(edge.prefab_id, []).append(row)
    bits = [CAT_CAR, CAT_BIKE, CAT_BUS, CAT_TRAM, CAT_TRAIN, CAT_SUBWAY, CAT_PED]
    prefab_stats: dict[int, dict[str, Any]] = {}
    for prefab_id, rows in by_prefab.items():
        # 升级过的边会把组合拆成双层，所有车道成倍出现；未升级的边才是该 Prefab 的规范横断面。
        best_row = min(rows, key=lambda row: (int(sum(int(value) for value in counts[row])), row))
        values = counts[best_row]
        car, bike, bus, tram, train, subway, ped = (int(values[i]) for i in range(7))
        start = int(np.searchsorted(lane_owner, edges[best_row].entity, side="left"))
        end = int(np.searchsorted(lane_owner, edges[best_row].entity, side="right"))
        on_water = 0
        twoway = False
        for pid in lane_pref[start:end].tolist():
            info = context.lane_prefabs.get(pid)
            if info is None:
                continue
            on_water += int(info.on_water)
            twoway = twoway or bool(info.flags & LANE_FLAG_TWOWAY)
        prefab_stats[prefab_id] = {
            "car": car, "bicycle": bike, "bus": bus, "tram": tram, "train": train, "subway": subway,
            "pedestrian": ped, "has_pedestrian": ped > 0, "on_water": on_water, "track_twoway": twoway,
        }

    # -- 导出网络 -----------------------------------------------------------
    networks_payload: list[dict[str, Any]] = []
    kinds: dict[str, int] = {}
    skipped_airspace = skipped_marker = 0
    footprint_fallback = 0
    modes: dict[int, dict[str, int]] = {}
    derived_nodes: list[dict[str, Any]] = []
    derived_networks: list[dict[str, Any]] = []
    derived_roles: dict[int, dict[str, Any]] = {}
    next_node_id = -1
    next_network_id = -1
    node_keys: dict[tuple[str, str, str], int] = {}
    exported_network_ids: list[int] = []

    # 各边在游戏中的组合宽度（上游 NetCompositionData.m_Width）：导出用，环岛内圈半径的回退也要用到相邻边。
    def _width_of(edge: _Edge) -> float:
        info = context.net_prefabs.get(edge.prefab_id) if edge.prefab_id is not None else None
        if info is None:
            return 0.0
        mode = _edge_mode(edge, info)
        return float(info.elevated_width if (mode == "ELEVATED" and info.elevated_width > 0) else info.default_width)

    width_of = {edge.entity: _width_of(edge) for edge in edges}
    # 道路轮廓（上游 Cs2Geometry.BuildRoadFootprint）：几何由存档车道重建，见 road_outline 模块说明。
    outline = RoadOutlineBuilder(save, catalog, lanes=context.lanes, edge_width=width_of.get, issues=issues)

    for row, edge in enumerate(edges):
        info = context.net_prefabs.get(edge.prefab_id) if edge.prefab_id is not None else None
        if info is None:
            issues.warn("NETWORK_PREFAB_UNKNOWN", f"边 {edge.entity} 的网络 Prefab 未知，已跳过", ("network", edge.entity))
            continue
        stats = prefab_stats.get(edge.prefab_id, {})
        kind = _network_kind(edge, info, stats, component_indices)
        if kind is None:
            if info.airspace_only:
                skipped_airspace += 1
            elif component_indices[C_MARKER] in edge.components:
                skipped_marker += 1
            continue
        center = build_centerline(edge.curve)
        if len(center) < 2:
            continue
        mode = _edge_mode(edge, info)
        width = width_of[edge.entity]
        level = None
        if kind == "ROAD":
            level = "SPECIAL" if (info.runway or info.taxiway) else _road_level(
                info, stats.get("car", 0), stats.get("has_pedestrian", False))
        elif kind == "BEAUTIFICATION":
            level = "BEAUTIFICATION"
        has_lanes = any(stats.get(key, 0) for key in ("car", "bicycle", "bus", "tram", "train", "subway", "pedestrian"))
        if info.runway or info.taxiway:
            direction = 0
        elif component_indices[C_ROAD] in edge.components and info.default_direction is not None:
            direction = info.default_direction
        elif kind in {"RAIL", "METRO", "TRAM"}:
            direction = _track_direction(info, stats.get("track_twoway", False))
        else:
            direction = 0
        lane_summary = {"car_lane_count": stats.get("car", 0), "direction": direction} if has_lanes else None
        record: dict[str, Any] = {
            "id": edge.entity, "kind": kind, "start_id": edge.start, "end_id": edge.end,
            "geometry": {"points": [{"x": round(float(p[0]), 3), "y": round(float(p[1]), 3),
                                     "z": round(float(p[2]), 3)} for p in center]},
        }
        # 上游 IsSurfaceNetworkKind(kind) 时生成 footprint，点数 ≥ 4 才写出；格式同上游 [[x, z], ...]。
        if kind in {"ROAD", "BEAUTIFICATION"}:
            footprint = outline.footprint(edge.entity, width)
            if footprint is None:
                footprint = build_footprint(center, width)
                footprint_fallback += 1
            if len(footprint) >= 4:
                record["footprint"] = {"points": [[x, z] for x, z in footprint]}
        record.update({
            "mode": mode, "width": round(float(width), 3), "level": level,
            "lane_summary": lane_summary, "transit_for": None, "path_segment_ids": [], "platform": False,
            "name": info.name, "display_name": "", "game_name": "", "source_raw": info.name,
        })
        if kind == "ROAD":
            facts = car_navigation(context.lanes.of_edge(edge.entity), catalog, context.lanes,
                                   edge.entity, issues)
            record["car_access"] = facts.access()
            record["car_speed"] = facts.speed()
            street = context.edge_streets.get(edge.entity)
            if street and street.get("name"):
                # 街道名：自定义名优先，否则按存档中的随机本地化索引查名称表（与游戏一致）。
                record["display_name"] = street["name"]
                record["game_name"] = street.get("name_en") or street["name"]
                context.road_segments_game_named += 1
        networks_payload.append(record)
        exported_network_ids.append(edge.entity)
        kinds[kind] = kinds.get(kind, 0) + 1
        modes[edge.entity] = {
            "car": stats.get("car", 0), "bicycle": stats.get("bicycle", 0), "bus": stats.get("bus", 0),
            "tram": stats.get("tram", 0), "train": stats.get("train", 0), "subway": stats.get("subway", 0)}
        # 轨道叠加层：道路上承载的 tram/train/subway（上游 AddTrackOverlays）。
        for track_kind, key, transit in (("TRAM", "tram", "TRAM"), ("RAIL", "train", "TRAIN"), ("METRO", "subway", "METRO")):
            if stats.get(key, 0) and kind != track_kind:
                overlay_id = next_network_id
                next_network_id -= 1
                derived_networks.append({
                    "id": overlay_id, "kind": track_kind, "start_id": edge.start, "end_id": edge.end,
                    "geometry": record["geometry"], "mode": mode, "width": record["width"],
                    "lane_summary": None, "transit_for": None, "path_segment_ids": [], "platform": False,
                    "name": info.name, "display_name": "", "source_raw": "track_overlay"})
                derived_roles[overlay_id] = {"source_entity": edge.entity, "role": "track_overlay", "mode": track_kind}

    network_modes_json = {str(network_id): value for network_id, value in sorted(modes.items())}
    derived_networks_json = dict(derived_roles)
    counters = {
        "nodes": len(nodes_payload) + len(derived_nodes), "networks": len(networks_payload) + len(derived_networks),
        "network_kinds": kinds, "networks_skipped_airspace": skipped_airspace,
        "networks_skipped_marker": skipped_marker, "road_segments_custom_named": 0,
        "road_segments_named": context.road_segments_game_named,
        # 道路轮廓：移植 BuildRoadFootprint 生成的数量，以及重建失败而退回"中心线 ± 宽/2"的数量。
        "road_footprints": int(outline.counters.get("footprints", 0)),
        "road_footprints_fallback": footprint_fallback,
    }
    payload = {"nodes": nodes_payload + derived_nodes, "networks": networks_payload + derived_networks,
               "_network_state": {"node_ids": sorted(exported_nodes), "network_ids": exported_network_ids,
                                  "derived_node_keys": {f"{k[0]}|{k[1]}|{k[2]}": v for k, v in node_keys.items()},
                                  "next_node_id": next_node_id, "next_network_id": next_network_id}}
    issues.warn("NETWORK_COMPOSITION_APPROXIMATED",
                "组合实体不随存档保存：道路宽度取 Prefab 默认宽度，横断面统计取同 Prefab 边的中位数，"
                "方向取 Prefab 默认方向，道路自定义名为近似")
    issues.warn("ROAD_OUTLINE_RECONSTRUCTED",
                "道路多边形轮廓按存档重建：EdgeGeometry/NodeGeometry/Roundabout 不存盘，边界取中心线的偏移曲线"
                "（偏移量来自存档车道），节点转角取到节点中心的直线，环岛端沿外圈展开并按内圈半径裁出内圈")
    return DomainResult("network", payload, counters, issues,
                        {"network_modes": network_modes_json, "derived_networks": derived_networks_json,
                         "road_outline": outline.extension()})
