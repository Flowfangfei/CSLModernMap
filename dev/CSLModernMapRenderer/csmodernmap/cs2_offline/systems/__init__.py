"""系统段（``GameSystemBase.Serialize``）的类型化解析。

每个模块对应一个 ``Game.Simulation.*`` 系统段，把 ``SystemSegment.data`` 还原为
带字段语义的只读数据结构，不做任何制图决策；制图取舍在 :mod:`cs2_offline.domains`
中完成。布局依据来自各系统 ``Serialize(IWriter)`` 的 IL 与 ``昭平 3.cok`` 的数据验证，
详见 ``docs/maintenance/research/cs2-save-format.md``。

约定：

- 段首 ``[i32 blockSize]`` 等于段长减 4；``IWriter.Write(NativeArray<byte>)`` 不带长度前缀。
- 高度图与水面纹理在写出前都经 ``NativeCompression.FilterDataBeforeWrite`` 以
  ``sizeof(T)`` 为步长滤波，读取时用 :func:`cs2_offline.binary.unfilter` 整块逆变换。
- 布局随存档的 ``Colossal.Version`` 变化；解析器按 :data:`SAVE_FORMAT_VERSIONS`
  中的门槛拒绝未验证的旧版本，并用结构校验（尺寸、剩余字节）捕获其它偏差。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .. import CorruptSaveData, UnsupportedSaveFormat
from ..binary import Reader
from ..savegame import SaveGameData, SystemSegment


@dataclass(frozen=True)
class SaveFormatVersion:
    """``Colossal.Version{u8 m_VersionVersion; i64 m_Version; i32 m_VersionExtra}``。"""

    version_version: int
    version: int
    version_extra: int

    @classmethod
    def of(cls, save: Any) -> "SaveFormatVersion":
        return cls(int(save.version_version), int(save.version), int(save.version_extra))

    def at_least(self, other: "SaveFormatVersion") -> bool:
        """``Version.op_GreaterThanOrEqual``：先比较 ``m_Version``，再比较 ``m_VersionExtra``。"""
        if self.version_version != other.version_version:
            return False
        return (self.version, self.version_extra) >= (other.version, other.version_extra)


#: ``Game.Version`` 静态字段（由 ``Game.Version..cctor`` 的 ``newobj Colossal.Version::.ctor`` 读出）。
#: 这些门槛决定 ``Deserialize`` 走哪条分支，也就是对应版本的 ``Serialize`` 写出的布局。
SAVE_FORMAT_VERSIONS: dict[str, SaveFormatVersion] = {
    "waterElectricityID": SaveFormatVersion(1, 40533500692873512, 0),
    "waterOverflowFix": SaveFormatVersion(1, 58600675817306620, 0),
    "waterInterpolationFix": SaveFormatVersion(1, 58600680119891262, 0),
    "terrainWaterSnowCompression": SaveFormatVersion(1, 288232579796584093, 0),
    "waterGridNotNeeded": SaveFormatVersion(1, 288232584096407038, 0),
}


def read_block(reader: Reader, name: str, data: bytes) -> int:
    """读取段首 ``[i32 blockSize]`` 并校验其等于段长减 4。"""
    block_size = reader.i32()
    if block_size != len(data) - 4:
        raise CorruptSaveData(
            f"{name} 段的 blockSize={block_size} 与段长 {len(data)} 不符（应为段长减 4）")
    return block_size


def require_segment(save: SaveGameData, name: str) -> SystemSegment | None:
    """返回系统段；存档中没有该系统时返回 ``None``。"""
    if name not in getattr(save, "system_types", ()):
        return None
    return save.system_segment(name)


def require_version(save: Any, *gates: str) -> SaveFormatVersion:
    """校验存档版本不低于给定门槛，否则抛 :class:`UnsupportedSaveFormat`。"""
    current = SaveFormatVersion.of(save)
    for gate in gates:
        minimum = SAVE_FORMAT_VERSIONS[gate]
        if not current.at_least(minimum):
            raise UnsupportedSaveFormat(
                f"存档格式版本 {current.version_version}/{current.version}/{current.version_extra} "
                f"低于 {gate}（{minimum.version}），该布局未经离线验证")
    return current
