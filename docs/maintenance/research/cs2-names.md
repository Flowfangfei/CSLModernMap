# 《城市：天际线 II》自动生成名称规则 —— 逆向研究报告

> **接入状态**：已实现为 `csmodernmap/cs2_offline/generated_names.py`（`NamesGenerator`）与
> `locale.py`（`Locale.cok` 解析与缓存）；网络/公共交通/区域/建筑域分别使用街道名、线路与车站名、
> 区名、可生长建筑门牌名。名称表缺项时导出器**不**输出 key 原文（游戏内会显示 key），对应实体保持无名。
> 工具：`tools/cs2_content_catalog/extract_locale_names.py`；导入参数 `--locale`（缺省读启动器设置）。
> 本文其余内容为研究过程的原始记录。


游戏版本 1.7.0f1（`Cities2_Data/Managed/Game.dll`），存档样本 `昭平 4.cok`（1.7.0f1）与 `昭平 3.cok`（1.6.4f1）。
全部证据为 IL 反汇编（`research/names/*.il`，工具 `il2.py`）、prefab 资产（`prefab_components.json`）、Locale（`locale_name_tables.json`）与存档实测（`names_zhaoping4.json`）。
用户界面语言：`zh-HANS`（`launcher-settings.json` / `Settings.coc`）。

## 1. 核心机制（NameSystem，Game.UI.NameSystem）

- `Name` 结构（`NameTypes.il`）：NameType 0=Custom（原文）、1=Localized（key）、2=Formatted（key + 参数表 `nameArgs`，UI 侧把 `{KEY}` 替换为参数值，参数本身是本地化 key 时先本地化）。
- `GetRenderedLabelName(entity)`：**自定义名优先**（NameSystem 段 `Dictionary<Entity,string>`），否则 `GetId(entity, true)` → 当前语言表查找，查不到显示 key 原文。
- `GetId(entity, allowRandom)`（`NameSystem2.il` 第 693 行）：
  1. `PrefabRef.m_Prefab` → prefab；若 prefab 有 `SpawnableBuildingData` 且非 `PlaceableZonedBuildingData` → prefab = `m_ZonePrefab`；
  2. 若实体自身有 `BrandData` → prefab = 实体；
  3. prefab 的 `Localization.m_LocalizationID` 为 key；当 `allowRandom` 且该 Localization 是 `RandomLocalization` 且实体有 `RandomLocalizationIndex` 缓冲（长度>0）→ `LocalizationUtils.AppendIndex(key, buffer[0])` = `"{key}:{m_Index}"`（m_Index==-1 时不加后缀）。
- **没有去重/编号后缀**：索引是每实体独立随机（见 §1.1），昭平 4 的 543 条命名街道只有 352 个不同名（`Assets.ALLEY_NAME:201` 出现 5 次）。
- 生成顺序与加载顺序无关：名称完全由存档数据决定。

### 1.1 RandomLocalizationIndex 的来源（不可离线重算，但已存盘）
`RandomLocalizationInitializeSystem.InitializeLocalizationJob`（`RandomLocalizationInit.il`）：对每个"刚创建且 prefab 有 `LocalizationCount`"的实体，`seed = RandomSeed.GetRandom(entity.Index + 1)`，再 `GenerateRandomIndices`：对每个 `LocalizationCount[i].m_Count` 取 `rnd.NextInt(count)`（count<=0 → -1）。`RandomSeed` 的静态种子来自 `DateTime.Now.Ticks`，每次 OnUpdate 都 `Next()` → **随机种子不可复现**；但 `m_Index` 以组件块形式写入存档（flags=4，**逐实体交错** `[i32 count][i32 index]`，非"长度表+负载"），离线直接读取即可。
`LocalizationCount` 不在 prefab 资产里，运行时由 `RandomLocalization::GetLocalizationIndexCount` 读取**当前语言表**的 `indexCounts[key]`（.loc 末尾的索引计数表）→ 随机范围随语言变化（实测 zh-HANS 与 en-US 的 262 个计数完全一致）。

