# CS2 内容包 Prefab 元数据离线提取 — 研究报告

> 证据来源：`D:\project\cities_map\research\content-format\`（脚本与产物）。游戏目录与存档只读。
> 环境：游戏 1.6.4f1 / Unity 2022.3.71f1，Python 3.12 + dnfile 0.18 + UnityPy 1.25.4。

## 0. 结论摘要

1. **Odin 二进制格式已完全攻克**：`Prefabs_FreeUpdate02.cok` 全部条目、全部模组 Odin 条目均解析到末尾。
2. **基础游戏 prefab 不在任何 `.cok` 里**，而在 `Cities2_Data\resources.assets` 中以 Unity 原生序列化的 ScriptableObject（class 114）存储，**无 TypeTree**；字段布局由 dnfile 从 Game.dll 重建，转换器需要的类逐字节精确匹配（`StaticObjectPrefab` 14643/14643、`BuildingPrefab` 3925/3925、`UIObject` 2242/2242 …）。
3. **`UnityGUID:` 引用可离线解析**：`resources.assets` 内的 `PrefabsMap` 持久化了 49,181 条 GUID → prefab 对象映射。
4. **PrefabID → 内容包 prefab**：`PrefabID.m_Type` = C# 类短名、`m_Name` = `UnityEngine.Object.name`；目录以 `"<m_Type>/<m_Name>"` 为键（33,355 条），存档 PrefabSystem 段的 (类型, 名称) 可 1:1 查表。
5. **NetComposition 数据是运行时生成的**（`NetCompositionData`/`NetCompositionLane` 无 Serialize 方法），但可离线重建：宽度 = Surface 层 piece 宽度之和（Small/Medium/Large Road = 16/24/32 m），车道列表 + RoadTypes/TrackTypes/LaneFlags、`RoadPrefab.m_HighwayRules → UseHighwayRules` 等映射由 IL 核实。

## 1. 条目格式

- `.cok` 内容包是 ZIP（Stored）。`.cid` = 32 字节 ASCII 十六进制 Content ID（`Colossal.Hash128`）。
- `*.Prefab` 负载是 **Colossal 定制版 OdinSerializer 二进制流**（非 Unity SerializedFile）。文法（从 `Colossal.OdinSerializer.dll` 的 `BinaryDataWriter/Reader` IL 还原）：

```text
stream     := entry* EndOfStream(49)
entry      := u8 BinaryEntryType [name] payload          // name 仅 Named* 变体
string     := u8 flag(1=UTF-16LE,0=8bit) i32 charLen byte[charLen*(2|1)]
StartOfReferenceNode(1/2) := type_entry, i32 refId ; StartOfStructNode(3/4) := type_entry
type_entry := 47 TypeName i32 id string | 48 TypeID i32 id | 46 UnnamedNull
EndOfNode(5) EndOfArray(7) Null(45/46) := 空 ; StartOfArray(6) := i64 len
PrimitiveArray(8) := i32 count, i32 elemSize, raw
InternalRef(9/10) := i32  ExtRefByIndex(11/12) := i32  ByGuid(13/14) := 16B  ByString(50/51) := string
SByte(15/16) Byte(17/18) Short(19/20) UShort(21/22) Int(23/24) UInt(25/26) Long(27/28) ULong(29/30)
Float(31/32) Double(33/34) Decimal(35/36,16B) Char(37/38) String(39/40) Guid(41/42,16B) Boolean(43/44)
```

- `Blob_Net.cok` / `Blob.cok` 只有 Geometry/Texture/Surface/Material，没有 `.Prefab`。
- 模组 `.cok`（PDX 缓存）两种 Odin 格式并存：二进制与 JSON（`"$type": "id|Type, Assembly"`、`$rlength/$rcontent`、`CID:` 引用）。

## 2. 命名 / ID / 存档引用机制

| 项目 | 结论 |
| --- | --- |
| 名字 | `PrefabSystem.GetPrefabName` = `m_Prefabs[PrefabData.m_Index].name`（`UnityEngine.Object.name`） |
| PrefabID | `(m_Type: 类短名, m_Name: prefab.name, m_Hash: Hash128)`；不是跨版本稳定 ID，`(m_Type, m_Name)` 实践中唯一 |
| 存档写入 | `PrefabSystem.Serialize`：`count`、`obsoleteCount`，按 `m_Prefabs` 顺序逐个 `PrefabID` ⇒ 存档自带名称表（7,670 项） |
| 不持久化的 ECS 组件 | `NetCompositionData / NetCompositionLane / RoadComposition / TaxiwayComposition / WaterwayComposition / PathwayComposition / UIObjectData / MeshData` 由 `CompositionSelectSystem` + `NetCompositionHelpers.AddCompositionLanes`（1260 行 IL）读档后重建 |

类字段 → ECS 数据（`NetInitializeSystem` IL）：`RoadPrefab.m_SpeedLimit/3.6 → RoadData.m_SpeedLimit`；`m_ZoneBlock → EnableZoning`；`m_TrafficLights → PreferTrafficLights`；`m_HighwayRules → UseHighwayRules`；`TaxiwayPrefab.m_Runway/m_Airspace`；`ServiceObject.m_Service → ServicePrefab.m_Service`；`BuildingPrefab.m_LotWidth/Depth → BuildingData.m_LotSize`；`SpawnableBuilding.m_ZoneType → ZonePrefab`。车道：`CarLane(m_RoadType,m_Twoway)` / `TrackLane(m_TrackType)` / `PedestrianLane(m_OnWater)` / `ParkingLane` / `UtilityLane(m_Underground)` → `NetLaneData.m_Flags` 的 Road/Track/Pedestrian/Parking/Utility/Twoway/OnWater/Underground 位；**Master/Slave/Invert/CrossRoad/PublicOnly 由 `AddCompositionLanes` 运行时决定**。

## 3. 原型脚本（`research/content-format/`）

| 文件 | 作用 |
| --- | --- |
| `dnhelp.py` / `dnbase.py` | dnfile 辅助：类型/字段/枚举/方法 IL |
| `odin_binary.py` | Odin 二进制通用解析器 |
| `unity_mb.py` | 元数据驱动的 Unity MonoBehaviour 字段解析器（无 TypeTree） |
| `extract_prefabs.py` | 主提取器：`resources.assets` + 全部 `.cok` → `catalog/` |
| `lookup_prefab.py` | 按 `(type, name)` 查表；`--coverage` 检查命中率 |

```text
python extract_prefabs.py --out catalog      # ~4-5 min（含 144 个模组 cok）
python lookup_prefab.py RoadPrefab "Small Road"
```

产物：`catalog/minimal_catalog.json`（84 MB，33,355 条）：`ui_group`、`service_prefab`、`zone_prefab`、`level`、`lot_width/depth`、`meshes`（RenderPrefab bounds/size）、`net{width, lanes, road_flags, taxiway_flags, pieces, state_derived}`、`transit_line`、`TransportStop/Station/Depot` 等。

## 4. 对转换器的意义

| CMM 所需 | 目录字段 | 评级 |
| --- | --- | --- |
| 道路尺寸组 `UIObjectData.m_Group` | `ui_group` | 完全 |
| 服务/分区/等级/地块 | `service_prefab`、`zone_prefab`、`level`、`lot_*` | 完全 |
| 建筑子网格/高度 | `meshes[]` + `geometry_size_approx` | 输入完整 |
| 组合宽度 / 车道 / 方向 | `net.width`、`net.lanes[]`（含 `section_invert`）、`state_derived` | 近似（精确车道序号需复刻 `AddCompositionLanes`） |
| `Elevated/Tunnel` | 存档边/节点状态（非 prefab） | 需存档侧配合 |
| 线路颜色/名称模板 | `transit_line` | 完全（显示名需 `Locale.cok`） |

**接入方式（已实现）**：`tools/cs2_content_catalog/extract_prefabs.py` 离线生成目录（不启动游戏，约 5 分钟，`--minimal-only` 只写 `minimal_catalog.json`）；运行时 `cs2_offline/content.py` 按存档 PrefabSystem 名称表裁剪子集并缓存，`ContentMeshSource` 把网格（位置/旋转/包围盒）映射为建筑域的 `SubMeshInfo`（`m_RequireState` 非零与占位网格不参与，与上游参与判定一致）。待办：真实存档 7,670 个 PrefabID 的目录命中率验证、`Locale.cok` 长字符串转义、模组同包 `CID:` 引用。
