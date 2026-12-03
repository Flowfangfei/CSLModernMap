"""车道索引：按所属边（``Game.Common.Owner``）组织的车道实体只读视图。

网络域用它生成汽车通行事实（``car_access`` / ``car_speed``，复刻
``CarNavigationExport.cs``），交通域用它生成车道级拥堵快照（复刻 ``TrafficExport.cs``）。

车道相关布局（IL：各类型 ``Serialize(IWriter)``）：

- ``Game.Net.Lane`` 24 B（滤波步长 24）：三个 8 B ``PathNode``，**不含**所属边与标志；
  所属边来自 ``Owner.m_Owner``，类型来自车道 Prefab。
- ``Game.Net.EdgeLane``：变长——先写 1 字节编码，编码为 0 时再写 ``float2 m_EdgeDelta``。
  编码由 ``m_EdgeDelta`` 是否命中 (0, 0.5, 1) 的组合决定：

  ======  =============  =========================
  code    (x, y)         含义（y > x 为沿边正方向）
  ======  =============  =========================
  1       (0, 0.5)       正向前半段
  2       (0.5, 1)       正向后半段
  3       (0, 1)         正向全段
  4       (1, 0.5)       反向后半段
  5       (0.5, 0)       反向前半段
  6       (1, 0)         反向全段
  0       自定义         其后跟 float2
  ======  =============  =========================

- ``Game.Net.CarLane`` 27 B：m_AccessRestriction(i32) m_Flags(i32) m_DefaultSpeedLimit(f32)
  m_SpeedLimit(f32) m_Curviness(f32) m_CarriagewayGroup(u16) m_BlockageStart(u8)
  m_BlockageEnd(u8) m_CautionStart(u8) m_CautionEnd(u8) m_FlowOffset(u8)。
- ``Game.Net.LaneFlow`` 40 B：m_Duration(float4) m_Distance(float4) m_Next(float2)。
- ``Game.Net.Curve`` 48 B（滤波步长 12）：m_Bezier。
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct

import numpy as np

from .savegame import FLAG_EMPTY, SaveGameData

C_LANE = "Game.Net.Lane"
C_OWNER = "Game.Common.Owner"
C_PREFAB_REF = "Game.Prefabs.PrefabRef"
C_CURVE = "Game.Net.Curve"
C_MASTER_LANE = "Game.Net.MasterLane"
C_SECONDARY_LANE = "Game.Net.SecondaryLane"
C_NODE_LANE = "Game.Net.NodeLane"
C_EDGE_LANE = "Game.Net.EdgeLane"
C_CAR_LANE = "Game.Net.CarLane"
C_LANE_FLOW = "Game.Net.LaneFlow"
C_DELETED = "Game.Common.Deleted"
C_TEMP = "Game.Tools.Temp"

CAR_LANE_FLAGS = {
    "Invert": 0x4,
    "Twoway": 0x80,
    "IsSecured": 0x100,
    "Runway": 0x200,
    "ForbidBicycles": 0x4000,
    "PublicOnly": 0x8000,
    "Highway": 0x10000,
    "Forbidden": 0x40000000,
}

#: ``EdgeLane`` 标准编码 → ``m_EdgeDelta``。
EDGE_DELTA_CODES: dict[int, tuple[float, float]] = {
    1: (0.0, 0.5), 2: (0.5, 1.0), 3: (0.0, 1.0),
    4: (1.0, 0.5), 5: (0.5, 0.0), 6: (1.0, 0.0),
}

CAR_LANE = np.dtype([
    ("m_AccessRestriction", "<i4"), ("m_Flags", "<i4"),
    ("m_DefaultSpeedLimit", "<f4"), ("m_SpeedLimit", "<f4"), ("m_Curviness", "<f4"),
    ("m_CarriagewayGroup", "<u2"), ("m_BlockageStart", "u1"), ("m_BlockageEnd", "u1"),
    ("m_CautionStart", "u1"), ("m_CautionEnd", "u1"), ("m_FlowOffset", "u1"),
])
LANE_FLOW = np.dtype([("m_Duration", "<f4", (4,)), ("m_Distance", "<f4", (4,)), ("m_Next", "<f4", (2,))])
CURVE = np.dtype([("pts", "<f4", (4, 3))])


def decode_edge_lane_block(block, count: int) -> list[tuple[float, float] | None]:
    """解码一个原型段的 ``EdgeLane`` 块，返回每个实体的 ``m_EdgeDelta``。

    核心层已能解码全是标准编码的块（每实体 1 字节）；含自定义 delta 的块由核心层
    标记为未解码并保留原始字节，这里按变长规则补解。
    """
    if block.decoded:
        if block.record_size != 1:
            raise ValueError(f"EdgeLane: 意外的记录宽度 {block.record_size}")
        codes = np.frombuffer(block.data, dtype=np.uint8)
        if len(codes) != count:
            raise ValueError("EdgeLane: 记录数与实体数不符")
        if codes.min(initial=1) == 0:
            raise ValueError("EdgeLane: 解码块中出现了编码 0")
        return [EDGE_DELTA_CODES[int(code)] for code in codes]
    raw = block.raw
    pos = 0
    result: list[tuple[float, float] | None] = []
    for _ in range(count):
        if pos >= len(raw):
            raise ValueError("EdgeLane: 变长块提前结束")
        code = raw[pos]
        pos += 1
        if code == 0:
            if pos + 8 > len(raw):
                raise ValueError("EdgeLane: 自定义 delta 不完整")
            result.append(struct.unpack_from("<ff", raw, pos))
            pos += 8
        else:
            result.append(EDGE_DELTA_CODES[code])
    if pos != len(raw):
        raise ValueError(f"EdgeLane: 变长块有 {len(raw) - pos} 字节未归属任何实体")
    return result


@dataclass(frozen=True)
class LaneRecord:
    entity: int
    owner: int
    prefab_ref: int                        # PrefabRef.m_Prefab 指向的 prefab 实体索引；-1 为空
    master: bool
    secondary: bool
    node_lane: bool
    deleted: bool
    temp: bool
    delta: tuple[float, float] | None      # EdgeLane.m_EdgeDelta；无 EdgeLane 为 None
    curve: np.ndarray | None               # (4, 3) 贝塞尔控制点；无 Curve 为 None
    car_flags: int | None                 # CarLane.m_Flags；无 CarLane 为 None
    speed_limit: float | None             # CarLane.m_SpeedLimit（有效限速，m/s）
    duration: np.ndarray | None           # LaneFlow.m_Duration（4 个时段）
    distance: np.ndarray | None           # LaneFlow.m_Distance

    @property
    def is_edge_sub_lane(self) -> bool:
        """边的本体车道：非主车道、非次要车道、非节点车道。"""
        return not (self.master or self.secondary or self.node_lane)


class LaneIndex:
    """按边分组的车道索引；只读。"""

    def __init__(self, save: SaveGameData) -> None:
        self._save = save
        self._lanes: dict[int, list[LaneRecord]] = {}
        self._build()

    def _build(self) -> None:
        save = self._save
        index = {name: (save.component_index(name) if save.has_component(name) else None)
                 for name in (
            C_CURVE, C_MASTER_LANE, C_SECONDARY_LANE, C_NODE_LANE, C_EDGE_LANE,
            C_CAR_LANE, C_LANE_FLOW, C_DELETED, C_TEMP)}
        for archetype in save.archetypes_with(C_LANE, C_OWNER, C_PREFAB_REF):
            arch = save.archetypes[archetype]
            blocks = save.archetype_blocks(archetype)
            owners = blocks[C_OWNER].require().records("<i4")
            prefabs = blocks[C_PREFAB_REF].require().records("<i4")
            master = index[C_MASTER_LANE] in arch.serializers
            secondary = index[C_SECONDARY_LANE] in arch.serializers
            node_lane = index[C_NODE_LANE] in arch.serializers
            deleted = index[C_DELETED] in arch.serializers
            temp = index[C_TEMP] in arch.serializers
            curves = (blocks[C_CURVE].records(CURVE)["pts"] if C_CURVE in blocks
                      and blocks[C_CURVE].decoded else None)
            car = (blocks[C_CAR_LANE].records(CAR_LANE) if C_CAR_LANE in blocks
                   and blocks[C_CAR_LANE].decoded and blocks[C_CAR_LANE].record_size == 27 else None)
            flow = (blocks[C_LANE_FLOW].records(LANE_FLOW) if C_LANE_FLOW in blocks
                    and blocks[C_LANE_FLOW].decoded and blocks[C_LANE_FLOW].record_size == 40 else None)
            deltas = (decode_edge_lane_block(blocks[C_EDGE_LANE], arch.entity_count)
                      if C_EDGE_LANE in blocks else None)
            for row in range(arch.entity_count):
                entity = arch.entity_start + row
                self._lanes.setdefault(int(owners[row]), []).append(LaneRecord(
                    entity=entity, owner=int(owners[row]),
                    prefab_ref=int(prefabs[row]),
                    master=master, secondary=secondary, node_lane=node_lane,
                    deleted=deleted, temp=temp,
                    delta=deltas[row] if deltas is not None else None,
                    curve=curves[row].astype(np.float64) if curves is not None else None,
                    car_flags=int(car[row]["m_Flags"]) if car is not None else None,
                    speed_limit=(float(car[row]["m_SpeedLimit"]) if car is not None else None),
                    duration=(np.asarray(flow[row]["m_Duration"], dtype=np.float64) if flow is not None else None),
                    distance=(np.asarray(flow[row]["m_Distance"], dtype=np.float64) if flow is not None else None),
                ))

    def prefab_id(self, catalog, lane: LaneRecord) -> int | None:
        """车道 Prefab 的 PrefabID；引用为空或已废弃时为 ``None``。"""
        if lane.prefab_ref < 0:
            return None
        prefab_id = catalog.prefab_id_of(lane.prefab_ref)
        return prefab_id if prefab_id is not None and 0 <= prefab_id < len(catalog) else None

    def of_edge(self, edge: int) -> list[LaneRecord]:
        """返回某条边的全部车道（含主车道与节点车道），按实体顺序。"""
        return list(self._lanes.get(int(edge), ()))

    def __len__(self) -> int:
        return len(self._lanes)


def edge_delta_is_usable(delta: tuple[float, float]) -> bool:
    """上游判定：两端都落在 (0,1) 的不同位置才参与方向与限速汇总。"""
    x, y = delta
    if not (math.isfinite(x) and math.isfinite(y)):
        return False
    return not (min(x, y) > 0.5 or max(x, y) <= 0.5)
