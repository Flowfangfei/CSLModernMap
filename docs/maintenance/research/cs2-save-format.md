# CS2 存档（.cok）离线解析格式研究报告

> 证据来源：`tests/fixtures/saves/昭平 3.cok`（78,338,654 B，SHA-256 `071EBF54…493646`），全程只读。
> 游戏版本 `1.6.4f1`（后又在 `1.7.0f1` 存档上验证，见第 7 节），Unity `2022.3.71f1`。正式实现见 `csmodernmap/cs2_offline/`，
> 本文记录实现所依据的格式事实与验证结果。

## 0. 结论速览

| 数据域 | 离线可恢复程度 | 依据 |
| --- | --- | --- |
| 地形高度图 | 完全可恢复 | TerrainSystem 段：4096×4096 R16_UNorm，两份（world / 主高度图），stride-2 滤波后可逆 |
| 水域 | 部分 | WaterSystem 段存在（83,886,126 B ≈ 4096×4096×5），内部布局未解析；可由地形 + 海平面近似 |
| 道路/轨道/路径网络 | 完全可恢复 | Node(float3+quaternion)、Edge(两端点索引)、Curve(Bezier4x3) 均为实体组件 |
| 车道 → 边归属 | 可恢复（需重建） | `Game.Net.SubLane` 等不存盘（Empty），用子实体的 `Game.Common.Owner` 重建 |
| 建筑与功能区 | 完全可恢复 | Building/Transform/Property 等组件齐全；PrefabRef → 实体索引 → PrefabData(PrefabID) → PrefabSystem 名称表 |
| 区域/城区/名字 | 完全可恢复 | `Game.Areas.Node`（多边形节点，stride 16 滤波）、District、NameSystem 段自定义名 |
| POI | 完全可恢复 | `Game.Common.PointOfInterest{float3 m_Position; bool m_IsValid}` 13 B/实体 |
| 公共交通 | 完全可恢复（需重建 waypoint 顺序） | `Game.Routes.TransportLine/RouteNumber/Color/TransportStop`；RouteWaypoint/RouteSegment 缓冲不存盘，按 Owner 重建 |
| 交通统计快照 | 部分 | `Game.Net.Road.m_TrafficFlowDuration*/Distance*`（每条路 64 B）可直接读；CityStatisticsSystem 网格未解析 |
| 卫星图 | 不可恢复 | 存档只有 680×383 预览图；4096/8192 卫星图层是模组运行时截屏 |
| 网络横断面（宽度/车道） | 待定 | 组合实体（`NetCompositionData` 等）不在存档中；见 `cs2-net-research` 报告 |

## 1. 容器（ZIP）条目

全部 6 个条目 `compress_method=0`（Stored）、`flag_bits=0x0800`（UTF-8 名），无 zip comment：

| 条目 | 大小 | 内容 |
| --- | --- | --- |
| `昭平 3.Texture` | 556,555 | 18 B 头 + zstd 帧，解压 1,041,760 B = 680×383×4 RGBA32 预览图 |
| `昭平 3.Texture.cid` | 32 | 32 位十六进制内容 ID = 元数据 JSON 的 `preview` |
| `昭平 3.SaveGameMetadata` | 3,185 | UTF-8 BOM + JSON |
| `昭平 3.SaveGameMetadata.cid` | 32 | 内容 ID |
| `昭平 3.SaveGameData` | 77,778,068 | 世界数据 |
| `昭平 3.SaveGameData.cid` | 32 | 内容 ID = JSON 的 `saveGameData` |

Texture 头（`TextureAsset.SaveCompressed`）：偏移 2/4 为 `u16` 宽/高，偏移 14 为 `u32` 压缩长度；其余字节含义未验证。

`SaveGameMetadata` JSON 字段：`preview, theme, cityName, population, money, xp, simulationDate{year,month,hour,minute}, options{leftHandTraffic,naturalDisasters,unlockAll,unlimitedMoney,unlockMapTiles}, contentPrerequisites, mapName, saveGameData, modsEnabled, prefabReferences`（空列表）`, autoSave, sessionGuid, gameMode`。

## 2. SaveGameData 内部格式

### 2.1 顶部元数据块（Raw）

