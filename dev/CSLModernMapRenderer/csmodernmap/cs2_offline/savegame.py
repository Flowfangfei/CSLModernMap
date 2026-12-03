"""``SaveGameData`` 解析：段表、类型表、原型表、组件块与系统段。

容器由 ``Colossal.Serialization.Entities.EntitySerializer<T>`` 写出：

.. code-block:: text

    [u32 metaSize][Version{u8, i64, i32}][u8 bufferFormat][u16 tagCount][tag × string]
    [i32 usize][i32 csize][zstd 帧] × N        （bufferFormat = CompressedZStd）

段序固定：#0 组件类型表、#1 系统类型表、#2 原型表、#3 起每原型一个组件数据段，
其后每个系统一个段。原型段按原型声明的序列化器顺序依次存放 ``[i32 size][块]``，
``Empty`` 类型的序列化器不占块。实体引用是按原型顺序连续编号后的 ``i32`` 索引，
无效引用为 ``-1``。

本文档中的布局均经 ``昭平 3.cok`` 数据验证，细节见
``docs/maintenance/research/``。
"""
from __future__ import annotations

import bisect
import struct
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import CorruptSaveData, UnsupportedSaveFormat
from .binary import Reader, unfilter
from .container import decompress_zstd

BUFFER_FORMAT_NAMES = {0: "Raw", 1: "CompressedLZ4", 2: "CompressedZStd"}

FLAG_EMPTY = 1
FLAG_COMPONENT = 2
FLAG_BUFFER = 4
FLAG_SHARED = 8
FLAG_ENABLEABLE = 16
FLAG_FILTERED = 32
#: 基础类型占低 4 位；可启用（16）与滤波（32）是叠加位。
_BASE_MASK = 0x0F

#: ``IStrideSerializable.GetStride()`` 的取值，来自各类型 IL；滤波步长不等于记录宽度。
FILTER_STRIDES: dict[str, int] = {
    "Game.Net.Node": 28,
    "Game.Net.Curve": 12,
    "Game.Net.Lane": 24,
    "Game.Prefabs.PrefabRef": 4,
}

#: 已知元素宽度的缓冲区类型（``sizeof(T)``，来自 IL）。
BUFFER_ELEMENT_SIZES: dict[str, int] = {
    "Game.Areas.Node": 16,
}

PREFAB_SYSTEM_NAME = "Game.Prefabs.PrefabSystem"

#: 已验证可解析的游戏版本：``Colossal.Version.m_Version``（i64）→ 游戏版本号。
#: 离线导出器在下列版本的存档上通过端到端验证；未知版本仍会尝试解析，但会给出警告。
KNOWN_SAVE_VERSIONS: dict[int, str] = {
    315325645906790854: "1.6.4f1",
    319758876791574021: "1.7.0f1",
}


def save_version_label(version: int) -> str | None:
    """返回已知版本的游戏版本号；未知版本返回 ``None``。"""
    return KNOWN_SAVE_VERSIONS.get(int(version))


def short_name(qualified_name: str) -> str:
    """``Game.Net.Node, Game, Version=...`` → ``Game.Net.Node``。"""
    return qualified_name.split(",", 1)[0]


@dataclass(frozen=True)
class ComponentType:
    index: int
    flags: int
    qualified_name: str

    @property
    def name(self) -> str:
        return short_name(self.qualified_name)

    @property
    def base(self) -> int:
        return self.flags & _BASE_MASK

    @property
    def enableable(self) -> bool:
        return bool(self.flags & FLAG_ENABLEABLE)

    @property
    def filtered(self) -> bool:
        return bool(self.flags & FLAG_FILTERED)

    def __str__(self) -> str:  # pragma: no cover - 调试辅助
        return f"{self.name}(flags={self.flags})"


@dataclass(frozen=True)
class Archetype:
    """一个原型：拥有相同序列化器集合的实体，在实体表中连续编号。"""

    index: int
    entity_count: int
    entity_start: int
    serializers: tuple[int, ...]

    @property
    def entity_end(self) -> int:
        return self.entity_start + self.entity_count

    def has(self, component_index: int) -> bool:
        return component_index in self._index_set()

    def _index_set(self) -> frozenset[int]:
        cached = getattr(self, "_cached_set", None)
        if cached is None:
            cached = frozenset(self.serializers)
            object.__setattr__(self, "_cached_set", cached)
        return cached

    def component_indices(self) -> tuple[int, ...]:
        return self.serializers


