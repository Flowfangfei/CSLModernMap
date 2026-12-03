"""自定义名称：``Game.UI.NameSystem`` 系统段。

段布局：``[i32 blockSize][i32 count]`` 后 ``count × [i32 entityIndex][string]``。
游戏自动生成的名称（街道名池、区域名等）在运行时产生，不随存档保存；
本模块只提供玩家自定义名称。
"""
from __future__ import annotations

from .binary import Reader
from .savegame import SaveGameData

NAME_SYSTEM = "Game.UI.NameSystem"


class CustomNames:
    """实体索引 → 玩家自定义名称；缺失时为空表。"""

    def __init__(self, save: SaveGameData) -> None:
        self._names: dict[int, str] = {}
        if NAME_SYSTEM not in save.system_types:
            self.missing = True
            return
        self.missing = False
        reader = Reader(save.system_segment(NAME_SYSTEM).data)
        reader.i32()  # blockSize
        count = reader.i32()
        for _ in range(count):
            entity = reader.i32()
            self._names[entity] = reader.string()
        if reader.remaining:
            raise ValueError(f"NameSystem 段有 {reader.remaining} 字节未解析")

    def __len__(self) -> int:
        return len(self._names)

    def get(self, entity_index: int) -> str:
        return self._names.get(int(entity_index), "")

    def __contains__(self, entity_index: int) -> bool:
        return int(entity_index) in self._names

    def items(self):
        return self._names.items()
