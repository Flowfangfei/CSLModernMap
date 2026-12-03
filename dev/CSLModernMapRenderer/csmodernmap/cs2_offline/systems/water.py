"""``Game.Simulation.WaterSystem`` 系统段：水面纹理与海平面。

布局（``WaterSystem.Serialize``，经 ``昭平 3.cok`` 验证，段长 83,886,126 B）::

    [i32 blockSize = 段长 - 4]
    [u32 m_PreviousReadyFrame][u32 m_LastReadyFrame]          # 版本 < waterInterpolationFix 的旧存档为两个 float
    [u64 m_NextSimulationFrame]                               # 版本 < waterOverflowFix 的旧存档为 u32
    [i32 m_TexSize.x][i32 m_TexSize.y]                        # PC 上 2048×2048
    [float4 × (x*y)，stride 16 滤波]                          # WaterTexture：R32G32B32A32_SFloat
    [f32 m_SeaLevel][bool m_SimulateBackdrop][i32 m_NextSourceId]
    [i32 backdrop w][i32 backdrop h][bool m_UseLegacyWaterSources]   # 外围水面纹理，PC 上 1024×1024
    [float4 × (bw*bh)，stride 16 滤波]                        # WaterBackdropRenderTexture

每个 ``float4`` 按 ``SurfaceWater::.ctor(float4 v)`` 解释：``m_Depth = max(v.x, 0)``、
``m_Velocity = (v.y, v.z)``、``m_Polluted = v.w``，即 ``(水深, 流速 X, 流速 Z, 污染)``。
水面纹理行优先，第 0 行位于世界最小 Z（已用水陆分布对照地形验证）；纹素 (i, j) 覆盖
``[-kMapSize/2 + (j*kCellSize, i*kCellSize), +kCellSize)``，``kCellSize = 14336 / 2048 = 7 m``
（``BaseDataReader.GetSurfaceData``：``offset = (kMapSize/2, 0, kMapSize/2)``，``scale = 纹素/米``）。

``m_SeaLevel`` 是地图的海平面高度（米），不是常量；夹具中为 93.0。
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from .. import CorruptSaveData
from ..binary import Reader, unfilter
from ..savegame import SaveGameData
from . import read_block, require_segment, require_version

WATER_SYSTEM = "Game.Simulation.WaterSystem"

#: ``WaterSystem.kMapSize``：水面纹理覆盖的世界边长（米）。
MAP_SIZE = 14336.0
#: ``QuadWaterBuffer.Init``：水面与外围水面纹理都是 ``GraphicsFormat`` 52 = R32G32B32A32_SFloat。
WATER_TEXEL_SIZE = 16
#: 水面纹素下标（``SurfaceWater`` 字段顺序与 ``float4`` 分量的对应）。
CHANNEL_DEPTH = 0
CHANNEL_VELOCITY_X = 1
CHANNEL_VELOCITY_Z = 2
CHANNEL_POLLUTED = 3


@dataclass(frozen=True)
class WaterSegment:
    """类型化的 ``WaterSystem`` 段。``surface`` 形状为 ``(height, width, 4)`` 的 float32。"""

    index: int
    previous_ready_frame: int
    last_ready_frame: int
    next_simulation_frame: int
    width: int
    height: int
    surface: np.ndarray
    sea_level: float
    simulate_backdrop: bool
    next_source_id: int
    backdrop_width: int
    backdrop_height: int
    use_legacy_water_sources: bool
    backdrop: np.ndarray

    @property
    def cell(self) -> float:
        """每个水面纹素覆盖的米数（``1 / scale.x``，PC 上为 7 m）。"""
        if self.width <= 0:
            return 0.0
        return MAP_SIZE / self.width

    @property
    def origin(self) -> tuple[float, float]:
        """水面网格左下角 ``-offset.xz``。"""
        return (-MAP_SIZE / 2.0, -MAP_SIZE / 2.0)

    def depths(self) -> np.ndarray:
        """``SurfaceWater.m_Depth``：``max(v.x, 0)``，形状 ``(height, width)``，单位米。"""
        return np.maximum(self.surface[:, :, CHANNEL_DEPTH], np.float32(0.0))


def _read_surface(reader: Reader, name: str, width: int, height: int) -> np.ndarray:
    if width <= 0 or height <= 0:
        raise CorruptSaveData(f"{WATER_SYSTEM} 段的 {name} 尺寸非法: {width}×{height}")
    raw = reader.raw(width * height * WATER_TEXEL_SIZE)
    values = np.frombuffer(unfilter(raw, WATER_TEXEL_SIZE), dtype="<f4").reshape(height, width, 4)
    return values.copy()


def parse_water_data(data: bytes, index: int = -1) -> WaterSegment:
    """解析 ``WaterSystem`` 段的原始字节（当前版本的布局：``u64`` 帧计数）。"""
    reader = Reader(data)
    read_block(reader, WATER_SYSTEM, data)
    previous_ready_frame = reader.u32()
    last_ready_frame = reader.u32()
    next_simulation_frame = reader.i64() & 0xFFFFFFFFFFFFFFFF
    width = reader.i32()
    height = reader.i32()
    surface = _read_surface(reader, "WaterTexture", width, height)
    sea_level = reader.f32()
    simulate_backdrop = bool(reader.u8())
    next_source_id = reader.i32()
    backdrop_width = reader.i32()
    backdrop_height = reader.i32()
    use_legacy_water_sources = bool(reader.u8())
    backdrop = _read_surface(reader, "WaterBackdropRenderTexture", backdrop_width, backdrop_height)
    if reader.remaining:
        raise CorruptSaveData(f"{WATER_SYSTEM} 段有 {reader.remaining} 字节未被布局覆盖")
    return WaterSegment(
        index=index,
        previous_ready_frame=previous_ready_frame,
        last_ready_frame=last_ready_frame,
        next_simulation_frame=next_simulation_frame,
        width=width,
        height=height,
        surface=surface,
        sea_level=float(sea_level),
        simulate_backdrop=simulate_backdrop,
        next_source_id=next_source_id,
        backdrop_width=backdrop_width,
        backdrop_height=backdrop_height,
        use_legacy_water_sources=use_legacy_water_sources,
        backdrop=backdrop,
    )


def parse_water_segment(save: SaveGameData) -> WaterSegment | None:
    """解析存档的 ``WaterSystem`` 段；没有该系统时返回 ``None``。

    低于 ``waterGridNotNeeded`` 的旧存档在纹理前多出一块模拟网格、帧计数宽度也不同，
    布局未经验证，抛 :class:`UnsupportedSaveFormat`。
    """
    segment = require_segment(save, WATER_SYSTEM)
    if segment is None:
        return None
    require_version(save, "waterOverflowFix", "waterInterpolationFix", "waterGridNotNeeded")
    return parse_water_data(segment.data, segment.index)


__all__ = [
    "CHANNEL_DEPTH",
    "CHANNEL_POLLUTED",
    "CHANNEL_VELOCITY_X",
    "CHANNEL_VELOCITY_Z",
    "MAP_SIZE",
    "WATER_SYSTEM",
    "WATER_TEXEL_SIZE",
    "WaterSegment",
    "parse_water_data",
    "parse_water_segment",
]
