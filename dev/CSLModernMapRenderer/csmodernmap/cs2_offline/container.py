"""``.cok`` ZIP 容器：条目、内容标识与条目负载解码。

存档与内容包共用同一容器：ZIP 条目名形如 ``<名称>.<类型>``，每个条目
带一个 32 位十六进制的内容标识条目 ``<名称>.<类型>.cid``，存档的
``SaveGameMetadata`` JSON 通过标识引用预览图与世界数据。
"""
from __future__ import annotations

import io
import json
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import CokPackageError, CorruptSaveData, UnsupportedSaveFormat

try:  # noqa: SIM105 - 保持为可选导入以便给出清晰的错误信息
    import zstandard as _zstd
except ImportError:  # pragma: no cover - 依赖缺失属于部署问题
    _zstd = None

_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_TEXTURE_HEADER_SIZE = 18


def _decode_entry_name(info: zipfile.ZipInfo) -> str:
    """UTF-8 标志位置位时 zipfile 已正确解码；否则按 cp437→utf-8 还原。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        return info.filename.encode("cp437").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return info.filename


def decompress_zstd(payload: bytes) -> bytes:
    if _zstd is None:
        raise UnsupportedSaveFormat("需要 zstandard 模块才能读取 .cok 条目负载")
    try:
        reader = _zstd.ZstdDecompressor().stream_reader(io.BytesIO(payload), read_across_frames=True)
        with reader:
            return reader.read()
    except _zstd.ZstdError as error:
        raise CorruptSaveData(f"zstd 帧损坏: {error}") from error


@dataclass(frozen=True)
class CokEntry:
    """一个 ZIP 条目；``data`` 是未解码的条目负载。"""

    name: str
    stem: str
    kind: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    def decode(self) -> bytes:
        """解码条目负载：自定义头部 + zstd 帧，或原始负载。"""
        return decode_payload(self.data, self.kind)


def decode_payload(data: bytes, kind: str = "") -> bytes:
    """识别条目负载格式并返回解压后的内容。

    已知布局：

    - ``Texture``：18 字节头（宽、高、压缩长度等）后接 zstd 帧；
    - 其它：若开头 64 字节内出现 zstd 魔数则从魔数处解压，否则原样返回。
    """
    magic_at = data.find(_ZSTD_MAGIC, 0, 64)
    if magic_at < 0:
        return data
    if kind == "Texture":
        if magic_at != _TEXTURE_HEADER_SIZE:
            raise CorruptSaveData(f"Texture 头部长度异常: {magic_at}")
        header = texture_header(data)
        if header.compressed_size != len(data) - _TEXTURE_HEADER_SIZE:
            raise CorruptSaveData("Texture 压缩长度与头部长度字段不一致")
    return decompress_zstd(data[magic_at:])


@dataclass(frozen=True)
class TextureHeader:
    width: int
    height: int
    compressed_size: int
    format_bytes: bytes


def texture_header(data: bytes) -> TextureHeader:
    """解析 ``TextureAsset.SaveCompressed`` 写出的 18 字节头。

    偏移 2/4 为 ``u16`` 宽高，偏移 14 为 ``u32`` 压缩长度；其余字段
    （格式与标志）含义未验证，原样保留。
    """
    if len(data) < _TEXTURE_HEADER_SIZE or data[:2] != b"\x05\x00":
        raise CorruptSaveData("不是已知的 Texture 负载头部")
    width, height = struct.unpack_from("<HH", data, 2)
    compressed_size = struct.unpack_from("<I", data, 14)[0]
    return TextureHeader(width, height, compressed_size, bytes(data[6:13]) + bytes(data[13:14]))


@dataclass(frozen=True)
class PreviewImage:
    width: int
    height: int
    rgba: bytes


class CokPackage:
    """只读打开一个 ``.cok`` 文件。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            self._zip = zipfile.ZipFile(self.path)
        except (zipfile.BadZipFile, OSError) as error:
            raise CokPackageError(f"无法打开 .cok 文件: {self.path}") from error
        if not self._zip.infolist() or self._zip.infolist()[0].file_size < 0:
            raise CokPackageError(f".cok 文件为空: {self.path}")
        self._entries: dict[str, CokEntry] = {}
        self._cids: dict[str, str] = {}
        for info in self._zip.infolist():
            if info.is_dir():
                continue
            name = _decode_entry_name(info)
            stem, _, kind = name.rpartition(".")
            if not stem or not kind:
                continue
            try:
                data = self._zip.read(info)
            except (zipfile.BadZipFile, zlib.error, OSError) as error:
                raise CokPackageError(f"读取条目失败: {name}") from error
            if kind == "cid":
                self._cids[stem] = data.decode("ascii", "replace").strip()
            else:
                if name in self._entries:
                    raise CokPackageError(f"重复的条目: {name}")
                self._entries[name] = CokEntry(name, stem, kind, data)

    @classmethod
    def open(cls, path: str | Path) -> "CokPackage":
        return cls(path)

    def __enter__(self) -> "CokPackage":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._zip.close()

    @property
    def entries(self) -> list[CokEntry]:
        return list(self._entries.values())

    @property
    def kinds(self) -> list[str]:
        return [entry.kind for entry in self._entries.values()]

    def entry(self, kind: str, stem: str | None = None) -> CokEntry | None:
        if stem is not None:
            return self._entries.get(f"{stem}.{kind}")
        for entry in self._entries.values():
            if entry.kind == kind:
                return entry
        return None

    def content_id(self, kind: str) -> str | None:
        for stem, cid in self._cids.items():
            if stem.rpartition(".")[2] == kind:
                return cid
        return None

    def decode(self, kind: str) -> bytes:
        entry = self.entry(kind)
        if entry is None:
            raise CokPackageError(f".cok 中没有 {kind} 条目: {self.path}")
        return entry.decode()


def read_metadata(package: CokPackage) -> dict:
    """读取 ``SaveGameMetadata`` JSON（UTF-8 BOM）。"""
    raw = package.decode("SaveGameMetadata")
    return json.loads(raw.decode("utf-8-sig"))


def read_preview(package: CokPackage) -> PreviewImage | None:
    entry = package.entry("Texture")
    if entry is None:
        return None
    header = texture_header(entry.data)
    rgba = entry.decode()
    expected = header.width * header.height * 4
    if len(rgba) != expected:
        raise CorruptSaveData(f"预览图负载长度 {len(rgba)} 与 {header.width}x{header.height} 不符")
    return PreviewImage(header.width, header.height, rgba)