@dataclass
class ComponentBlock:
    """原型段中一个序列化器对应的块。

    ``data`` 已完成启用位剥离与逆滤波；组件数据的每条记录宽 ``record_size``。
    缓冲区块保存每个实体的元素数量与偏移；共享组件保存游程。
    """

    type: ComponentType
    size: int
    record_size: int = 0
    enabled: np.ndarray | None = None
    data: bytes = b""
    lengths: tuple[int, ...] | None = None
    offsets: tuple[int, ...] | None = None
    element_size: int = 0
    runs: tuple[tuple[bytes, int], ...] | None = None
    raw: bytes = b""
    decoded: bool = True
    reason: str = ""

    def require(self) -> "ComponentBlock":
        """领域层取数前调用：未解码的块不能静默当作空数据。"""
        if not self.decoded:
            raise CorruptSaveData(f"{self.type.name}: 数据未解码（{self.reason}）")
        return self

    # -- 组件数据访问 -------------------------------------------------

    def active_rows(self, entity_count: int) -> np.ndarray:
        if self.enabled is None:
            return np.arange(entity_count)
        return np.flatnonzero(self.enabled)

    def records(self, dtype: str | np.dtype) -> np.ndarray:
        self.require()
        if self.type.base != FLAG_COMPONENT or self.record_size == 0:
            raise CorruptSaveData(f"{self.type.name}: 没有逐实体记录")
        item = np.dtype(dtype)
        if item.itemsize != self.record_size:
            raise ValueError(
                f"{self.type.name}: 记录宽度 {self.record_size} 与 {item.itemsize} 不符")
        return np.frombuffer(self.data, dtype=item)

    def record_at(self, row: int) -> bytes:
        if self.enabled is not None:
            row = int(self.active_rows_count_before(row))
        start = row * self.record_size
        return self.data[start:start + self.record_size]

    def active_rows_count_before(self, row: int) -> int:
        if self.enabled is None:
            return row
        return int(np.count_nonzero(self.enabled[:row]))

    # -- 缓冲区访问 ---------------------------------------------------

    def element_count(self, row: int) -> int:
        if self.lengths is None:
            raise CorruptSaveData(f"{self.type.name}: 缓冲区未解码")
        return self.lengths[row]

    def element_bytes(self, row: int, index: int) -> bytes:
        if self.offsets is None or self.element_size == 0:
            raise CorruptSaveData(f"{self.type.name}: 缓冲区未解码")
        start = self.offsets[row] + index * self.element_size
        return self.data[start:start + self.element_size]

    def elements(self, row: int, dtype: str | np.dtype) -> np.ndarray:
        item = np.dtype(dtype)
        if item.itemsize != self.element_size:
            raise ValueError(f"{self.type.name}: 元素宽度 {self.element_size} 与 {item.itemsize} 不符")
        if self.offsets is None or self.lengths is None:
            raise CorruptSaveData(f"{self.type.name}: 缓冲区未解码")
        start = self.offsets[row]
        count = self.lengths[row]
        return np.frombuffer(self.data, dtype=item, count=count, offset=start)


@dataclass(frozen=True)
class SystemSegment:
    index: int
    name: str
    data: bytes


@dataclass(frozen=True)
class PrefabNameEntry:
    """PrefabSystem 段中的一条 ``(类型名, 名称, 16 字节标识)``，下标即 PrefabID。"""

    prefab_id: int
    type_name: str
    name: str
    trailer: bytes


