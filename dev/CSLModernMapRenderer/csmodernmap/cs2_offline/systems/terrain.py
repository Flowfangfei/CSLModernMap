"""``Game.Simulation.TerrainSystem`` 系统段：两张高度图与地形参数。

布局（``TerrainSystem.Serialize``，经 ``昭平 3.cok`` 验证）::

    [i32 blockSize = 段长 - 4]
    worldHeightmap: [i32 w][i32 h][w*h*u16，stride 2 滤波]   # 地图编辑器世界高度图，覆盖 worldSize
    m_Heightmap:    [i32 w][i32 h][w*h*u16，stride 2 滤波]   # 可玩区高度图，含游戏内地形修改
    [float2 heightScaleOffset][float2 playableOffset][float2 playableArea]
    [float2 worldOffset][float2 worldSize][float2 worldHeightMinMax]

两张纹理都是 ``GraphicsFormat.R16_UNorm``（``SerializeHeightmap`` 的 ``Texture2D`` 构造参数 21），
行优先，第 0 行位于世界最小 Z：``TerrainUtils.ToHeightmapSpace`` 直接以
``floor(z * scale.z)`` 作为行号。纹理为空时写 ``[i32 0][i32 0]``。

坐标换算（``TerrainSystem.GetHeightData`` 与 ``TerrainUtils``，已用 13 512 个网络节点的高程验证，
中位偏差 0.000 m）：

- ``scale.xz = resolution.xz / kDefaultMapSize(14336)``（纹素/米），``cell = 1 / scale.xz = 3.5 m``；
- ``scale.y = 65535 / max(1, heightScaleOffset.x)``，
  ``高程(米) = v / scale.y - (-heightScaleOffset.y) = v * heightScaleOffset.x / 65535 + heightScaleOffset.y``；
- 纹素 (i, j) 的中心位于 ``playableOffset.xz + ((i + 0.5) / scale.x, (j + 0.5) / scale.z)``，
  即 ``GetHeightData`` 返回的 ``offset = -positionOffset - 0.5 / scale.xz`` 的相反数。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from .. import CorruptSaveData
from ..binary import Reader, unfilter
from ..savegame import SaveGameData
from . import read_block, require_segment, require_version

TERRAIN_SYSTEM = "Game.Simulation.TerrainSystem"

#: ``TerrainSystem.kDefaultMapSize``：可玩区边长（米），也是高度图 X/Z 方向的世界跨度。
MAP_SIZE = 14336.0
#: ``TerrainSystem.kDownScaledHeightmapScale``：外围（backdrop）高度图相对主高度图的缩小倍数。
DOWNSCALED_HEIGHTMAP_SCALE = 4
#: ``GetHeightData`` 中 ``resolution.y = 65536``，``scale.y`` 的分母是 ``resolution.y - 1``。
HEIGHT_RANGE_DENOMINATOR = 65535
#: 滤波步长 = ``sizeof(ushort)``。
HEIGHTMAP_STRIDE = 2

_PARAM_NAMES = (
    "height_scale_offset",
    "playable_offset",
    "playable_area",
    "world_offset",
    "world_size",
    "world_height_min_max",
)


class Float2(NamedTuple):
    """``Unity.Mathematics.float2``；对 XZ 平面上的量而言 ``y`` 就是 Z 分量。"""

    x: float
    y: float


@dataclass(frozen=True)
class TerrainSegment:
    """类型化的 ``TerrainSystem`` 段。``heightmap`` 是可玩区主高度图（``m_Heightmap``），
    ``world_heightmap`` 是覆盖整个 ``world_size`` 的地图编辑器高度图，也是外围地形的唯一来源。"""

    index: int
    width: int
    height: int
    heightmap: np.ndarray
    world_width: int
    world_height: int
    world_heightmap: np.ndarray | None
    height_scale_offset: Float2
    playable_offset: Float2
    playable_area: Float2
    world_offset: Float2
    world_size: Float2
    world_height_min_max: Float2

    @property
    def has_backdrop(self) -> bool:
        """``worldHeightmap`` 非空，即游戏内 ``HasBackdrop`` 的离线等价条件。"""
        return self.world_heightmap is not None and self.world_width > 0 and self.world_height > 0

    @property
    def cell(self) -> float:
        """主高度图每个纹素覆盖的米数（``1 / scale.x``，PC 上为 3.5 m）。"""
        if self.width <= 0:
            return 0.0
        return MAP_SIZE / self.width

    @property
    def meters_per_unit(self) -> float:
        """u16 高度值 → 米的系数：``max(1, heightScaleOffset.x) / 65535``。"""
        return max(1.0, float(self.height_scale_offset.x)) / HEIGHT_RANGE_DENOMINATOR

    def to_meters(self, values: np.ndarray) -> np.ndarray:
        """``TerrainUtils.ToWorldSpace``：``v / scale.y - offset.y``。"""
        return values.astype(np.float32) * np.float32(self.meters_per_unit) + np.float32(self.height_scale_offset.y)

    def backdrop_heightmap(self) -> np.ndarray | None:
        """外围降采样高度图（游戏内 ``m_CPUHeightsDownscaled``，R16_UNorm，主图 1/4 分辨率）。

        游戏用计算着色器对级联纹理做 4 倍降采样，离线无法复刻其滤波核，这里取
        ``worldHeightmap`` 的 4×4 均值并量化到 u16；仅覆盖可玩区之外的区域时才会被用到。
        """
        if not self.has_backdrop:
            return None
        factor = DOWNSCALED_HEIGHTMAP_SCALE
        h, w = self.world_heightmap.shape
        h4, w4 = h // factor, w // factor
        if h4 <= 0 or w4 <= 0:
            return None
        trimmed = self.world_heightmap[:h4 * factor, :w4 * factor].astype(np.float32)
        boxes = trimmed.reshape(h4, factor, w4, factor).mean(axis=(1, 3))
        return np.clip(np.rint(boxes), 0, 65535).astype(np.uint16)


def _read_heightmap(reader: Reader, name: str) -> tuple[int, int, np.ndarray]:
    width = reader.i32()
    height = reader.i32()
    if width < 0 or height < 0:
        raise CorruptSaveData(f"{TERRAIN_SYSTEM} 段的 {name} 尺寸为负: {width}×{height}")
    if width == 0 and height == 0:
        # SerializeHeightmap 对空纹理写 [i32 0][i32 0]。
        return 0, 0, np.zeros((0, 0), dtype=np.uint16)
    if width == 0 or height == 0:
        raise CorruptSaveData(f"{TERRAIN_SYSTEM} 段的 {name} 只有一维为零: {width}×{height}")
    raw = reader.raw(width * height * HEIGHTMAP_STRIDE)
    values = np.frombuffer(unfilter(raw, HEIGHTMAP_STRIDE), dtype="<u2").reshape(height, width)
    return width, height, values.copy()


def parse_terrain_data(data: bytes, index: int = -1) -> TerrainSegment:
    """解析 ``TerrainSystem`` 段的原始字节。"""
    reader = Reader(data)
    read_block(reader, TERRAIN_SYSTEM, data)
    world_width, world_height, world_map = _read_heightmap(reader, "worldHeightmap")
    width, height, heightmap = _read_heightmap(reader, "m_Heightmap")
    params = {name: Float2(reader.f32(), reader.f32()) for name in _PARAM_NAMES}
    if reader.remaining:
        raise CorruptSaveData(f"{TERRAIN_SYSTEM} 段有 {reader.remaining} 字节未被布局覆盖")
    for name in ("playable_offset", "playable_area", "world_offset", "world_size", "height_scale_offset"):
        if not all(np.isfinite(value) for value in params[name]):
            raise CorruptSaveData(f"{TERRAIN_SYSTEM} 段的 {name} 含非有限值: {params[name]}")
    return TerrainSegment(
        index=index,
        width=width,
        height=height,
        heightmap=heightmap,
        world_width=world_width,
        world_height=world_height,
        world_heightmap=world_map if world_map.size else None,
        **params,
    )


def parse_terrain_segment(save: SaveGameData) -> TerrainSegment | None:
    """解析存档的 ``TerrainSystem`` 段；没有该系统时返回 ``None``。

    存档版本低于 ``terrainWaterSnowCompression`` 时高度图未经原生滤波，布局未经验证，
    抛 :class:`UnsupportedSaveFormat`。
    """
    segment = require_segment(save, TERRAIN_SYSTEM)
    if segment is None:
        return None
    require_version(save, "terrainWaterSnowCompression")
    return parse_terrain_data(segment.data, segment.index)


__all__ = [
    "DOWNSCALED_HEIGHTMAP_SCALE",
    "HEIGHT_RANGE_DENOMINATOR",
    "HEIGHTMAP_STRIDE",
    "MAP_SIZE",
    "TERRAIN_SYSTEM",
    "Float2",
    "TerrainSegment",
    "parse_terrain_data",
    "parse_terrain_segment",
]