### 1.2 prefab → 本地化 key（resources.assets 实测，`prefab_components.json`）
存档只保存 prefab 的部分组件（`PrefabData/SpawnableBuildingData/ZoneData/BrandData/BuildingData/NetData/RouteData…`），**不保存** `Localization/RandomLocalization/LocalizationCount/NetCompositionData`。规则：

| prefab 类型 / 名称 | key |
|---|---|
| AggregateNetPrefab `Street`、`Park Road` | `Assets.STREET_NAME` |
| AggregateNetPrefab `Alley` / `Highway` / `Bridge` / `Dam` | `Assets.ALLEY_NAME` / `HIGHWAY_NAME` / `BRIDGE_NAME` / `DAM_NAME` |
| DistrictPrefab `District Area` | `Assets.DISTRICT_NAME` |
| LeisureDistrictPrefab `ParkArea` | `Assets.LEISURE_DISTRICT_NAME` |
| MarkerObjectPrefab（各类对外连接） | `Assets.CITY_NAME` |
| CitizenPrefab Male/Female；HouseholdPet/AnimalPrefab Dog | `Assets.CITIZEN_NAME_MALE/FEMALE`；`Assets.ANIMAL_NAME_DOG` |
| BrandPrefab（184 个） | `Assets.NAME[<prefab 名>]` |
| RoutePrefab | `Assets.ROUTE_NAME` + `[` + prefab 名 + `]`（如 `Assets.ROUTE_NAME[Bus Line]`） |
| 其它建筑/物件 prefab | `Assets.NAME[...]`（多数等于 prefab 名，但不完全一致，如 `UK City Apartments` 无此 key）→ 精确值需内容目录读取 `Localization.m_LocalizationID` |
| 其它聚合体（Invisible Pathway/Pathway/Train Track/Seaway/Subway Track） | 无 RandomLocalization → 不渲染路名 |

## 2. 各类名称

| 类别 | 规则 | 离线可复现性 |
|---|---|---|
| 街道（`Game.Net.Aggregate` 聚合实体，`AggregateElement` 缓冲列出所属边） | 自定义名 > `Assets.{STREET|ALLEY|HIGHWAY|BRIDGE|DAM}_NAME:{RandomLocalizationIndex[0]}` | **完全** |
| 区域（`Game.Areas.District` 实体，PrefabRef→DistrictPrefab） | 自定义名 > `Assets.DISTRICT_NAME:{idx}`；休闲区 `Assets.LEISURE_DISTRICT_NAME:{idx}` | **完全** |
| 线路（`Game.Routes.TransportLine` + `RouteNumber.m_Number` + PrefabRef） | 自定义名 > `Assets.ROUTE_NAME[<prefab 名>]` 以 `{NUMBER}` 格式化 | **完全** |
| 车站（`Game.Routes.TransportStop`） | 有 `Marker` → `GetMarkerTransportStopName`：沿 `Owner.m_Owner` 向上 ≤8 层取 `GetId(owner)`（即所属车站建筑的 prefab 名/自定义名）；无 Marker 且非 OutsideConnection/BicycleParking → `GetStaticTransportStopName`：`{NUMBER} {ROAD}`（道路自定义名优先）；对外连接车站 → `Assets.NAME[...]` | Marker 型**完全**；静态型**近似**（见门牌号） |
| 可生长建筑（prefab 有 `SpawnableBuildingData`，非 PlaceableZoned） | 自定义名 > `BuildingUtils.GetAddress` → `{NUMBER} {ROAD}`；若分区 `ZoneData.m_AreaType != 1(住宅)` 且租户公司 `CompanyData.m_Brand`≠0 → `{NAME}, {NUMBER} {ROAD}`（NAME=品牌 `Assets.NAME[...]`）。`PlaceableZonedBuildingData`（ Signature 等）走 `GetId` → `Assets.NAME[...]` | **近似**（门牌号依赖几何） |

