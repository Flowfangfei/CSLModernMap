# CS2 网络横断面（NetComposition）离线推导 — 研究笔记

组合实体（`NetCompositionData`/`NetCompositionLane` 等）不随存档保存，读档后由托管 Prefab 重建。离线推导所需的全部事实均已在 `昭平 3.cok` 上验证，实现见 `csmodernmap/cs2_offline/domains/network.py`。

## 1. 序列化布局（IL：各类型 `Serialize(IWriter)`）

| 类型 | 记录 | 字段顺序 |
| --- | --- | --- |
| `Game.Net.Node` | 28 B（滤波步长 28） | m_Position float3, m_Rotation quaternion |
| `Game.Net.Edge` | 8 B | m_Start, m_End |
| `Game.Net.Curve` | 48 B（滤波步长 12） | m_Bezier（Bezier4x3） |
| `Game.Net.Lane` | 24 B（滤波步长 24） | m_StartNode/m_MiddleNode/m_EndNode 各为一个 8 B `PathNode`（Entity + i32 节点偏移）。**不含所属边与标志**，所属边来自 `Game.Common.Owner.m_Owner` |
| `Game.Net.MasterLane` | 4 B | m_Group（int） |
| `Game.Net.Elevation` | 8 B | m_Elevation float2（起/终点抬高量，米） |
| `Game.Net.Upgraded` | 12 B | CompositionFlags（m_General/m_Left/m_Right）——含 `Elevated(0x10000)`/`Tunnel(0x20000)` |
| `Game.Prefabs.NetGeometryData` | 68 B | 4×Bounds1(min,max) → m_MergeLayers, m_IntersectLayers, m_Flags → **m_DefaultWidth**, m_ElevatedWidth, m_MinNodeOffset, m_ElevationLimit, m_MaxSlopeSteepness, m_Hanging |
| `Game.Prefabs.NetData` | 16 B | m_RequiredLayers, m_ConnectLayers, m_LocalConnectLayers, m_NodePriority |
| `Game.Prefabs.RoadData` | 8 B | m_SpeedLimit, m_Flags（`DefaultIsForward=8`、`UseHighwayRules=0x10`、`DefaultIsBackward=0x20`） |
| `Game.Prefabs.TrackData` | 5 B | m_TrackType(u8: Train=1/Tram=2/Subway=4), m_SpeedLimit |
| `Game.Prefabs.TaxiwayData` | 8 B | m_SpeedLimit, m_Flags（Runway=1, Airspace=2） |
| `Game.Prefabs.NetLaneData` | 12 B | m_PathfindPrefab, m_Flags（LaneFlags）, m_Width |
| `Game.Prefabs.CarLaneData` | 2 B | m_RoadTypes(u8: Car=1, Bicycle=16), m_MaxSize |
| `Game.Prefabs.TrackLaneData` | 1 B | m_TrackTypes |

`m_DefaultWidth` 即组合宽度：Small Road 16、Medium Road 24、Large Road 32、Alley/Gravel Road 8、Highway Oneway-1 lane 8、Highway Twoway-2 lanes 12、Twoway Train Track 8、Double Train/Subway Track 12、Pavement Path 3、航道 210。

## 2. 推导规则

