# CSLModernMap

[中文](#中文) · [English](#english) · [上游 / Upstream](https://github.com/Liuiuera/CSLModernMap)

## 中文

### 简介

CSLModernMap 渲染器用于查看和绘制《城市：天际线》和《城市：天际线 II》导出的城市地图。

Windows 查看器使用 WinUI，macOS 查看器使用 AppKit 和 WKWebView。两端共用渲染引擎，支持 `.cmm`、`.cmm.gz` 及历史 `.mmap`、`.mmap.gz` 文件。可以导出 PNG 图片、HTML 网页地图、RMG 和 RMP 线路项目；内嵌的 Rail Map Painter（RMP）用于编辑线路图。

**关于本 fork**：本仓库是 [Liuiuera/CSLModernMap](https://github.com/Liuiuera/CSLModernMap) 的 fork，主要贡献是一个**离线解码导出器（Offline Save Exporter）**：不启动游戏，直接解码《城市：天际线 II》的存档（`.cok`）生成查看器可打开的 `.cmm` / `.cmm.gz`。查看器可以直接打开 `.cok`，命令行也可以单独转换。其余功能与上游一致，并随上游更新同步。

本项目包含由 OpenAI Codex 辅助生成的代码；离线解码导出器由 GLM-5.4 经 DeepSeek Harness 辅助实现。

### 导出城市数据

| 方式 | 适用游戏 | 需要启动游戏 | 获取方式 |
| --- | --- | --- | --- |
| **离线解码导出器**（本 fork 新增） | 城市：天际线 II | 不需要 | 本仓库 Releases 的导出器包与渲染器包；或直接使用源码 |
| 游戏内导出模组 | 城市：天际线 / 城市：天际线 II | 需要 | 上游发行（[Steam 创意工坊](https://steamcommunity.com/sharedfiles/filedetails/?id=3781187198) / [Paradox Mods](https://mods.paradoxplaza.com/mods/159550/Windows)），源码在 [`codemod/`](codemod/README.zh-CN.md) |

离线解码导出器能从存档恢复：地形与水域、道路/轨道/步道及其宽度与车道构成、道路通行特性（汽车可否通行、方向、限速，供模拟导航使用）、建筑与功能分类、功能区、公共交通线路/站点/走向、玩家自定义名称，以及存档保存时刻的交通拥堵快照（路段与车道级、信号灯）；已验证 1.6.4f1 与 1.7.0f1 的存档。游戏自动生成的名称同样可以恢复：街道/公路名、线路名、车站名与建筑门牌名（名称表取自游戏的 `Locale.cok`），道路还带按车道重建的多边形轮廓，出图时会自动标注街道名。不能恢复的只剩卫星图。用 `tools/cs2_content_catalog` 离线生成内容包目录后，建筑足迹与高度可来自真实网格边界。细节见[离线导入 CS2 存档](docs/wiki/Offline-Import.md)和[实现说明](docs/maintenance/离线存档导入.md)。

### 开始使用

**不启动游戏（城市：天际线 II）**

1. 从 [Releases](https://github.com/Flowfangfei/CSLModernMap/releases) 下载渲染器包（Windows 查看器，含命令行引擎）或导出器包（需自行安装 Python 3.12+）。
2. 二选一：
   - 在查看器里选择**打开城市**，文件类型选 `.cok`，直接打开存档；
   - 命令行：`python main.py import-cok "存档.cok" -o "城市.cmm.gz"`，再用查看器打开生成的文件。
3. 调整主题、图层和显示范围，选择所需的导出格式。转换结果会缓存在用户数据目录，再次打开同一存档不会重复转换；存档本身只读，不会被修改。

**在游戏内导出（两代游戏）**

1. 安装并启用对应游戏的 CSLModernMap Mod，载入城市。
2. 在 Mod 的设置页面选择导出城市数据，或选择“导出并打开”。
3. 在查看器中打开导出的文件，调整主题、图层和显示范围，再选择所需的导出格式。

使用说明见[入门指南](docs/wiki/Home.md)。macOS 构建及运行说明见 [macOS 查看器](dev/CSLModernMapRenderer.macOS/README.md)。自行编译请参阅[构建说明](docs/构建说明.md)。Windows 查看器支持 x64、Windows 10 19041 及以上版本。

### 下载与发行

本 fork 的 [Releases](https://github.com/Flowfangfei/CSLModernMap/releases) 提供：

- **渲染器**：完整的 Windows 查看器（WinUI + 编译后的引擎），由 GitHub Actions 从 `main` 构建并附 SHA-256 校验；
- **导出器**：独立的离线解码导出器包（Python 源码 + 命令行入口 + 依赖清单），用于把 `.cok` 转换为 `.cmm` / `.cmm.gz`。

上游正式版通过 Steam 创意工坊与 Paradox Mods 分发。

### 项目构造与构建

| 目录 | 内容 |
| --- | --- |
| `codemod/CS1/`、`codemod/CS2/` | 两代游戏的导出模组 |
| `dev/CSLModernMapRenderer/winui/` | Windows 查看器 |
| `dev/CSLModernMapRenderer.macOS/` | Intel macOS 13+ 查看器（AppKit 和 WKWebView） |
| `dev/CSLModernMapRenderer/csmodernmap/` | Python 数据读取、地图渲染与导出引擎 |
| `dev/CSLModernMapRenderer/csmodernmap/cs2_offline/` | **离线解码导出器**：`.cok` 容器与存档解析、各数据域映射、CMM 组装（本 fork 新增） |
| `dev/CSLModernMapRenderer/viewer/` | MapLibre 网页预览 |
| `dev/third_party/rmp/` | 固定版本的 RMP 源码及本地修改 |
| `assets/` | 地图图标与来源声明 |
| `tools/` | 构建、打包、翻译与资源生成工具；`tools/cs2_content_catalog/` 离线提取内容包 Prefab 目录（本 fork 新增） |
| `tests/cs2_offline/` | 离线解码导出器测试（本 fork 新增） |

构建使用 Python 3.13、Node.js 24 和 .NET SDK 10。WinUI 功能区使用 RibbonSpace。依赖许可见[许可说明](LICENSING.md)。

单仓库维护两个平台客户端。Windows 使用 .NET SDK、WinUI 和 Windows 打包工具；macOS 使用 Xcode 命令行工具、AppKit、WKWebView 及 DMG 打包工具。网页预览与线路编辑器从同一份源码构建，macOS 构建设置 `CSLMM_MACOS_BUILD=1` 以兼容 Safari 16；Windows 使用默认构建目标。

### 版权与许可

CSLModernMap 自有代码版权归 Liuiuera（少糖烧仙草）及相应贡献者所有。本仓库中的自有游戏模组、查看器、引擎和工具采用 GPL-3.0-only。第三方代码、字体、图标和衍生部分保留各自的版权和许可。

许可范围见 [LICENSING.md](LICENSING.md)，GPL 正文见 [LICENSE](LICENSE)，第三方说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。发行时需保留各组件的完整许可，并核对最终包内的实际依赖。

《城市：天际线》及相关名称、标识归各自权利人所有。本项目是社区项目，与游戏开发商、发行商及交通运营机构无隶属或背书关系。

### 贡献者与鸣谢

- 上游：Liuiuera（少糖烧仙草）及[上游贡献者](https://github.com/Liuiuera/CSLModernMap/graphs/contributors)；部分代码由 OpenAI Codex 辅助生成。
- 本 fork：Flowfangfei（fork 维护者）；离线解码导出器由 GLM-5.4（智谱）经 DeepSeek Harness 协作实现，格式研究记录见 [docs/maintenance/research/](docs/maintenance/research/)。

感谢 CSLMapView 的城市数据导出工作，以及 [Rail Map Painter](https://github.com/railmapgen/rmp) 的线路图编辑器。感谢 MapLibre、PySide6、Shapely、Map Icons、Tabler Icons、Fluent UI System Icons、Noto Sans 及其他依赖项目的作者，也感谢提供翻译、问题反馈和城市数据验证的贡献者。许可与来源详见第三方说明。

## English

### Introduction

The CSLModernMap renderer displays and renders city maps exported from Cities: Skylines and Cities: Skylines II.

The Windows viewer uses WinUI; the macOS viewer uses AppKit and WKWebView. Both share the rendering engine and read `.cmm`, `.cmm.gz`, and legacy `.mmap` and `.mmap.gz` files. Outputs include PNG images, HTML web maps, and RMG and RMP transit projects. An embedded Rail Map Painter (RMP) editor lets you edit transit diagrams.

**About this fork**: this repository forks [Liuiuera/CSLModernMap](https://github.com/Liuiuera/CSLModernMap). Its main contribution is an **offline save exporter**: it decodes Cities: Skylines II save games (`.cok`) into viewer-ready `.cmm` / `.cmm.gz` without launching the game. The viewer opens `.cok` files directly and a command-line converter is included. Everything else follows upstream.

This project contains code generated with assistance from OpenAI Codex; the offline save exporter was implemented with GLM-5.4 (Z.ai) through DeepSeek Harness.

### Exporting city data

| Method | Game | Game launch required | Where to get it |
| --- | --- | --- | --- |
| **Offline save exporter** (new in this fork) | Cities: Skylines II | No | Exporter and renderer packages in this repository's Releases, or run from source |
| In-game export mod | Cities: Skylines / Cities: Skylines II | Yes | Upstream releases ([Steam Workshop](https://steamcommunity.com/sharedfiles/filedetails/?id=3781187198) / [Paradox Mods](https://mods.paradoxplaza.com/mods/159550/Windows)); sources under [`codemod/`](codemod/README.md) |

The offline exporter recovers terrain and water, roads, tracks and pathways with widths, lane composition and car access facts (direction, speed limits) for simulated navigation, buildings with their functional classification, park areas, transit lines, stops and routes, player-defined names, and the traffic congestion snapshot stored in the save (segment and lane level, traffic lights); verified with 1.6.4f1 and 1.7.0f1 saves. Game-generated names are recovered as well (streets, lines, stops and building addresses) from the save's random localization indices and the game's `Locale.cok`. Not recoverable: satellite imagery only. With the optional content catalog built by `tools/cs2_content_catalog`, building footprints and heights come from real mesh bounds. See the [offline import guide](docs/wiki/Offline-Import.md) and the [implementation notes](docs/maintenance/离线存档导入.md) (Chinese).

### Getting started

**Without launching the game (Cities: Skylines II)**

1. Download the renderer package (Windows viewer with the command-line engine) or the exporter package (needs Python 3.12+) from [Releases](https://github.com/Flowfangfei/CSLModernMap/releases).
2. Either open the save directly in the viewer (**Open City**, file type `.cok`), or convert it on the command line: `python main.py import-cok "save.cok" -o "city.cmm.gz"` and open the result in the viewer.
3. Adjust the theme, layers and extent, then choose an output format. Conversions are cached in the user data directory; saves are read-only and never modified.

**In-game export (both games)**

1. Install and enable the CSLModernMap mod for your game, then load a city.
2. Open the mod's settings and export the city data, or choose the export-and-open action.
3. Open the exported file in the viewer, adjust the theme, layers and map extent, then choose an output format.

See the [user guide](docs/wiki/Getting-Started.md) for everyday use and [Build instructions](docs/构建说明.md) (Chinese) to compile the application. The Windows viewer supports x64 Windows 10 build 19041 or later.

### Downloads and releases

[Releases](https://github.com/Flowfangfei/CSLModernMap/releases) of this fork provide:

- **Renderer**: the complete Windows viewer (WinUI plus the compiled engine), built from `main` by GitHub Actions with SHA-256 checksums;
- **Exporter**: a standalone offline save exporter package (Python sources, command-line entry point and dependency list) that converts `.cok` to `.cmm` / `.cmm.gz`.

Upstream releases are distributed through Steam Workshop and Paradox Mods.

### Structure and building

| Directory | Contents |
| --- | --- |
| `codemod/CS1/`, `codemod/CS2/` | In-game map exporters for both games |
| `dev/CSLModernMapRenderer/winui/` | Windows viewer |
| `dev/CSLModernMapRenderer.macOS/` | Intel macOS 13+ viewer (AppKit and WKWebView) |
| `dev/CSLModernMapRenderer/csmodernmap/` | Python data reader, map renderer and export engine |
| `dev/CSLModernMapRenderer/csmodernmap/cs2_offline/` | **Offline save exporter**: `.cok` container and save parsing, per-domain mapping, CMM assembly (new in this fork) |
| `dev/CSLModernMapRenderer/viewer/` | MapLibre web preview |
| `dev/third_party/rmp/` | Pinned RMP source and local modifications |
| `assets/` | Map icons and provenance notices |
| `tools/` | Build, packaging, translation and resource generation tools |
| `tests/cs2_offline/` | Offline save exporter tests (new in this fork) |

Building uses Python 3.13, Node.js 24 and .NET SDK 10. The WinUI ribbon uses RibbonSpace. See [Licensing](LICENSING.md) for dependency terms.

Both platform clients are maintained in this repository. Windows uses WinUI and the Windows packaging tools; macOS uses Xcode command-line tools, AppKit, WKWebView and DMG packaging tools. Both build the same web preview and editor sources; set `CSLMM_MACOS_BUILD=1` for the macOS Safari 16 target, and use the default target for Windows.

### Copyright and licensing

CSLModernMap-owned code is copyright Liuiuera (少糖烧仙草) and its respective contributors. The project-owned game mods, viewer, engine and tools in this repository use GPL-3.0-only. Third-party code, fonts, icons and derived portions retain their respective copyrights and licenses.

See [LICENSING.md](LICENSING.md) for license scope, [LICENSE](LICENSE) for the GPL text, and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party notices. Distributions must retain each component's full license and be checked against their actual bundled dependencies.

Cities: Skylines and related names and marks belong to their respective owners. This community project is not affiliated with or endorsed by the game developers, publishers or transit operators.

### Contributors and acknowledgements

- Upstream: Liuiuera (少糖烧仙草) and [upstream contributors](https://github.com/Liuiuera/CSLModernMap/graphs/contributors); some code generated with assistance from OpenAI Codex.
- This fork: Flowfangfei (fork maintainer); the offline save exporter was implemented with GLM-5.4 (Z.ai) through DeepSeek Harness, with format research notes under [docs/maintenance/research/](docs/maintenance/research/).

Thanks to CSLMapView for its city export work and [Rail Map Painter](https://github.com/railmapgen/rmp) for its transit diagram editor. Thanks also to the authors of MapLibre, PySide6, Shapely, Map Icons, Tabler Icons, Fluent UI System Icons, Noto Sans and other dependencies, and to contributors who provide translations, issue reports and city data validation. See the third-party notices for licenses and provenance.
