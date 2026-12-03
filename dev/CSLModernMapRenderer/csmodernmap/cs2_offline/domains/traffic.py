"""交通拥堵快照：从存档中的原生交通统计还原渲染器的交通图层。

复刻 ``TrafficExport.cs`` 与 ``TrafficSnapshotMath.cs``：

- 路段流速：``Game.Net.Road`` 的两个时段各 4 个时间桶的流量时长/距离相加后按时段权重加权；
  ``flow = Σ wᵢ·min(1, distanceᵢ/durationᵢ)``，拥堵 = 1 − flow。
- 车道流速：``Game.Net.LaneFlow`` 同样计算；车道在路段中横断面上的位置由车道曲线与
  ``EdgeLane.m_EdgeDelta`` 得到（上游的 ``edge-midpoint-cross-section``）。
- 路段拥堵：有有效车道时取按车道宽加权的车道拥堵均值，否则退回路段流速。
- 信号灯：``Game.Net.TrafficLights``（铁路道口只记事实，不计为道路信号灯）。

时段权重来自存档元数据中的保存时刻（``simulationDate`` 的时:分 → 一天内的比例），
对应上游 ``TimeSystem.normalizedTime``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any

import numpy as np

from ..issues import DomainResult, IssueCollector
from .network import car_lane_data
from ..lanes import CURVE, CAR_LANE_FLAGS, LaneIndex, LaneRecord, edge_delta_is_usable
from ..prefabs import PrefabCatalog
from ..savegame import SaveGameData

C_ROAD = "Game.Net.Road"
C_CURVE = "Game.Net.Curve"
C_EDGE = "Game.Net.Edge"
C_TRAFFIC_LIGHTS = "Game.Net.TrafficLights"
C_NODE = "Game.Net.Node"
P_NET_LANE = "Game.Prefabs.NetLaneData"
P_CAR_LANE = "Game.Prefabs.CarLaneData"

ROAD = np.dtype([
    ("m_TrafficFlowDuration0", "<f4", (4,)), ("m_TrafficFlowDuration1", "<f4", (4,)),
    ("m_TrafficFlowDistance0", "<f4", (4,)), ("m_TrafficFlowDistance1", "<f4", (4,)),
    ("m_Flags", "u1"),
])
TRAFFIC_LIGHTS = np.dtype([
    ("m_State", "u1"), ("m_Flags", "u1"), ("m_SignalGroupCount", "u1"),
    ("m_CurrentSignalGroup", "u1"), ("m_NextSignalGroup", "u1"), ("m_Timer", "u1"),
])
NODE = np.dtype([("pos", "<f4", 3), ("rot", "<f4", 4)])

TRAFFIC_LIGHT_STATE_NAMES = {0: "None", 1: "Beginning", 2: "Ongoing", 3: "Ending",
                             4: "Changing", 5: "Extending", 6: "Extended"}
TRAFFIC_LIGHT_FLAG_LEVEL_CROSSING = 0x1
TRAFFIC_LIGHT_FLAG_MOVEABLE_BRIDGE = 0x2

SNAPSHOT_SCHEMA = "1.2"


# ------------------------------------------------------------------ 数学（TrafficSnapshotMath）--


def _finite(value: float) -> bool:
    return math.isfinite(value)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def weights(normalized_time: float) -> list[float]:
    """四个时间桶的插值权重；``normalized_time`` 为一天内的比例（0～1）。"""
    if not _finite(normalized_time):
        raise ValueError("normalized_time must be finite")
    h = (normalized_time - math.floor(normalized_time)) * 4.0
    return [_clamp(max(h - 3.0, 1.0 - h)), _clamp(1.0 - abs(h - 1.0)),
            _clamp(1.0 - abs(h - 2.0)), _clamp(1.0 - abs(h - 3.0))]


def flow(duration, distance, w) -> float:
    """相对流速 0～1；任一有效时段的统计缺失/无效时返回 -1。"""
    result = 0.0
    for i in range(4):
        if w[i] <= 0:
            continue
        d, s = float(duration[i]), float(distance[i])
        if not _finite(d) or not _finite(s) or d <= 0 or s < 0:
            return -1.0
        result += w[i] * min(1.0, s / d)
    return _clamp(result)


def volume(duration, distance, w) -> float:
    if flow(duration, distance, w) < 0:
        return -1.0
    result = 0.0
    for i in range(4):
        if w[i] > 0:
            result += w[i] * float(distance[i]) * 8.0 / 3.0
    return result if result <= np.finfo(np.float32).max else -1.0


def normalized_time_from_simulation_date(date: dict | None) -> float | None:
    """存档元数据 ``simulationDate`` → 一天内的比例；缺字段时为 ``None``。"""
    if not isinstance(date, dict) or "hour" not in date:
        return None
    try:
        hour = float(date.get("hour", 0))
        minute = float(date.get("minute", 0))
    except (TypeError, ValueError):
        return None
    return ((hour + minute / 60.0) / 24.0) % 1.0


# ------------------------------------------------------------------ 几何 --


def _bezier(pts: np.ndarray, t: float) -> np.ndarray:
    u = 1.0 - t
    return u ** 3 * pts[0] + 3 * u ** 2 * t * pts[1] + 3 * u * t ** 2 * pts[2] + t ** 3 * pts[3]


def _vec(value: np.ndarray) -> dict[str, float]:
    return {"x": round(float(value[0]), 3), "y": round(float(value[1]), 3), "z": round(float(value[2]), 3)}


# ------------------------------------------------------------------ 域实现 --


@dataclass
class _RoadStats:
    road_flow: float
    volume: float


@dataclass
class _Context:
    save: SaveGameData
    catalog: PrefabCatalog
    lanes: LaneIndex
    w: list[float]
    road: dict[int, _RoadStats] = field(default_factory=dict)
    edge_curve: dict[int, np.ndarray] = field(default_factory=dict)

    @classmethod
    def build(cls, save: SaveGameData, catalog: PrefabCatalog, w: list[float], options: dict | None = None) -> "_Context":
        context = cls(save, catalog, (options.get("lane_index") if options else None) or LaneIndex(save), w)
        for archetype in save.archetypes_with(C_ROAD):
            arch = save.archetypes[archetype]
            block = save.archetype_block(archetype, C_ROAD)
            if block is None or not block.decoded or block.record_size != ROAD.itemsize:
                continue
            rows = block.records(ROAD)
            for row in range(arch.entity_count):
                record = rows[row]
                duration = record["m_TrafficFlowDuration0"].astype(np.float64) + record["m_TrafficFlowDuration1"]
                distance = record["m_TrafficFlowDistance0"].astype(np.float64) + record["m_TrafficFlowDistance1"]
                road_flow = flow(duration, distance, w)
                context.road[arch.entity_start + row] = _RoadStats(road_flow, volume(duration, distance, w))
        for archetype in save.archetypes_with(C_EDGE, C_CURVE):
            arch = save.archetypes[archetype]
            block = save.archetype_block(archetype, C_CURVE)
            if block is None or not block.decoded or block.record_size != CURVE.itemsize:
                continue
            curves = block.records(CURVE)["pts"]
            for row in range(arch.entity_count):
                context.edge_curve[arch.entity_start + row] = curves[row].astype(np.float64)
        return context

    def read_lane(self, lane: LaneRecord, index: int, center: np.ndarray, normal: np.ndarray) -> dict | None:
        """复刻 ``TrafficExport.ReadLane``：返回车道记录，不满足条件时返回 ``None``。"""
        if (lane.car_flags is None or lane.delta is None or lane.curve is None
                or lane.prefab_ref < 0 or lane.master or lane.secondary or lane.deleted or lane.temp):
            return None
        if lane.car_flags & (CAR_LANE_FLAGS["Runway"] | CAR_LANE_FLAGS["Forbidden"]):
            return None
        if not edge_delta_is_usable(lane.delta):
            return None
        prefab_id = self.lanes.prefab_id(self.catalog, lane)
        if prefab_id is None:
            return None
        blocks = self.catalog.blocks_of_id(prefab_id)
        net_lane = blocks.get(P_NET_LANE)
        if net_lane is None or not net_lane.decoded or net_lane.record_size != 12:
            return None
        row = self.catalog.row_of(prefab_id) or 0
        decoded = car_lane_data(blocks.get(P_CAR_LANE), row)
        if decoded is None:
            return None
        road_types = decoded[0]
        if not road_types & 0x1:   # Game.Net.RoadTypes.Car
            return None
        width = float(net_lane.records([("m_PathfindPrefab", "<i4"), ("m_Flags", "<u4"), ("m_Width", "<f4")])[row]["m_Width"])
        if not _finite(width) or width <= 0:
            return None
        dx, dy = lane.delta
        lane_t = (0.5 - dx) / (dy - dx)
        offset = _bezier(lane.curve, lane_t) - center
        position = float(offset[0] * normal[0] + offset[2] * normal[1])
        if not _finite(position):
            return None
        lane_flow = -1.0
        if lane.duration is not None and lane.distance is not None:
            lane_flow = flow(lane.duration, lane.distance, self.w)
        return {
            "lane_index": index, "lane_type": "Vehicle", "position": round(position, 3),
            "width": round(width, 3), "relative_speed": round(lane_flow, 4),
            "speed_limit_mps": (round(lane.speed_limit, 3)
                                if lane.speed_limit is not None and _finite(lane.speed_limit) and lane.speed_limit > 0
                                else None),
            "congestion": round(-1.0 if lane_flow < 0 else 1.0 - lane_flow, 4),
            "data_quality": 1 if lane_flow < 0 else 0,
            "direction": ("Both" if lane.car_flags & CAR_LANE_FLAGS["Twoway"]
                          else "Forward" if dy > dx else "Backward"),
            "public_only": bool(lane.car_flags & CAR_LANE_FLAGS["PublicOnly"]),
        }


def build(save: SaveGameData, catalog: PrefabCatalog, names, options: dict) -> DomainResult:
    issues = IssueCollector()
    normalized = normalized_time_from_simulation_date(options.get("simulation_date"))
    if normalized is None:
        normalized = 0.5
        issues.warn("TRAFFIC_TIME_UNKNOWN", "存档元数据缺少保存时刻，交通统计按等权时段计算")
    w = weights(normalized)
    network_payload = options.get("network_payload")
    if network_payload is None:
        return DomainResult("traffic", {}, {}, issues, {},
                            warnings=["缺少网络域结果，未生成交通快照"])
    node_payload = options.get("node_payload") or []
    context = _Context.build(save, catalog, w, options)

    captured_at = options.get("captured_at") or ""
    segments: list[dict] = []
    lights: list[dict] = []
    volumes: dict[str, float | None] = {}
    quality: dict[str, dict] = {}
    lane_count = 0
    valid_lanes = 0
    valid_segments = 0
    for network in network_payload:
        if network.get("kind") != "ROAD":
            continue
        entity = int(network["id"])
        stats = context.road.get(entity)
        if stats is None:
            continue
        points = [(p["x"], p["y"], p["z"]) for p in network["geometry"]["points"]]
        if len(points) < 2:
            continue
        key = str(entity)
        volumes[key] = None if stats.volume < 0 else round(stats.volume, 3)
        curve = context.edge_curve.get(entity)
        lanes: list[dict] = []
        if curve is not None:
            center = _bezier(curve, 0.5)
            tangent = curve[3] + curve[2] - curve[1] - curve[0]
            tx, tz = float(tangent[0]), float(tangent[2])
            length = math.hypot(tx, tz)
            if length >= 0.001:
                normal = (-tz / length, tx / length)
                index = 0
                seen: set[int] = set()
                for lane in context.lanes.of_edge(entity):
                    if lane.entity in seen:
                        continue
                    seen.add(lane.entity)
                    record = context.read_lane(lane, index, center, normal)
                    index += 1
                    if record is None:
                        continue
                    lanes.append(record)
        congestion_sum = 0.0
        valid_width = 0.0
        forward = backward = bus_lane = False
        for lane in lanes:
            if lane["direction"] in ("Forward", "Both"):
                forward = True
            if lane["direction"] in ("Backward", "Both"):
                backward = True
            bus_lane = bus_lane or lane.pop("public_only")
            if lane["congestion"] < 0:
                continue
            congestion_sum += lane["congestion"] * lane["width"]
            valid_width += lane["width"]
        congestion = (congestion_sum / valid_width if valid_width > 0
                      else (-1.0 if stats.road_flow < 0 else 1.0 - stats.road_flow))
        if congestion >= 0:
            valid_segments += 1
        quality[key] = {
            "entity_version": None,
            "source": "lane-flow" if valid_width > 0 else "road-flow",
            "valid": congestion >= 0,
            "reason": "available" if congestion >= 0 else "missing-or-invalid-active-time-bin",
        }
        lane_count += len(lanes)
        valid_lanes += sum(1 for lane in lanes if lane["relative_speed"] >= 0)
        segments.append({
            "segment_id": entity, "road_name": network.get("display_name") or "",
            "item_class": network.get("name") or "", "width": network.get("width") or 0.0,
            "node_a": _vec(np.asarray(points[0])), "node_b": _vec(np.asarray(points[-1])),
            "curve_points": [_vec(np.asarray(point)) for point in points[1:-1]],
            "lanes": lanes,
            "seg_stats": {
                "total_lanes": len(lanes), "vehicle_lanes": len(lanes),
                "one_way": forward != backward, "highway": network.get("level") == "HIGHWAY",
                "has_buslane": bus_lane, "weighted_avg_congestion": round(congestion, 4),
                "weighted_avg_relative_speed": round(-1.0 if congestion < 0 else 1.0 - congestion, 4),
            },
        })

    # 信号灯：只看网络域导出的节点；铁路道口与可移动桥只记事实。
    light_facts: dict[str, dict] = {}
    exported_nodes = {int(node["id"]): node for node in node_payload}
    for archetype in save.archetypes_with(C_TRAFFIC_LIGHTS, C_NODE):
        arch = save.archetypes[archetype]
        block = save.archetype_block(archetype, C_TRAFFIC_LIGHTS)
        node_block = save.archetype_block(archetype, C_NODE)
        if block is None or not block.decoded or block.record_size != TRAFFIC_LIGHTS.itemsize:
            continue
        rows = block.records(TRAFFIC_LIGHTS)
        for row in range(arch.entity_count):
            entity = arch.entity_start + row
            if entity not in exported_nodes:
                continue
            record = rows[row]
            flags = int(record["m_Flags"])
            if flags & TRAFFIC_LIGHT_FLAG_MOVEABLE_BRIDGE:
                continue
            crossing = bool(flags & TRAFFIC_LIGHT_FLAG_LEVEL_CROSSING)
            state = int(record["m_State"])
            light_facts[str(entity)] = {
                "kind": "level_crossing" if crossing else "traffic_light",
                "state": TRAFFIC_LIGHT_STATE_NAMES.get(state, str(state)),
                "flags": str(flags), "current_signal_group": int(record["m_CurrentSignalGroup"]),
            }
            if crossing:
                continue
            position = node_block.records(NODE)[row]["pos"] if node_block is not None and node_block.decoded else None
            lights.append({
                "node_id": entity,
                "position": _vec(position.astype(np.float64)) if position is not None else exported_nodes[entity]["pos"],
                "active": state != 0, "custom": False, "states": [],
            })

    snapshot = {
        "schema_version": SNAPSHOT_SCHEMA,
        "city_name": options.get("city_name") or "",
        "timestamp": captured_at,
        "simulation_paused": None,
        "segments": segments,
        "lights": lights,
        "stats": {
            "source": "cs2-native", "segments": len(segments), "valid_segments": valid_segments,
            "lanes": lane_count, "valid_lanes": valid_lanes, "lights": len(lights),
        },
    }
    simulation_date = options.get("simulation_date") or {}
    metadata = {
        "source": "cs2-offline-native", "method": "current-game-time-interpolation-v1",
        "normalized_time": round(normalized, 6), "frame_index": None,
        "game_time": (f"{simulation_date.get('year', 0):04d}-{int(simulation_date.get('month', 0)) + 1:02d}T"
                      f"{int(simulation_date.get('hour', 0)):02d}:{int(simulation_date.get('minute', 0)):02d}"
                      if isinstance(simulation_date, dict) and "hour" in simulation_date else None),
        "captured_at": captured_at, "simulation_paused": None,
        "weights": [round(value, 6) for value in w],
        "sampling": "latest-completed-native-statistics",
        "physical_speed_available": False, "vehicle_count_available": False,
        "lane_geometry": "edge-midpoint-cross-section",
        "volume_unit": "native-road-section-volume",
        "volumes": volumes, "road_quality": quality, "light_facts": light_facts,
    }
    counters = {
        "traffic_segments": len(segments), "traffic_valid_segments": valid_segments,
        "traffic_lanes": lane_count, "traffic_valid_lanes": valid_lanes, "traffic_lights": len(lights),
    }
    return DomainResult("traffic", {"traffic": snapshot}, counters, issues,
                        {"traffic_snapshot": metadata})
