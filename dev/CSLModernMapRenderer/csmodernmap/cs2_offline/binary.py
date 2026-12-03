"""Colossal 二进制写入器（``Colossal.Serialization.Entities.BinaryWriter``）的读取工具。"""
from __future__ import annotations

import struct

import numpy as np

from . import CorruptSaveData


class Reader:
    """顺序读取小端基本类型；字符串长度按 UTF-16 码元计数。"""

    __slots__ = ("data", "pos")

    def __init__(self, data: bytes | memoryview, pos: int = 0) -> None:
        self.data = bytes(data) if isinstance(data, memoryview) else data
        self.pos = pos

    @property
    def remaining(self) -> int:
        return len(self.data) - self.pos

    def _take(self, size: int) -> bytes:
        end = self.pos + size
        if end > len(self.data):
            raise CorruptSaveData(f"unexpected end of data at {self.pos} (+{size})")
        chunk = self.data[self.pos:end]
        self.pos = end
        return chunk

    def i32(self) -> int:
        return struct.unpack("<i", self._take(4))[0]

    def u32(self) -> int:
        return struct.unpack("<I", self._take(4))[0]

    def i64(self) -> int:
        return struct.unpack("<q", self._take(8))[0]

    def u8(self) -> int:
        return self._take(1)[0]

    def u16(self) -> int:
        return struct.unpack("<H", self._take(2))[0]

    def f32(self) -> float:
        return struct.unpack("<f", self._take(4))[0]

    def raw(self, size: int) -> bytes:
        return self._take(size)

    def string(self) -> str:
        """读取 ``[i32 UTF-16 码元数][UTF-8 字节]``。

        长度是 ``string.Length``（UTF-16 码元数），而负载按 UTF-8 写出；
        中文等非 ASCII 名称两者不相等，必须按码元增量解码。
        """
        units = self.i32()
        if units < 0:
            raise CorruptSaveData(f"negative string length {units} at {self.pos - 4}")
        if units == 0:
            return ""
        # ASCII 快速路径：所有字节 < 0x80 时码元数等于字节数。
        end = self.pos + units
        if end <= len(self.data) and all(byte < 0x80 for byte in self.data[self.pos:end]):
            self.pos = end
            return self.data[self.pos - units:self.pos].decode("ascii")
        pieces: list[str] = []
        count = 0
        while count < units:
            first = self._peek(1)[0]
            if first < 0x80:
                width, unit_count = 1, 1
            elif first & 0xE0 == 0xC0:
                width, unit_count = 2, 1
            elif first & 0xF0 == 0xE0:
                width, unit_count = 3, 1
            else:
                # 代理对占两个 UTF-16 码元。
                width, unit_count = 4, 2
            pieces.append(self._take(width).decode("utf-8"))
            count += unit_count
        return "".join(pieces)

    def _peek(self, size: int) -> bytes:
        end = self.pos + size
        if end > len(self.data):
            raise CorruptSaveData(f"unexpected end of data at {self.pos} (+{size})")
        return self.data[self.pos:end]


def unfilter(data: bytes | memoryview | np.ndarray, stride: int) -> bytes:
    """逆变换 ``PipelinePlugin!filter_strided_data``。

    原生滤波先把整块按 ``stride`` 转置成字节平面，再做 mod-256 差分；
    逆变换即先累加和再转置回去。滤波单位是一次 ``Write(bytes, stride)``
    调用，必须对整块执行；``stride`` 取自类型的 ``GetStride()``，不一定等于
    每实体的序列化宽度（例如 ``Game.Net.Curve`` 记录 48 字节而步长为 12）。
    """
    if stride <= 0:
        raise ValueError("stride must be positive")
    buf = memoryview(data)
    count = len(buf) // stride
    full = count * stride
    if full == 0:
        return bytes(buf) + b""
    # cumsum 在 uint8 上自然按 256 回绕，与 int64 再取模等价但更省内存。
    planes = np.cumsum(np.frombuffer(buf[:full], dtype=np.uint8), dtype=np.uint8)
    body = planes.reshape(stride, count).T.tobytes()
    if len(buf) > full:
        body += bytes(buf[full:])
    return body


def unfilter_reference(data: bytes | memoryview, stride: int) -> bytes:
    """与原生实现逐字节对照过的 int64 参考版本，仅用于测试。"""
    buf = memoryview(data)
    count = len(buf) // stride
    full = count * stride
    sums = np.cumsum(np.frombuffer(buf[:full], dtype=np.uint8).astype(np.int64)) & 0xFF
    body = sums.astype(np.uint8).reshape(stride, count).T.tobytes()
    return body + (bytes(buf[full:]) if len(buf) > full else b"")