### 2.1 门牌号 `BuildingUtils.GetAddress`（`GetAddress.il`）
入口：建筑用 `Building.m_RoadEdge/m_CurvePosition`，附着物（车站等）用 `Attached.m_Parent/m_CurvePosition`。
主逻辑：边所属聚合体（`Aggregated` 是 **Empty 标签**，离线由 `AggregateElement` 反查）→ 按 `AggregateElement` 顺序累加 `Σ(Curve.m_Length + cellWidth·angle·0.5)`（cellWidth=`ZoneUtils.GetCellWidth(NetCompositionData.m_Width)`，angle=相邻边切线夹角），到目标边时
`t = 饱和(Length(bezier, 反向?[0..cp]:[cp..1]) / max(1, m_Length))`，`dist = lerp(len前, len后, t)`，再加环岛半径、首末端（t<0.01 或 >0.99）按建筑前脸位置修正；
**奇偶侧**：`side = (dot(Right(Tangent(cp)), 建筑位置.xz − bezier(cp).xz) > 0) == !反向`；
**`number = RoundToInt(dist / 8) * 2 + (side ? 1 : 2)`**（每 8 m 一号，一侧奇一侧偶；.5 取偶）。
反向判定：非首元素且 `cur.m_End == prev.m_End` → 反向；非首非末且 `cur.m_Start == next.m_Start||m_End` → 反向。
未复现项（原型省略）：cellWidth·angle 项（需道路组成宽度，不在存档）、环岛半径、首末端前脸修正 → 直路上精确，急弯/环岛处门牌号可能偏差 1～2 号。

## 3. Locale 表（`loc_parse.py`，`locale_name_tables.md/json`）
`Locale.cok` = 未压缩 ZIP，12 个 `<locale>.loc`（pt-BR, it-IT, zh-HANT, pl-PL, fr-FR, de-DE, es-ES, en-US, zh-HANS, ko-KR, ru-RU, ja-JP）。
`.loc`（`LocalizationCompiler::WriteLocale`，BinaryWriter）：`u16 version=1; str systemLanguage; str localeId; str localizedName; i32 n; {str fullIdentifier; str value}×n; i32 m; {str group; i32 count}×m`，字符串 = **7-bit 长度前缀** + UTF-8（>127 B 占 2 字节，解释了此前 20148/23510 的差异）。
en-US 23510 条 / zh-HANS 23548 条，索引组各 262 个且计数一致。名称组：STREET/ALLEY/HIGHWAY/BRIDGE/DAM_NAME 各 210，DISTRICT_NAME 1015，CITY_NAME 501，LEISURE_DISTRICT_NAME 200，CITIZEN_NAME_MALE/FEMALE 100，CITIZEN_SURNAME_* 141，ANIMAL_NAME_DOG 50；`Assets.NAME[*]` 7327 条；`Assets.ROUTE_NAME[...]` 12 条。
格式串：`Assets.ADDRESS_NAME_FORMAT`=「`{NUMBER} {ROAD}`」，`Assets.NAMED_ADDRESS_NAME_FORMAT`=「`{NAME}，{NUMBER} {ROAD}`」（中文用全角逗号）。
样例：`Assets.STREET_NAME:0` 和睦街/Amity Street，`:191` 北门街/Northgate Street；`Assets.DISTRICT_NAME:757` 枫丹区区名池 = Blackwood Terrace。