```
[0..4)      u32 metaSize = 1054
[4..1058)   Colossal.Version{ u8 m_VersionVersion=1; i64 m_Version; i32 m_VersionExtra }
            u8 bufferFormat = 2  (Raw=0, CompressedLZ4=1, CompressedZStd=2)
            u16 tagCount = 43 → 43 × [i32 UTF-16 码元数][UTF-8]   （FormatTags：模组注册的格式标签）
```

写入者：`Colossal.Serialization.Entities.EntitySerializer<T>.SerializeMetadata`。`BinaryWriter.Write(string)` 的长度是 **UTF-16 码元数**（已用 "北京丽泽soho" 验证：长度 8、字节 16）。

### 2.2 段序列

从偏移 1058 到文件末尾共 **2017 段**，每段 `BufferHeader{ i32 size; i32 compressedSize }` + zstd 帧（`28 B5 2F FD`）。

| 段索引 | 内容 | 本存档实测 |
| --- | --- | --- |
| #0 | 组件类型表 | 74,811 B，772 项 |
| #1 | 系统类型表 | 7,460 B，72 项 |
| #2 | 原型表 | 1942 个原型，共 1,066,478 实体 |
| #3 … #1944 | 每原型一个组件数据段 | 1942 段，块链全部精确闭合 |
| #1945 … #2016 | 每系统一个段 | 72 段 |

### 2.3 类型表

- 组件类型项：`[i32 blockSize][u8 serializerFlags][string AssemblyQualifiedName]`。
- 系统类型项：`[i32 blockSize][string]`。
- 标志位：`Empty=1, ComponentData=2, BufferElementData=4, SharedComponentData=8, Enableable=16, Filtered=32`；基础类型占低 4 位。
- 语义（已用数据验证）：
  - `1` Empty：不写块；**`17`（Empty+Enableable）仍写一个只含启用位的块**。
  - `2`：逐实体 `ISerializable.Serialize(IWriter)`，不滤波；记录宽度可变时长度不被实体数整除。
  - `34`：`IStrideSerializable`，先逐实体序列化再以 `GetStride()` 为步长滤波。本存档 4 个：`Game.Net.Node`(28) `Game.Net.Curve`(**12**，记录 48 B) `Game.Net.Lane`(24) `Game.Prefabs.PrefabRef`(4)。
  - `4`：动态缓冲区，逐实体 `[i32 count][count×sizeof(T)]`。
  - `36`：缓冲区 + 滤波：长度表以步长 4 滤波，其后**全部元素负载作为一个整体**以 `GetStride()` 滤波（`Game.Areas.Node` 步长 16）；逆变换必须整体执行一次，不能按实体分别逆变换（分别逆变换会得到 1e37 量级的垃圾值）。
  - `8`：共享组件，按块游程 `[T value][i32 count]…`。
  - `+16` Enableable：块首 `ceil(n/8)` 字节启用位（字节内低位在前），其后只含启用实体数据。

### 2.4 原型表与原型数据段

```
段#2:  [i32 archetypeCount=1942]
       每原型: [i32 blockSize][i32 entityCount][i32 nSerializers][i32 serializerIndex × n]
段#3+a: 按 serializerIndex 顺序，跳过 Empty（非 Enableable），其余每个: [i32 blockSize][块内容]
```

### 2.5 实体索引与引用

- 实体引用写 **i32**（无效 = -1），索引 = 按原型顺序连续编号：原型 a 覆盖 `[start_a, start_a+count_a)`。已验证：12577 条 Edge 的 25154 个端点全部落入含 `Game.Net.Node` 的原型。
- PrefabRef 目标落入含 `Game.Prefabs.PrefabData` 的原型；`PrefabData` 是一个 i32 的 **PrefabID**，对应 PrefabSystem 段名称表下标。

### 2.6 滤波算法（`PipelinePlugin!filter_strided_data`）

`Colossal.AssetPipeline.Native.NativeCompression.FilterDataBeforeWrite(src, dst, dataSize, dataStride)`：按步长转置成字节平面，再对整段做 mod-256 差分。逆变换：

```python
def unfilter(data, stride):
    n = len(data)//stride
    t = np.cumsum(np.frombuffer(data[:n*stride], np.uint8).astype(np.int64)) & 0xFF
    return t.astype(np.uint8).reshape(stride, n).T.tobytes() + data[n*stride:]
```