- **车道归属**：带 `Game.Net.EdgeLane` 的车道实体（排除 `NodeLane` 与 `MasterLane`），`Owner.m_Owner` = 边。
- **横断面**：同一 Prefab 的边里取**最干净的边**（车道总数最少）的类别计数。升级过的边会把组合拆成双层，所有车道成倍出现，不能用均值/中位数。实例：Small Road = 2 车行 + 2 人行 + 2 停车；Medium Road = 6 车行 + 2 自行车道 + 2 人行；Large Road = 8 车行；Highway Oneway-2 lanes = 3 车行。
- **类别位**：`CarLaneData.m_RoadTypes & Car` → 车行；`== Bicycle` → 自行车道；`NetLaneData.m_Flags & PublicOnly(0x4000)` → 公交专用；`TrackLaneData.m_TrackTypes` 的 Tram(2)/Train(1)/Subway(4)；`& Pedestrian(0x10)` → 人行道；`& OnWater(0x8000)` 或 Prefab 含 `WaterwayData` → 水道（不导出）。
- **方向**：`RoadData.m_Flags` 仅 `DefaultIsForward` → 1，仅 `DefaultIsBackward` → -1，否则 0；轨道看车道 `Twoway(0x80)` 与名称（Double/Twoway → 0，Oneway → 1）。
- **类型**（上游 `GetNetworkKind` 顺序）：Airspace → 跳过；水道 → 跳过；`Game.Net.Marker` 且非跑道/滑行道 → 跳过；跑道/滑行道 → ROAD；`PathwayData` → BEAUTIFICATION；`Game.Net.Road` → ROAD；Tram/Subway/Train → TRAM/METRO/RAIL。
- **形态**：`Upgraded.m_General & Tunnel` → TUNNEL；`& Elevated` → ELEVATED；否则 `Elevation` 均值 < -1 → TUNNEL、> 1 → ELEVATED（与上游节点规则一致）；否则含 `BridgeData` 的 Prefab → ELEVATED；其余 GROUND。高架边用 `m_ElevatedWidth`。
- **尺寸组**：上游用 `UIObjectData.m_Group`（不存盘）；离线按名称前缀 Large/Medium/Small 推断，否则沿用上游宽度阈值（≥ 24 → MAIN）。

## 2b. 车道、通行特性与交通统计的布局

| 类型 | 记录 | 字段顺序 |
| --- | --- | --- |
| `Game.Net.EdgeLane` | 变长 | 1 字节编码（`m_EdgeDelta` 命中 (0,0.5,1) 组合时为 1～6，否则 0 并在后跟 float2）：1=(0,0.5) 2=(0.5,1) 3=(0,1) 4=(1,0.5) 5=(0.5,0) 6=(1,0) |
| `Game.Net.CarLane` | 27 B | m_AccessRestriction(i32) m_Flags(i32) m_DefaultSpeedLimit(f32) m_SpeedLimit(f32) m_Curviness(f32) m_CarriagewayGroup(u16) m_BlockageStart/End(u8) m_CautionStart/End(u8) m_FlowOffset(u8) |
| `Game.Net.LaneFlow` | 40 B | m_Duration(float4) m_Distance(float4) m_Next(float2) |
| `Game.Net.Road` | 65 B | m_TrafficFlowDuration0/1(float4) m_TrafficFlowDistance0/1(float4) m_Flags(u8) |
| `Game.Net.TrafficLights` | 6 B | m_State m_Flags m_SignalGroupCount m_CurrentSignalGroup m_NextSignalGroup m_Timer（均 u8） |
| `Game.Prefabs.CarLaneData` | 2 B（1.6.4）/ 4 B（1.7.0） | m_RoadTypes(u8) m_MaxSize(u8) [1.7.0 起] m_RestrictedCarTypes(u16) |

`Game.Net.CarLaneFlags`（Game.Net）：Twoway=0x80，PublicOnly=0x8000，Runway=0x200，Forbidden=0x40000000。车道曲线（`Game.Net.Curve`）同样存盘，因此车道在中横断面上的位置可由曲线与 `m_EdgeDelta` 还原。实现见 `cs2_offline/lanes.py`、`domains/traffic.py`。

## 3. 与上游的差距

道路自定义名（聚合实体 `Game.Net.Aggregated` 不存盘，边→聚合的重建规则未确定）、`EdgeGeometry/NodeGeometry` 的精确足迹裁切、环形交叉口（`Cs2Geometry` 的 roundabout 逻辑）为近似或未实现。内容包目录（见 `cs2-content-format.md`）可补齐 `ui_group` 与精确的 `section_invert`。
