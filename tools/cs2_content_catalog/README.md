# CS2 内容包 Prefab 目录提取器

不启动游戏，纯 Python 解析《城市：天际线 II》的内容文件，生成离线导出器使用的 Prefab 目录
（`minimal_catalog.json`，以 `"<PrefabID.m_Type>/<m_Name>"` 为键，即存档 PrefabSystem 名称表中的
(类型, 名称)）。

## 安装与运行

```powershell
pip install -r tools/cs2_content_catalog/requirements.txt     # dnfile, UnityPy
python tools/cs2_content_catalog/extract_prefabs.py --game-dir "D:\\Steam\\steamapps\\common\\Cities Skylines II" --out "<用户数据目录>/cs2-catalog" --minimal-only
```

首次运行约 4～6 分钟（含 PDX 模组缓存中全部 `.cok`，内存峰值约 2 GB）。产物：

| 文件 | 内容 |
| --- | --- |
| `minimal_catalog.json` | 33,000 余条：建筑的网格边界（足迹/高度输入）、道路的组合宽度与车道、UI 分组、服务/分区、线路模板等 |
| `stats.json` | 类型计数与解析错误 |

`--skip-cok` 只解析 `resources.assets`；`--cok` 追加指定内容包；`--no-mods` 跳过模组缓存。

## 导出器如何使用目录

离线导出器按以下顺序查找目录：`import-cok --catalog PATH` → 环境变量 `CSLMM_CS2_CATALOG` →
用户数据目录下 `cs2-catalog/minimal_catalog.json`；`--catalog none` 关闭。首次导入时会按存档引用到的
Prefab 裁剪出子集并缓存（`subset-<游戏版本>-<哈希>.json`），之后的导入只加载子集。

目录提供：真实网格边界生成的建筑足迹（`cs2:mesh-bounds` / `cs2:structure-container`）与高度；
没有目录时回退为地块矩形足迹与渲染包围盒高度。

## 名称表（`extract_locale_names.py`）

离线导出器用游戏的 `Locale.cok` 恢复自动生成的街道/线路/车站名与门牌名。导入器默认直接读取游戏目录（`CS2_GAME_DIR`、`source.json` 记录的目录或常见安装位置）并缓存名称条目到 `cs2-catalog/locale_<语言>.json`；也可以显式生成：

```powershell
python tools/cs2_content_catalog/extract_locale_names.py --game-dir "<游戏目录>" --out "<用户数据目录>/cs2-catalog"
```

## 辅助脚本

`validate_unity_mb.py` 对 `resources.assets` 中的 MonoBehaviour 做逐字节精确消费校验（游戏更新后
先运行它确认字段布局未变）；`lookup_prefab.py` 按类型/名称查表；`unity_objects_map.py` 提取
UnityGUID → 对象映射。格式研究见 `docs/maintenance/research/cs2-content-format.md`。