class SaveGameData:
    """只读解析 ``SaveGameData``；各段按需解压并缓存。"""

    def __init__(self, data: bytes | bytearray | memoryview, *, cache_sections: int = 48) -> None:
        self._data = bytes(data)
        self._cache_limit = max(1, int(cache_sections))
        self._cache: dict[int, bytes] = {}
        self._by_archetype: dict[int, list[tuple[str, int]]] = {}
        self._prefab_entries: list[PrefabNameEntry] | None = None
        self._parse_header()
        self._index_sections()
        self._parse_tables()

    # -- 头部与段索引 --------------------------------------------------

    def _parse_header(self) -> None:
        reader = Reader(self._data)
        meta_size = reader.u32()
        meta_start = reader.pos
        self.version_version = reader.u8()
        self.version = reader.i64()
        self.version_extra = reader.i32()
        self.buffer_format = reader.u8()
        if self.buffer_format not in BUFFER_FORMAT_NAMES:
            raise UnsupportedSaveFormat(f"未知的缓冲格式 {self.buffer_format}")
        if self.buffer_format != 2:
            raise UnsupportedSaveFormat(
                f"暂不支持 {BUFFER_FORMAT_NAMES[self.buffer_format]} 缓冲格式的存档")
        tag_count = reader.u16()
        self.tags: list[str] = [reader.string() for _ in range(tag_count)]
        consumed = reader.pos - meta_start
        if consumed != meta_size:
            raise CorruptSaveData(f"元数据块长度不符: 声明 {meta_size}, 实际 {consumed}")
        self._sections_start = reader.pos

    def _index_sections(self) -> None:
        data = self._data
        length = len(data)
        pos = self._sections_start
        index: list[tuple[int, int, int]] = []
        raw_format = self.buffer_format == 0
        while pos < length:
            if raw_format:
                if length - pos < 4:
                    raise CorruptSaveData(f"段头截断于 {pos}")
                (usize,) = struct.unpack_from("<i", data, pos)
                csize = usize
                pos += 4
            else:
                if length - pos < 8:
                    raise CorruptSaveData(f"段头截断于 {pos}")
                usize, csize = struct.unpack_from("<ii", data, pos)
                pos += 8
            if usize < 0 or csize < 0 or pos + csize > length:
                raise CorruptSaveData(f"段 {len(index)} 的长度声明越界: usize={usize} csize={csize}")
            index.append((pos, usize, csize))
            pos += csize
        if pos != length:
            raise CorruptSaveData("段表未覆盖整个 SaveGameData")
        self._section_index = index

    @property
    def section_count(self) -> int:
        return len(self._section_index)

    def section(self, index: int) -> bytes:
        """返回第 ``index`` 个段解压后的内容（LRU 缓存）。"""
        cached = self._cache.get(index)
        if cached is not None:
            return cached
        if not 0 <= index < len(self._section_index):
            raise IndexError(f"段 {index} 超出范围（共 {len(self._section_index)} 段）")
        offset, usize, csize = self._section_index[index]
        if csize == 0:
            payload = b""
        elif self.buffer_format == 0:
            payload = self._data[offset:offset + csize]
        else:
            payload = decompress_zstd(self._data[offset:offset + csize])
        if len(payload) != usize:
            raise CorruptSaveData(f"段 {index} 解压后长度 {len(payload)} 与声明 {usize} 不符")
        if len(self._cache) >= self._cache_limit:
            self._cache.pop(next(iter(self._cache)))
        self._cache[index] = payload
        return payload

    # -- 类型表与原型表 ------------------------------------------------

    def _parse_tables(self) -> None:
        reader = Reader(self.section(0))
        count = reader.i32()
        types: list[ComponentType] = []
        for i in range(count):
            size = reader.i32()
            start = reader.pos
            flags = reader.u8()
            name = reader.string()
            if reader.pos - start != size:
                raise CorruptSaveData(f"组件类型 {i} 长度不符")
            types.append(ComponentType(i, flags, name))
        if reader.remaining:
            raise CorruptSaveData("组件类型表有多余字节")
        self.component_types: list[ComponentType] = types
        self._component_index: dict[str, int] = {}
        for component in types:
            self._component_index.setdefault(component.name, component.index)

        reader = Reader(self.section(1))
        count = reader.i32()
        systems: list[str] = []
        for i in range(count):
            size = reader.i32()
            start = reader.pos
            systems.append(short_name(reader.string()))
            if reader.pos - start != size:
                raise CorruptSaveData(f"系统类型 {i} 长度不符")
        if reader.remaining:
            raise CorruptSaveData("系统类型表有多余字节")
        self.system_types: list[str] = systems

        reader = Reader(self.section(2))
        count = reader.i32()
        archetypes: list[Archetype] = []
        start_index = 0
        for i in range(count):
            size = reader.i32()
            start = reader.pos
            entity_count = reader.i32()
            serializer_count = reader.i32()
            serializers = tuple(reader.i32() for _ in range(serializer_count))
            if reader.pos - start != size:
                raise CorruptSaveData(f"原型 {i} 长度不符")
            for serializer in serializers:
                if not 0 <= serializer < len(types):
                    raise CorruptSaveData(f"原型 {i} 引用了不存在的序列化器 {serializer}")
            archetypes.append(Archetype(i, entity_count, start_index, serializers))
            start_index += entity_count
        if reader.remaining:
            raise CorruptSaveData("原型表有多余字节")
        self.archetypes: list[Archetype] = archetypes
        self._starts = [archetype.entity_start for archetype in archetypes]
        self.entity_count = start_index
        expected = 3 + len(archetypes) + len(systems)
        if len(self._section_index) != expected:
            raise CorruptSaveData(
                f"段数 {len(self._section_index)} 与 3+{len(archetypes)}+{len(systems)} 不符")

    # -- 查询 ----------------------------------------------------------

    def component_index(self, name: str) -> int:
        try:
            return self._component_index[name]
        except KeyError:
            raise KeyError(f"存档中没有组件类型 {name}") from None

    def has_component(self, name: str) -> bool:
        """存档的类型表中是否存在该组件（Empty 类型也算存在）。"""
        return name in self._component_index

    def component(self, name: str) -> ComponentType:
        return self.component_types[self.component_index(name)]

    def archetype_of(self, entity_index: int) -> int:
        if not 0 <= entity_index < self.entity_count:
            raise ValueError(f"实体索引 {entity_index} 越界")
        return bisect.bisect_right(self._starts, entity_index) - 1

    def row_of(self, entity_index: int) -> int:
        archetype = self.archetype_of(entity_index)
        return entity_index - self.archetypes[archetype].entity_start

    def archetypes_with(self, *names: str) -> list[int]:
        """返回同时含有全部指定组件的原型索引，按原型顺序排列。"""
        wanted = [self.component_index(name) for name in names]
        result = []
        for archetype in self.archetypes:
            if archetype.entity_count == 0:
                continue
            serializers = archetype.serializers
            if all(component in serializers for component in wanted):
                result.append(archetype.index)
        return result

    def system_segment(self, name_or_index: str | int) -> SystemSegment:
        if isinstance(name_or_index, str):
            try:
                index = self.system_types.index(name_or_index)
            except ValueError:
                raise KeyError(f"存档中没有系统段 {name_or_index}") from None
        else:
            index = name_or_index
        base = 3 + len(self.archetypes)
        return SystemSegment(index, self.system_types[index], self.section(base + index))

    # -- 原型组件块 ----------------------------------------------------

    def archetype_blocks(self, archetype: int | Archetype) -> dict[str, ComponentBlock]:
        """解码一个原型的全部组件块；块链必须恰好覆盖整段。"""
        arch = self.archetypes[archetype] if isinstance(archetype, int) else archetype
        section = self.section(3 + arch.index)
        reader = Reader(section)
        blocks: dict[str, ComponentBlock] = {}
        for serializer in arch.serializers:
            component = self.component_types[serializer]
            # Empty 类型不写块；但"可启用的 Empty 类型"（flags 17）仍写一个只含启用位的块。
            if component.base == FLAG_EMPTY and not component.enableable:
                continue
            size = reader.i32()
            raw = reader.raw(size)
            name = component.name
            if name in blocks:
                raise CorruptSaveData(f"原型 {arch.index} 的组件 {name} 重复")
            blocks[name] = self._decode_block(component, raw, arch.entity_count, arch.index)
        if reader.remaining:
            raise CorruptSaveData(
                f"原型 {arch.index} 的段有 {reader.remaining} 字节未被块链覆盖")
        return blocks

    def _decode_block(self, component: ComponentType, raw: bytes, count: int,
                      archetype: int) -> ComponentBlock:
        base = component.base
        context = f"原型 {archetype} 组件 {component.name}"
        if base == FLAG_EMPTY:
            return self._decode_mask_only(component, raw, count, context)
        if base == FLAG_COMPONENT:
            return self._decode_component(component, raw, count, context)
        if base == FLAG_BUFFER:
            return self._decode_buffer(component, raw, count, context)
        if base == FLAG_SHARED:
            return self._decode_shared(component, raw, count, context)
        raise UnsupportedSaveFormat(f"{context}: 未知的序列化器类型 {component.flags}")

    @staticmethod
    def _decode_mask_only(component: ComponentType, raw: bytes, count: int,
                          context: str) -> ComponentBlock:
        bytes_needed = (count + 7) // 8
        if component.enableable:
            if len(raw) != bytes_needed:
                raise CorruptSaveData(
                    f"{context}: 启用位块长度 {len(raw)} 与 ceil({count}/8)={bytes_needed} 不符")
            enabled = np.unpackbits(
                np.frombuffer(raw, dtype=np.uint8), bitorder="little", count=count).astype(bool)
            return ComponentBlock(component, len(raw), 0, enabled)
        if raw:
            raise CorruptSaveData(f"{context}: Empty 类型不应有数据")
        return ComponentBlock(component, 0, 0)

    def _decode_component(self, component: ComponentType, raw: bytes, count: int,
                          context: str) -> ComponentBlock:
        body = raw
        enabled = None
        if component.enableable:
            bytes_needed = (count + 7) // 8
            if len(raw) < bytes_needed:
                raise CorruptSaveData(f"{context}: 启用位不足")
            bits = np.frombuffer(raw[:bytes_needed], dtype=np.uint8)
            # Unity Entities 的 EnabledBitArray：字节内低位在前。
            enabled = np.unpackbits(bits, bitorder="little", count=count).astype(bool)
            body = raw[bytes_needed:]
            active = int(np.count_nonzero(enabled))
        else:
            active = count
        block = ComponentBlock(component, len(raw), enabled=enabled, raw=body)
        if component.filtered:
            stride = FILTER_STRIDES.get(component.name)
            if stride is None:
                # 滤波步长未知时无法逆变换，但块链仍然有效；交由领域层决定是否需要。
                block.decoded = False
                block.reason = f"{component.name}: 未知滤波步长"
                return block
            body = unfilter(body, stride)
        if active == 0:
            block.record_size = 0
            block.data = b""
            if body:
                block.decoded = False
                block.reason = f"{context}: 没有启用实体却存在 {len(body)} 字节数据"
            return block
        if len(body) % active:
            # 变长序列化（自定义 ISerializable）的组件没有固定记录宽度。
            block.decoded = False
            block.reason = f"{component.name}: 变长记录（{len(body)} 字节 / {active} 实体）"
            block.data = body
            return block
        block.record_size = len(body) // active
        block.data = bytes(body)
        return block

    def _decode_buffer(self, component: ComponentType, raw: bytes, count: int,
                       context: str) -> ComponentBlock:
        """解码动态缓冲区：``[i32 长度 × n][元素负载]``。

        滤波缓冲区（标志 36）的长度表按步长 4 逆变换；元素负载则**整体**按元素步长
        逆变换一次（不能按实体分别逆变换）。偏移量相对元素负载起点。
        """
        block = ComponentBlock(component, len(raw))
        element_size = BUFFER_ELEMENT_SIZES.get(component.name)
        if element_size is None:
            block.raw = raw
            block.decoded = False
            block.reason = f"{component.name}: 未知元素宽度"
            return block
        stride = FILTER_STRIDES.get(component.name, element_size) if component.filtered else 0
        if component.enableable:
            bytes_needed = (count + 7) // 8
            block.enabled = np.unpackbits(
                np.frombuffer(raw[:bytes_needed], dtype=np.uint8), bitorder="little",
                count=count).astype(bool)
            body = raw[bytes_needed:]
        else:
            body = raw
        table_bytes = count * 4
        if len(body) < table_bytes:
            raise CorruptSaveData(f"{context}: 缓冲区长度表不足")
        table = body[:table_bytes]
        table = unfilter(table, 4) if stride else table
        lengths = struct.unpack(f"<{count}i", table)
        if any(value < 0 for value in lengths):
            raise CorruptSaveData(f"{context}: 缓冲区出现负长度")
        payload = body[table_bytes:]
        if stride and payload:
            payload = unfilter(payload, stride)
        total = sum(lengths) * element_size
        if total != len(payload):
            raise CorruptSaveData(
                f"{context}: 缓冲区元素数据 {len(payload)} 字节与长度表总和 {total} 不符")
        offsets: list[int] = []
        pos = 0
        for length in lengths:
            offsets.append(pos)
            pos += length * element_size
        block.lengths = lengths
        block.offsets = tuple(offsets)
        block.element_size = element_size
        block.data = bytes(payload)
        return block

    def archetype_block(self, archetype: int | Archetype, component: str) -> ComponentBlock | None:
        """只解码原型中的一个组件块；沿块链跳过其它块，不进行解码。

        组件不存在或为 Empty（不写块）时返回 ``None``。
        """
        arch = self.archetypes[archetype] if isinstance(archetype, int) else archetype
        target = self._component_index.get(component)
        if target is None or target not in arch.serializers:
            return None
        reader = Reader(self.section(3 + arch.index))
        for serializer in arch.serializers:
            ctype = self.component_types[serializer]
            if ctype.base == FLAG_EMPTY and not ctype.enableable:
                continue
            size = reader.i32()
            if serializer == target:
                if ctype.base == FLAG_EMPTY:
                    return self._decode_mask_only(ctype, reader.raw(size), arch.entity_count,
                                                  f"原型 {arch.index} 组件 {ctype.name}")
                return self._decode_block(ctype, reader.raw(size), arch.entity_count, arch.index)
            reader.pos += size
        return None

    def _decode_shared(self, component: ComponentType, raw: bytes, count: int,
                       context: str) -> ComponentBlock:
        for value_size in range(1, 65):
            runs, pos, total = [], 0, 0
            while pos < len(raw):
                if pos + value_size + 4 > len(raw):
                    break
                value = raw[pos:pos + value_size]
                (run,) = struct.unpack_from("<i", raw, pos + value_size)
                if run <= 0:
                    break
                runs.append((value, run))
                total += run
                pos += value_size + 4
            if pos == len(raw) and total == count:
                return ComponentBlock(component, len(raw), value_size, None, b"", runs=tuple(runs))
        block = ComponentBlock(component, len(raw))
        block.raw = raw
        block.decoded = False
        return block

    # -- Prefab 名称表 ---------------------------------------------------

    def prefab_entries(self) -> list[PrefabNameEntry]:
        """解析 PrefabSystem 段的 ``(类型名, 名称)`` 表，下标即 PrefabID。"""
        if self._prefab_entries is None:
            segment = self.system_segment(PREFAB_SYSTEM_NAME)
            reader = Reader(segment.data)
            block_size = reader.i32()
            block_start = reader.pos
            count = reader.i32()
            flag = reader.i32()
            entries = []
            for prefab_id in range(count):
                type_name = reader.string()
                name = reader.string()
                trailer = reader.raw(16)
                entries.append(PrefabNameEntry(prefab_id, type_name, name, trailer))
            self._prefab_flag = flag
            self._prefab_trailer_bytes = segment.data[reader.pos:]
            if reader.pos - block_start > block_size:
                raise CorruptSaveData("PrefabSystem 段的条目超出块长度")
            self._prefab_entries = entries
        return self._prefab_entries

    def prefab_names(self) -> dict[int, str]:
        return {entry.prefab_id: entry.name for entry in self.prefab_entries()}

    # -- 诊断 -----------------------------------------------------------

    @property
    def game_version(self) -> str | None:
        """已知版本的游戏版本号；未知版本为 ``None``。"""
        return save_version_label(self.version)

    def summary(self) -> dict[str, Any]:
        return {
            "buffer_format": BUFFER_FORMAT_NAMES[self.buffer_format],
            "version_version": self.version_version,
            "version": self.version,
            "game_version": self.game_version,
            "version_extra": self.version_extra,
            "tags": len(self.tags),
            "sections": len(self._section_index),
            "component_types": len(self.component_types),
            "system_types": len(self.system_types),
            "archetypes": len(self.archetypes),
            "entities": self.entity_count,
            "prefabs": len(self.prefab_entries()),
        }