滤波单位是一次 `Write(bytes,stride)` 调用，必须整块逆变换。

## 3. 系统段

| 系统 | 大小 | 状态 |
| --- | --- | --- |
| `Game.Prefabs.PrefabSystem` | 498,225 | `[i32 blockSize][i32 count=7670][i32 1]` 后 `count × [string 类型名][string 名称][16 B]`；下标即 PrefabID；末尾 52 B 未解析 |
| `Game.Simulation.WaterSystem` | 83,886,126 | ≈4096×4096×5 B，布局未解析 |
| `Game.Simulation.TerrainSystem` | 67,108,932 | 已解析（见下） |
| `Game.UI.NameSystem` | 403 | `[i32 size=399][i32 n=16]` 后 `[i32 entityIndex][i32 len][UTF-8]` |
| `Game.Areas.MapTileSystem` | 17 | `[i32 13][i32 8]"The Vibe"` |
| `CityStatisticsSystem` | 1,108,595 | 位打包网格，未解析 |
| `LandValueSystem` 等 | 65,548 / 32,780 | 256×256 网格，未解析 |

TerrainSystem 段布局：

```
[i32 blockSize=67108928]
worldHeightmap: [i32 w=4096][i32 h=4096][滤波数据 4096*4096*2 B, stride 2] → u16 R16_UNorm
m_Heightmap:    [i32 w=4096][i32 h=4096][滤波数据 4096*4096*2 B, stride 2] → u16
[float2 heightScaleOffset=(4096.0, 0.0)][float2 playableOffset=(-7168,-7168)][float2 playableArea=(14336,14336)]
[float2 worldOffset=(-28672,-28672)][float2 worldSize=(57344,57344)][float2 worldHeightMinMax=(0,0)]
```

主高度图值域 677..28092 → 高程 ≈ v/65535×4096 m；`terrain.cell` 对应 14336/4096 = 3.5 m。

## 4. 推荐解析路线

纯 Python 直接解析（`zipfile` + `zstandard` + `numpy`），已在 `csmodernmap/cs2_offline/savegame.py` 实现：

1. 读 `SaveGameData` → 元数据块 → 段索引；解析 #0/#1/#2。
2. 按序列化器顺序切块，按标志解码；`Filtered` 位决定是否 `unfilter(GetStride)`。
3. 每种组件的逐实体布局由其 `Serialize(IWriter)` 的 IL 决定（Entity→i32，float3→3×f32，quaternion→4×f32，enum→底层宽度）。
4. 用 Owner 重建 SubLane/SubObject/RouteWaypoint/RouteSegment。
5. Prefab 名称：PrefabSystem 段；自定义名：NameSystem 段。

风险与未验证项：模组自定义组件依赖相应 `Serialize` IL；标志 4 缓冲区里 Entity 是否为原始 (Index,Version) 待确认；WaterSystem、CityStatistics、LandValue 等网格布局未解析；游戏版本升级会改变 `Serialize` 顺序与 `Version` 值。

## 7. 1.7.0f1 存档的差异

`昭平 4.cok`（2026-12-04 由 1.7.0f1 保存）与 1.6.4f1 的 `昭平 3.cok` 对比：

| 项目 | 1.6.4f1 | 1.7.0f1 |
| --- | --- | --- |
| `Colossal.Version.m_Version`（i64） | 315325645906790854 | 319758876791574021 |
| `m_VersionExtra` | 71898506 | 95213199 |
| FormatTags 数 | 43 | 64 |
| 组件类型数 / 原型数 | 772 / 1942 | 831 / 1854 |

容器、段表、类型表、原型表与滤波算法完全一致；离线导出器依赖的组件布局（Node/Edge/Curve/Lane/Owner/Elevation/Upgraded、各 Prefab 组件、Areas.Node、Transform/Building 等）在两版之间未变化，全部数据域在 1.7.0f1 存档上通过验证（`tests/cs2_offline/test_save_17.py`）。`savegame.KNOWN_SAVE_VERSIONS` 登记已验证的版本号，未知版本按已知布局解析并给出 `SAVE_VERSION_UNVERIFIED` 警告。

