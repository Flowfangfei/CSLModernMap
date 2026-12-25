"""Prefab 目录：把存档中的 Prefab 引用解析为 PrefabID、名称与 Prefab 组件块。

存档把所有被引用的 prefab 作为实体保存（``Game.Prefabs.PrefabData`` = PrefabID，
其余 ``Game.Prefabs.*`` 组件与游戏内相同），``Game.Prefabs.PrefabSystem`` 系统段
给出 ``(类型名, 名称)`` 表，下标即 PrefabID。组合类 prefab（NetCompositionData 等）
不随存档保存。
"""
from __future__ import annotations

from dataclasses import dataclass

from .savegame import ComponentBlock, PrefabNameEntry, SaveGameData

PREFAB_REF = "Game.Prefabs.PrefabRef"
PREFAB_DATA = "Game.Prefabs.PrefabData"


@dataclass(frozen=True)
class PrefabInfo:
    prefab_id: int
    entity_index: int
    type_name: str
    name: str
    trailer: bytes


class PrefabCatalog:
    """按需解码 Prefab 原型段并缓存；所有查询只读。"""

    def __init__(self, save: SaveGameData) -> None:
        self._save = save
        self._ref_index = save.component_index(PREFAB_REF)
        self._data_index = save.component_index(PREFAB_DATA)
        self._entries: list[PrefabNameEntry] = save.prefab_entries()
        self._entity_to_id: dict[int, int] = {}
        self._id_to_entity: dict[int, int] = {}
        self._archetype_cache: dict[int, dict[str, ComponentBlock]] = {}
        self._blocks_by_id: dict[int, dict[str, ComponentBlock]] = {}
        self._build_index()

    def _build_index(self) -> None:
        save = self._save
        for archetype in save.archetypes:
            if self._data_index not in archetype.serializers or archetype.entity_count == 0:
                continue
            blocks = self._archetype_blocks(archetype.index)
            data_block = blocks.get(PREFAB_DATA)
            if data_block is None or data_block.record_size != 4:
                continue
            ids = data_block.records("<i4")
            for row, prefab_id in enumerate(ids.tolist()):
                entity = archetype.entity_start + row
                self._entity_to_id[entity] = int(prefab_id)
                if int(prefab_id) >= 0:
                    self._id_to_entity[int(prefab_id)] = entity

    def _archetype_blocks(self, archetype: int) -> dict[str, ComponentBlock]:
        blocks = self._archetype_cache.get(archetype)
        if blocks is None:
            blocks = self._save.archetype_blocks(archetype)
            self._archetype_cache[archetype] = blocks
        return blocks

    # -- 查询 -------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._entries)

    def entry(self, prefab_id: int) -> PrefabNameEntry:
        return self._entries[prefab_id]

    def prefab_id_of(self, entity_index: int | None) -> int | None:
        """PrefabRef 指向的实体索引 → PrefabID；不是 prefab 实体（或引用为空）时返回 None。"""
        if entity_index is None:
            return None
        return self._entity_to_id.get(int(entity_index))

    def entity_of(self, prefab_id: int) -> int | None:
        return self._id_to_entity.get(int(prefab_id))

    def row_of(self, prefab_id: int) -> int | None:
        """该 prefab 在其原型块中的行号；无效 PrefabID 为 ``None``。"""
        entity = self._id_to_entity.get(int(prefab_id))
        if entity is None:
            return None
        archetype = self._save.archetype_of(entity)
        return entity - self._save.archetypes[archetype].entity_start

    def blocks_of_id(self, prefab_id: int) -> dict[str, ComponentBlock]:
        cached = self._blocks_by_id.get(prefab_id)
        if cached is None:
            entity = self._id_to_entity.get(prefab_id)
            if entity is None:
                return {}
            cached = self._archetype_blocks(self._save.archetype_of(entity))
            self._blocks_by_id[prefab_id] = cached
        return cached

    def blocks_of(self, entity_index: int) -> dict[str, ComponentBlock]:
        prefab_id = self.prefab_id_of(entity_index)
        return {} if prefab_id is None else self.blocks_of_id(prefab_id)

    def component(self, prefab_id: int, name: str) -> ComponentBlock | None:
        return self.blocks_of_id(prefab_id).get(name)

    def has(self, prefab_id: int, name: str) -> bool:
        return name in self.blocks_of_id(prefab_id)

    def name_of(self, entity_index: int) -> str:
        prefab_id = self.prefab_id_of(entity_index)
        if prefab_id is None or prefab_id < 0 or prefab_id >= len(self._entries):
            return ""
        return self._entries[prefab_id].name

    def info_of(self, entity_index: int) -> PrefabInfo | None:
        prefab_id = self.prefab_id_of(entity_index)
        if prefab_id is None or not 0 <= prefab_id < len(self._entries):
            return None
        entry = self._entries[prefab_id]
        return PrefabInfo(prefab_id, int(entity_index), entry.type_name, entry.name, entry.trailer)

    def ids_with(self, *component_names: str) -> list[int]:
        """含有全部指定组件的 prefab 的 PrefabID 列表。"""
        wanted = [self._save.component_index(name) for name in component_names]
        result = []
        for archetype in self._save.archetypes:
            if self._data_index not in archetype.serializers or archetype.entity_count == 0:
                continue
            if not all(component in archetype.serializers for component in wanted):
                continue
            blocks = self._archetype_blocks(archetype.index)
            ids = blocks[PREFAB_DATA].records("<i4")
            result.extend(int(value) for value in ids.tolist() if int(value) >= 0)
        return result

    def prefab_ids_by_type(self, type_name: str) -> list[int]:
        return [entry.prefab_id for entry in self._entries if entry.type_name == type_name]
