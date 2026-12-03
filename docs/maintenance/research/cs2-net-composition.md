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

道路自定义名（聚合实体 `Game.Net.Aggregated` 不存盘，边→聚合的重建规则未确定）、`EdgeGeometry/NodeGeometry` 的精确足迹裁切为近似。道路多边形轮廓已移植上游算法并按存档重建输入（见第 4 节）：边界偏移来自存档车道，节点转角与环岛外圈为近似。内容包目录（见 `cs2-content-format.md`）可补齐 `ui_group` 与精确的 `section_invert`。

## 4. 道路几何组件的存档布局（`Cs2Geometry.BuildRoadFootprint` 所需）

上游 `codemod/CS2/Systems/Cs2Geometry.cs` 的 `BuildRoadFootprint` 读 `EdgeGeometry`、`StartNodeGeometry`、`EndNodeGeometry`、`Roundabout`、`ConnectedEdge`、`Node`。在 `昭平 3.cok`（1.6.4f1）与 `昭平 4.cok`（1.7.0f1）的类型表（`save.component(name).flags`）中实测：

| 类型 | flags | 存档记录 | 说明 |
| --- | --- | --- | --- |
| `Game.Net.EdgeGeometry` | 1（Empty） | **无数据块** | 全部 65 个边原型都带此标签（12577 条边） |
| `Game.Net.StartNodeGeometry` / `Game.Net.EndNodeGeometry` | 1 | 无数据块 | 同上 |
| `Game.Net.NodeGeometry` | 1 | 无数据块 | 节点上（74 原型 / 13512 节点） |
| `Game.Net.Roundabout` | 1 | 无数据块；`m_Radius` 不存盘 | 4 原型 / 9 实体（含 1 个尽端 `CulDeSacXL03`） |
| `Game.Net.ConnectedEdge` | 1 | 无数据块 | 节点上的缓冲区标签，内容由 `Edge.m_Start/m_End` 反查 |
| `Game.Net.Composition` / `Game.Net.Aggregated` | 1 | 无数据块 | 读档后由 `NetComponentsSystem` 重建 |
| `Game.Net.Node` | 34 | 28 B（滤波步长 28） | m_Position float3, m_Rotation quaternion |
| `Game.Net.Edge` | 2 | 8 B | m_Start, m_End |
| `Game.Net.Curve` | 34 | 48 B（滤波步长 12） | m_Bezier（`m_Length` 不序列化） |
| `Game.Objects.Attached` | 2 | **8 B** | m_Parent(i32), m_CurvePosition(f32)（IL：`Serialize` 两次 `Write`） |
| `Game.Prefabs.NetObjectData` | 2 | **12 B** | CompositionFlags：m_General(u32), m_Left(u32), m_Right(u32) |
| `Game.Prefabs.ObjectGeometryData` | 2 | **72 B** | m_Bounds Bounds3(6×f32), m_Size f3, m_Pivot f3, m_LegSize f3, m_LegOffset f2, m_Flags(u32) |

这些 Empty 类型在 IL 中没有 `Serialize`/`GetStride`（`IEmptySerializable`），数据由游戏读档后重建：`Game.Net.NetComponentsSystem.CheckNodeComponentsJob` 设置 `Composition`/`Roundabout` 标签并计算
`Roundabout.m_Radius = max(Select(CalculateRoundaboutSize(pieces, nodeComposition).x/.y, isEnd) + 节点几何.m_MiddleRadius)`（依赖不存盘的 `NetCompositionPiece`/`NetCompositionData`）；
`Game.Net.GeometrySystem` 的 9 个 Job（`CalculateEdgeGeometry` 1056 行 IL、`CalculateNodeGeometry` 997 行 IL 等）用 `OffsetCurveLeftSmooth` 等计算几何。完整复刻超出离线导出器的范围，因此 `cs2_offline/road_outline.py` 分两层：

