"""离线导入《城市：天际线 II》存档（.cok）并转换为 CMM 地图文档。

分层结构：

- :mod:`.container` 读取 ``.cok`` ZIP 容器与条目负载；
- :mod:`.savegame` 解析 ``SaveGameData`` 的段表、类型表、原型表与组件块；
- :mod:`.world` 在其上提供按领域组织的只读访问器；
- :mod:`.prefabs` 解析 Prefab 名称与事实字段；
- :mod:`.domains` 复刻游戏内导出器的制图规则；
- :mod:`.document` 组装并写出 CMM 归档。

格式依据见 ``docs/maintenance/research/``。
"""
from __future__ import annotations


class CS2OfflineError(Exception):
    """离线导入失败的基类；消息中应包含可定位的上下文。"""


class UnsupportedSaveFormat(CS2OfflineError):
    """存档使用了尚未支持的容器格式、缓冲格式或游戏版本。"""


class CorruptSaveData(CS2OfflineError):
    """存档数据与已知布局不符，无法可靠继续。"""


class CokPackageError(CS2OfflineError):
    """`.cok` 容器无法打开、缺少必需条目或条目损坏。"""


from .container import CokEntry, CokPackage, PreviewImage, read_metadata, read_preview  # noqa: E402,F401
from .savegame import (  # noqa: E402,F401
    Archetype,
    ComponentBlock,
    ComponentType,
    PrefabNameEntry,
    SaveGameData,
    SystemSegment,
    short_name,
)

__all__ = [
    "Archetype",
    "ComponentBlock",
    "ComponentType",
    "CS2OfflineError",
    "CokEntry",
    "CokPackage",
    "CokPackageError",
    "CorruptSaveData",
    "PrefabNameEntry",
    "PreviewImage",
    "SaveGameData",
    "SystemSegment",
    "UnsupportedSaveFormat",
    "read_metadata",
    "read_preview",
    "short_name",
]
