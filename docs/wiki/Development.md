# 开发文档

[返回目录](Home.md)

本 fork（[Flowfangfei/CSLModernMap](https://github.com/Flowfangfei/CSLModernMap)）在上游基础上增加了离线解码导出器。相关开发资料：

| 文档 | 内容 |
| --- | --- |
| [离线存档导入](../maintenance/离线存档导入.md) | 架构分层、模块划分、输出契约、数据域对照表、测试与提交规范、状态台账 |
| [CS2 存档格式研究](../maintenance/research/cs2-save-format.md) | `.cok` 容器、`SaveGameData` 段表/类型表/原型表、滤波逆变换、实体重映射 |
| [网络横断面研究](../maintenance/research/cs2-net-composition.md) | 道路宽度、车道构成、方向与形态的离线推导规则与序列化布局 |
| [生成名称研究](../maintenance/research/cs2-names.md) | NameSystem、RandomLocalizationIndex、门牌号规则与 Locale 格式 |
| [内容包格式研究](../maintenance/research/cs2-content-format.md) | Odin 二进制格式、`resources.assets` 中的 Prefab 目录提取 |
| [tools/cs2_content_catalog](../../tools/cs2_content_catalog/README.md) | 目录提取器（可复现工具） |
| [构建说明](../构建说明.md) | 渲染器与模组的编译方法 |
| [持续集成](../maintenance/持续集成.md) | 上游 CI 流程 |

代码位于 `dev/CSLModernMapRenderer/csmodernmap/cs2_offline/`，测试位于 `tests/cs2_offline/`：

```powershell
python -m pytest -q tests/cs2_offline
python main.py import-cok "存档.cok" -o "城市.cmm.gz" --report 导入摘要.json
```

提交规范：`feat(cs2-offline): …`、`fix(cs2-offline): …`、`test(cs2-offline): …`、`docs(cs2-offline): …`；开发用存档副本放在 `tests/fixtures/saves/`（已通过 `.git/info/exclude` 排除，不得提交）。