## 4. 原型 `gen_names.py` 与结果
```powershell
cd D:\project\cities_map\research\names
python gen_names.py saves\zhaoping4.cok --out names_zhaoping4.json          # 默认 zh-HANS，附 en-US 备用名
python gen_names.py saves\zhaoping4.cok --locale en-US --no-address        # 跳过门牌号
python export_name_tables.py "<游戏目录>\Cities2_Data\Content\Game\Locale.cok" locale_name_tables
```
输出 `names_zhaoping4.json`（2.3 MB）：`streets/districts/lines/stops/buildings` 均为「实体索引 → {name, name_en, name_id, index/number/road, custom, via}」。
昭平 4：命名街道 543（Street 106 / Alley 286 / Highway 144 / Bridge 6 / Dam 1，自定义 2：「出城大道」「入城大道」）；区域 2（均为自定义：「枫丹区」「晏海镇」，池名 Blackwood Terrace / Shepherd Heights）；线路 17（「客运火车路线 1」…「客船路线 6」，1 条地铁线自定义）；车站 70（全部 Marker 型 → 所属建筑名：「港口」「货运港口」「终点站」「哈尔滨地铁站」…，其中 33 个地铁站有自定义名）；可生长建筑 3231（3225 按门牌，1089 带品牌，如「Crazy Colibri，24 山杨街」/「Crazy Colibri, 24 Aspen Street」；6 个 Signature 建筑走 prefab 名）。
昭平 3（1.6.4f1）结果一致（街道 539，实体索引不同但名称序列相同）。

## 5. 可行性评级与接入建议
| 名称 | 评级 | 偏差来源 |
|---|---|---|
| 街道 / 区域 / 线路 / Marker 车站 / 品牌 | **完全可复现** | 无（需 Locale.cok + prefab→key 规则表） |
| 静态车站 / 可生长建筑门牌号 | **近似** | cellWidth·angle 项（需内容目录道路宽度）、环岛与首末端修正；Curve.m_Length 不存盘需数值积分（误差 <1e-3 m） |
| 非 prefab 名的 `Assets.NAME[...]` | 近似 | key 不总等于 prefab 名，需内容目录读取 `Localization.m_LocalizationID` |
| 模组内容名称 | 需模组 locale | 19/38 个 `Assets.NAME[...]` 不在官方 Locale.cok（模组自带 .loc） |

接入 CSLModernMap：
1. 新增数据域 `names`（或并入 `districts/networks/transit`）：每实体输出 `name`（zh/en）、`name_id`、`source`（custom / random / address / brand / prefab）、`random_index`、`number`、`road`、`brand_id`。
2. 需要的存档字段：`Game.Common.RandomLocalizationIndex`（按 flags=4 交错布局解析，建议补进 `BUFFER_ELEMENT_SIZES` 之外单独处理）、`Game.Net.Aggregate/AggregateElement`、`Game.Areas.District`、`Game.Routes.TransportLine/RouteNumber`、`Game.Routes.TransportStop` + `Game.Objects.Marker/Owner`、`Game.Buildings.Building/PropertyRenter`、`Game.Companies.CompanyData(m_RandomSeed, m_Brand)`、`Game.Objects.Attached/Transform`、`Game.Net.Edge/Curve`、PrefabSystem 名称表、NameSystem 段。
3. 需要的外部数据：`Locale.cok`（全部语言，按用户设置 `launcher-settings.json` 的 locale 选表；缺失 key 回退 en-US）与 prefab→key 规则表（上表；建议在 `extract_prefabs.py` 的目录里加 `m_LocalizationID` 字段以覆盖模组与非标准 key）。
4. 不依赖随机种子、不依赖加载顺序；门牌号若要求精确需内容目录提供 `NetCompositionData.m_Width` 并补全 GetAddress 的三项修正。

## 文件清单（D:\project\cities_map\research\names\）
`NOTES.md`（逐步笔记）、`REPORT.md`（本文）、`gen_names.py`（原型）、`loc_parse.py`、`export_name_tables.py` → `locale_name_tables.{json,md}`、`prefab_lookup.py` → `prefab_components.json`、`il2.py`（改进版 IL 工具）、IL：`NameSystem2.il`、`NameTypes.il`、`LocalizationUtils.il`、`RandomIndex.il`、`RandomLocalizationInit.il`、`RandomLocalizationSer.il`、`ColossalLocalization.il`、`GetAddress.il`、`MathUtils.il`、`AllLocalizMethods.il`；结果：`names_zhaoping4.json`、`names_zhaoping3.json`、`analysis_final.txt`。