- **纯几何移植**：`build_road_footprint` / `build_centerline` 及辅助函数逐行对照 C#，`MathUtils` 语义取自 `Colossal.Mathematics.dll` 的 IL：`Length(Bezier4x3)` 为 16 段折线长度；`Distance(Bezier4x3, float2, out t)` 为 16 段折线最近点加 4 步细化（细化只向左修正，点在曲线上时 t 偏小 1/64）；`Distance(Line2, float2, out t)` 为 `select(0, saturate(dot(ab,ap)/dot(ab,ab)), denom≠0)`；`float3.Equals` 以 float32 精度精确比较。内存中的结构（IL 字段表）：`Segment { Bezier4x3 m_Left; Bezier4x3 m_Right; float2 m_Length }`，`EdgeGeometry { Segment m_Start; Segment m_End; Bounds3 m_Bounds }`，`EdgeNodeGeometry { Segment m_Left; Segment m_Right; Bezier4x3 m_Middle; Bounds3 m_Bounds; float4 m_SyncVertexTargetsLeft/Right; float m_MiddleRadius }`，`StartNodeGeometry/EndNodeGeometry { EdgeNodeGeometry m_Geometry }`，`Roundabout { float m_Radius }`。
- **存档重建**（`RoadOutlineBuilder`）：
  - `ConnectedEdge` 由 `Edge.m_Start/m_End` 反查，精确；`IsTerminus` 中 `Game.Net.Road`/轨道标签存盘（精确），组合类别用 Prefab 类型近似（`RoadPrefab` 边全部带 `Road`；`PathwayPrefab` 计入 pathRoadCount）。
  - `BuildRoadGeometryContext` 的 attachedRadius 精确复现：`Attached.m_Parent` → `PrefabRef` → `NetObjectData.m_General & Roundabout(0x40)` 且 `ObjectGeometryData.m_Flags & Circular(0x1)` 时半径 = `cmax(m_Size.xz)/2`（`CircularLeg(0x100)` 时取 `min(…, cmax(m_LegSize.xz)/2)`）。本档 9 个环岛节点都有附着对象（SmallRoundabout01 3.0、MediumRoundabout01 7.0、LargeRoundabout01 11.0、XLRoundabout05 15.0、CulDeSacXL03 15.0、SmallRoundabout06 2.97）。无附着对象时 `m_Radius` 用环形车道外沿近似。
  - `EdgeGeometry`：左右边界 = `Curve.m_Bezier` 的偏移曲线（控制点按切向左法线偏移），每侧拆成 `m_Start`/`m_End` 两段；偏移量按存档车道（`EdgeLane` + 车道 `Curve` + `NetLaneData.m_Width`）取本侧最外侧车道外沿，再按比例分配到组合宽度（Small Road：人行道 ±6.5 宽 3 → ±8；Medium Road Divided：±10.5 宽 3 → ±12），无稳定车道时对称 `width/2`。
  - 普通节点：转角曲线取边界端点到节点位置的直线（游戏按 `m_NodeOffset` 裁切，不存盘）；边曲线端点与节点位置 72.6% 重合、6.8% 相差 ≥ 2 m，此时转角三角形把多边形延伸到节点中心（与上游一致）。
  - 环岛端：边曲线端点落在环岛中心（0～3.8 m），中心线裁切到进入环外沿的位置；环外沿半径取"曲线落在以节点为圆心的圆上"的节点车道（代数圆拟合）的最大半径（如 XLRoundabout05 27.7、LargeRoundabout01 18.3、CulDeSacXL03 22.0）；前段沿外圈展开、后段绕到远端点后转入内圈点，`InterpolateRoundabout` 的弧经过内圈朝向进入边的一侧并排除整座岛。
  - 输出 `"footprint": {"points": [[x, z], ...]}`（与上游 `AppendFootprintPoints` 一致，毫米精度），仅 `IsSurfaceNetworkKind(kind)`（ROAD / BEAUTIFICATION）且点数 ≥ 4 时写出；计数器 `road_footprints` / `road_footprints_fallback`，`extensions.cs2.road_outline` 记录来源与跳过原因，并发出 `ROAD_OUTLINE_RECONSTRUCTED`。
