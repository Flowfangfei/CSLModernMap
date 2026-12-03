"""地形、水域与海平面：复刻 ``codemod/CS2/Systems/TerrainExport.cs``。

上游流程（``BuildTerrain``）与离线实现的逐项对应：

| 上游 | 离线来源 |
| --- | --- |
| ``terrain.GetHeightData(true)`` → ``heights``/``downscaledHeights``/``scale``/``offset`` | :func:`height_data`：``m_Heightmap`` 作主图，``worldHeightmap`` 的 4×4 均值作外围图 |
| ``TerrainUtils.SampleHeight``（可玩区内双线性插值；越界且有外围图时用外围图） | :func:`sample_heights`（含 ``SampleHeightBackdrop`` 的 ``ToBackdropSpace`` 映射） |
| 目标网格 1024×1024；``IncludeOutsideTerrain`` 时 ``round(1024 × worldSize / span)`` | :data:`TARGET_CELLS_PER_AXIS` 与 ``include_outside_terrain`` 选项 |
| ``water.SeaLevel`` | ``WaterSystem.m_SeaLevel``（:mod:`cs2_offline.systems.water`） |
| ``ResampleWaterDepth``：目标格覆盖的源格取最大深度 | :func:`resample_water_depth` |
| 外围区域 ``max(0, seaLevel - height)`` | 同 |
| ``WATER_UNAVAILABLE`` → 省略 ``water_depth`` | 额外用海平面覆盖近似并写 ``WATER_DEPTH_APPROXIMATED`` |

网格约定与上游相同：行朝世界正 Z（``rows=north;columns=east``），采样点位于目标格中心
``origin + (c + 0.5) × cell``；``origin`` 是 ``GetHeightData`` 给出的 ``-offset``，即主图第 0 个
纹素中心（PC 上为 ``playableOffset + 0.5 / scale`` = -7166.25），而不是可玩区角点。
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

from .. import CS2OfflineError, CorruptSaveData, UnsupportedSaveFormat
from ...cmm.model import Grid, Vec2
from ..issues import DomainResult, IssueCollector
from ..systems.terrain import (
    DOWNSCALED_HEIGHTMAP_SCALE,
    HEIGHT_RANGE_DENOMINATOR,
    MAP_SIZE,
    TERRAIN_SYSTEM,
    TerrainSegment,
    parse_terrain_segment,
)
from ..systems.water import WATER_SYSTEM, WaterSegment, parse_water_segment

DOMAIN = "terrain"
GRID_AXIS = "rows=north;columns=east"
#: 上游固定以 1024 列覆盖主图跨度（``TerrainExport.BuildTerrain`` 的 ``cols = 1024``）。
TARGET_CELLS_PER_AXIS = 1024
#: 上游对外围网格尺寸的限制。
MAX_OUTSIDE_CELLS = 8192
#: ``TerrainUtils.BackDropWorldSizeScale = float3(4, 1, 4)``，配合 ``kDownScaledHeightmapScale = 4``。
BACKDROP_WORLD_SIZE_SCALE = 4
#: 逐行块采样，限制 4096×4096 外围网格的峰值内存。
_SAMPLE_BLOCK_ROWS = 256

#: 上游 ``CmmIssueCollector`` 使用的问题码。
ISSUE_TERRAIN_UNAVAILABLE = "TERRAIN_UNAVAILABLE"
ISSUE_TERRAIN_OUTSIDE_UNAVAILABLE = "TERRAIN_OUTSIDE_UNAVAILABLE"
ISSUE_TERRAIN_GRID_NON_SQUARE = "TERRAIN_GRID_NON_SQUARE"
ISSUE_WATER_UNAVAILABLE = "WATER_UNAVAILABLE"
#: 离线专有：水域无法读取时水深改用海平面覆盖近似。
ISSUE_WATER_DEPTH_APPROXIMATED = "WATER_DEPTH_APPROXIMATED"

_RECOVERABLE = (CS2OfflineError, ValueError, IndexError, ArithmeticError)


@dataclass(frozen=True)
class TerrainHeightData:
    """``Game.Simulation.TerrainHeightData`` 的离线等价物。

    ``scale`` 为 ``(x, y, z)``：X/Z 是每米纹素数，Y 是每 u16 单位的米数的倒数；
    ``offset`` 满足 ``ToHeightmapSpace(pos) = (pos + offset) × scale``、
    ``ToWorldSpace(h) = h / scale.y - offset.y``。
    """

    heights: np.ndarray
    backdrop: np.ndarray | None
    resolution: tuple[int, int]
    scale: tuple[np.float32, np.float32, np.float32]
    offset: tuple[np.float32, np.float32, np.float32]

    @property
    def has_backdrop(self) -> bool:
        return self.backdrop is not None and self.backdrop.size > 0

    @property
    def backdrop_resolution(self) -> tuple[int, int]:
        return (self.resolution[0] // DOWNSCALED_HEIGHTMAP_SCALE,
                self.resolution[1] // DOWNSCALED_HEIGHTMAP_SCALE)

    @property
    def source_cell(self) -> tuple[np.float32, np.float32]:
        """主图每个纹素覆盖的米数 ``(x, z)``，即上游的 ``1 / data.scale.xz``（float32）。"""
        scale_x, _, scale_z = self.scale
        return (np.float32(1) / scale_x if scale_x != 0 else np.float32(0),
                np.float32(1) / scale_z if scale_z != 0 else np.float32(0))

    @property
    def origin(self) -> tuple[np.float32, np.float32]:
        """上游 ``originXZ = -data.offset.xz``（float32）。"""
        return (-self.offset[0], -self.offset[2])


def height_data(segment: TerrainSegment) -> TerrainHeightData:
    """复刻 ``TerrainSystem.GetHeightData(true)``。

    ``resolution.y = 65536`` 使 ``scale.y = 65535 / max(1, heightScaleOffset.x)``；
    ``offset = -positionOffset - 0.5 / scale.xz``，其中 ``positionOffset = (playableOffset.x,
    heightScaleOffset.y, playableOffset.y)``。
    """
    res_x, res_z = segment.width, segment.height
    f32 = np.float32
    scale_x = f32(res_x) / f32(MAP_SIZE) if res_x else f32(0)
    scale_z = f32(res_z) / f32(MAP_SIZE) if res_z else f32(0)
    scale_y = f32(HEIGHT_RANGE_DENOMINATOR) / f32(max(1.0, float(segment.height_scale_offset.x)))
    half_x = f32(0.5) / scale_x if scale_x else f32(0)
    half_z = f32(0.5) / scale_z if scale_z else f32(0)
    offset = (f32(-segment.playable_offset.x) - half_x,
              f32(-segment.height_scale_offset.y),
              f32(-segment.playable_offset.y) - half_z)
    return TerrainHeightData(
        heights=segment.heightmap,
        backdrop=segment.backdrop_heightmap(),
        resolution=(res_x, res_z),
        scale=(scale_x, scale_y, scale_z),
        offset=offset,
    )


def _bilinear(grid: np.ndarray, hx: np.ndarray, hz: np.ndarray) -> np.ndarray:
    """``TerrainUtils.SampleHeightInternal`` 的核心：纹素中心双线性插值，索引两端钳位。

    ``hx`` 是各列的高度图横坐标，``hz`` 是各行的高度图纵坐标；返回 ``(len(hz), len(hx))``。
    ``math.lerp(a, b, t) = a + t × (b - a)``，全部按 float32 计算。
    """
    res_z, res_x = grid.shape
    xf = np.floor(hx)
    zf = np.floor(hz)
    x0 = np.clip(xf, 0, res_x - 1).astype(np.int32)
    x1 = np.clip(xf + 1, 0, res_x - 1).astype(np.int32)
    z0 = np.clip(zf, 0, res_z - 1).astype(np.int32)
    z1 = np.clip(zf + 1, 0, res_z - 1).astype(np.int32)
    tx = np.clip(hx - x0.astype(np.float32), 0, 1)
    tz = np.clip(hz - z0.astype(np.float32), 0, 1)
    rows0 = grid[z0]
    rows1 = grid[z1]
    h00 = rows0[:, x0].astype(np.float32)
    h01 = rows0[:, x1].astype(np.float32)
    h10 = rows1[:, x0].astype(np.float32)
    h11 = rows1[:, x1].astype(np.float32)
    a = h00 + tx[None, :] * (h01 - h00)
    b = h10 + tx[None, :] * (h11 - h10)
    return a + tz[:, None] * (b - a)


def sample_heights(data: TerrainHeightData, xs: np.ndarray, zs: np.ndarray) -> np.ndarray:
    """复刻 ``TerrainUtils.SampleHeight(ref data, float3(x, 0, z))``，返回 ``(len(zs), len(xs))`` 米。

    位置的高度图坐标四个邻域索引全部落在 ``[0, resolution-1]`` 内时用主图双线性插值；
    否则若有外围图，用 ``ToBackdropSpace`` 把世界坐标映射到外围图
    （``((pos + 4 × offset) × scale) / 16``），没有外围图时退回主图钳位插值。
    """
    xs = np.asarray(xs, dtype=np.float32)
    zs = np.asarray(zs, dtype=np.float32)
    scale_x, scale_y, scale_z = data.scale
    off_x, off_y, off_z = data.offset
    res_x, res_z = data.resolution
    f4 = np.float32(BACKDROP_WORLD_SIZE_SCALE)
    f16 = np.float32(BACKDROP_WORLD_SIZE_SCALE * DOWNSCALED_HEIGHTMAP_SCALE)

    hx = (xs + off_x) * scale_x
    fx = np.floor(hx)
    inside_x = (fx >= 0) & (fx + 1 <= res_x - 1)
    bx = ((xs + off_x * f4) * scale_x) / f16 if data.has_backdrop else None

    out = np.empty((len(zs), len(xs)), dtype=np.float32)
    for start in range(0, len(zs), _SAMPLE_BLOCK_ROWS):
        zr = zs[start:start + _SAMPLE_BLOCK_ROWS]
        hz = (zr + off_z) * scale_z
        fz = np.floor(hz)
        inside_z = (fz >= 0) & (fz + 1 <= res_z - 1)
        values = _bilinear(data.heights, hx, hz)
        if bx is not None:
            bz = ((zr + off_z * f4) * scale_z) / f16
            back_res_x, back_res_z = data.backdrop_resolution
            if back_res_x > 0 and back_res_z > 0:
                backdrop_values = _bilinear(data.backdrop, bx, bz)
                inside = inside_x[None, :] & inside_z[:, None]
                values = np.where(inside, values, backdrop_values)
        out[start:start + _SAMPLE_BLOCK_ROWS] = values
    np.divide(out, scale_y, out=out)
    np.subtract(out, off_y, out=out)
    return out


def resample_water_depth(depths: np.ndarray, w_cols: int, w_rows: int,
                         w_origin_x: float, w_origin_z: float, w_cell_x: float, w_cell_z: float,
                         rows: int, cols: int, origin_x: float, origin_z: float, cell: float) -> np.ndarray:
    """复刻 ``TerrainExport.ResampleWaterDepth``：取目标格覆盖的全部水面纹素的最大深度。

    与水面网格不相交的目标格保持 0；NaN/Inf/负值视为无效。上游以 ``best = 0`` 起始且只被
    正值抬升，因此把无效值当作 0 取最大值与之等价。
    """
    source = np.where(np.isfinite(depths), depths, 0.0).astype(np.float32)
    np.maximum(source, np.float32(0), out=source)
    output = np.zeros((rows, cols), dtype=np.float32)
    if rows <= 0 or cols <= 0 or w_cols <= 0 or w_rows <= 0:
        return output
    cell = np.float32(cell)
    x0 = np.float32(origin_x) + np.arange(cols, dtype=np.float32) * cell
    z0 = np.float32(origin_z) + np.arange(rows, dtype=np.float32) * cell
    x1 = x0 + cell
    z1 = z0 + cell
    w_max_x = w_origin_x + w_cols * w_cell_x
    w_max_z = w_origin_z + w_rows * w_cell_z
    col_ok = (x1 > w_origin_x) & (x0 < w_max_x)
    row_ok = (z1 > w_origin_z) & (z0 < w_max_z)
    j0 = np.maximum(0, np.floor((x0 - w_origin_x) / w_cell_x).astype(np.int64))
    j1 = np.minimum(w_cols, np.ceil((x1 - w_origin_x) / w_cell_x).astype(np.int64))
    i0 = np.maximum(0, np.floor((z0 - w_origin_z) / w_cell_z).astype(np.int64))
    i1 = np.minimum(w_rows, np.ceil((z1 - w_origin_z) / w_cell_z).astype(np.int64))
    # 上游对 i1 <= i0 的行取 i0 + 1；这样的行与水面网格不相交，已被 row_ok 排除。
    i1 = np.where(i1 <= i0, i0, i1)
    j1 = np.where(j1 <= j0, j0, j1)
    span_i = int((i1 - i0).max()) if rows else 0
    span_j = int((j1 - j0).max()) if cols else 0
    for di in range(span_i):
        ri = i0 + di
        row_take = row_ok & (ri < i1)
        if not row_take.any():
            continue
        ri = np.minimum(ri, w_rows - 1)
        for dj in range(span_j):
            cj = j0 + dj
            col_take = col_ok & (cj < j1)
            if not col_take.any():
                continue
            cj = np.minimum(cj, w_cols - 1)
            candidate = source[ri[:, None], cj[None, :]]
            take = row_take[:, None] & col_take[None, :]
            np.maximum(output, np.where(take, candidate, np.float32(0)), out=output)
    return output


def _num(value: float) -> float:
    """上游 ``Num()``：四位小数，非有限值记 0。"""
    value = float(value)
    if not math.isfinite(value):
        return 0.0
    return round(value, 4)


def _fmt(value: float) -> str:
    """上游 ``value.ToString("0.####")`` 的等价文本。"""
    value = _num(value)
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if value == 0 else text


def _grid_dict(values: np.ndarray, rows: int, cols: int, origin_x: float, origin_z: float, cell: float) -> dict:
    grid = Grid(rows=rows, cols=cols, origin=Vec2(origin_x, origin_z), cell=cell,
                _values=np.ascontiguousarray(values, dtype=np.float32), axis=GRID_AXIS)
    return grid.to_dict()


def _terrain_grid(segment: TerrainSegment, issues: IssueCollector, allow_outside: bool):
    """复刻 ``BuildTerrain`` 的高度部分；返回 ``(height, rows, cols, origin_x, origin_z, cell,
    source_subsampled, include_outside, data)``。"""
    data = height_data(segment)
    include_outside = (allow_outside and segment.has_backdrop and data.has_backdrop)
    if data.heights.size == 0:
        raise CorruptSaveData("TerrainHeightData 不可用")
    if allow_outside and not include_outside:
        issues.warn(ISSUE_TERRAIN_OUTSIDE_UNAVAILABLE, "外围地形数据不可用，已使用主体地形范围")

    src_cols, src_rows = data.resolution
    src_cell_x, src_cell_z = data.source_cell
    if src_cell_x <= 0 or src_cell_z <= 0 or src_cols <= 0 or src_rows <= 0:
        raise CorruptSaveData("TerrainHeightData 的 resolution/scale 非法，无法推源网格世界范围")
    span_x = src_cols * src_cell_x
    span_z = src_rows * src_cell_z
    origin_x, origin_z = data.origin

    cols = rows = TARGET_CELLS_PER_AXIS
    if include_outside:
        world_size = segment.world_size
        world_origin = segment.world_offset
        outside_cols = round(TARGET_CELLS_PER_AXIS * world_size.x / span_x)
        outside_rows = round(TARGET_CELLS_PER_AXIS * world_size.y / span_z)
        if (world_size.x <= 0 or world_size.y <= 0
                or not all(math.isfinite(value) for value in (world_size.x, world_size.y, world_origin.x, world_origin.y))
                or not 1 <= outside_cols <= MAX_OUTSIDE_CELLS
                or not 1 <= outside_rows <= MAX_OUTSIDE_CELLS):
            issues.warn(ISSUE_TERRAIN_OUTSIDE_UNAVAILABLE, "外围地形范围无法采样，已使用主体地形范围")
            include_outside = False
        else:
            cols, rows = int(outside_cols), int(outside_rows)
            span_x, span_z = world_size.x, world_size.y
            origin_x, origin_z = world_origin.x, world_origin.y

    cell_x = span_x / cols
    cell_z = span_z / rows
    cell = min(cell_x, cell_z)
    if not cell > 0:
        raise CorruptSaveData("目标格宽非正")
    if abs(cell_x - cell_z) > 0.01 * cell:
        issues.warn(ISSUE_TERRAIN_GRID_NON_SQUARE,
                    f"源网格X/Z世界跨度不一致（{_fmt(span_x)} vs {_fmt(span_z)} m），公共格宽取小者，另一方向覆盖会略短")

    columns = np.float32(origin_x) + (np.arange(cols, dtype=np.float32) + np.float32(0.5)) * np.float32(cell)
    lines = np.float32(origin_z) + (np.arange(rows, dtype=np.float32) + np.float32(0.5)) * np.float32(cell)
    height = sample_heights(data, columns, lines)
    return height, rows, cols, origin_x, origin_z, cell, src_cols, src_rows, include_outside, data


def _water_grid(save, issues: IssueCollector, height: np.ndarray, rows: int, cols: int,
                origin_x: float, origin_z: float, cell: float, include_outside: bool,
                segment: TerrainSegment) -> tuple[np.ndarray | None, float, WaterSegment | None, str]:
    """复刻 ``BuildTerrain`` 的水域部分；返回 ``(water_depth 或 None, sea_level, water 段, 失败原因)``。"""
    water_values = None
    sea_level = 0.0
    try:
        water = parse_water_segment(save)
        if water is None:
            raise CorruptSaveData(f"{WATER_SYSTEM} 不存在")
        if not math.isfinite(water.sea_level):
            raise CorruptSaveData("海平面高度不可用")
        sea_level = float(water.sea_level)
        depths = water.depths()
        w_cols, w_rows = water.width, water.height
        # BaseDataReader.GetSurfaceData：scale.xz = resolution.xz / kMapSize，故格宽 = kMapSize / 分辨率。
        w_cell_x = MAP_SIZE / w_cols if w_cols else 0.0
        w_cell_z = MAP_SIZE / w_rows if w_rows else 0.0
        if w_cols <= 0 or w_rows <= 0 or w_cell_x <= 0 or w_cell_z <= 0 or w_cols * w_rows != depths.size:
            raise CorruptSaveData("Water surface grid is invalid.")
        w_origin_x, w_origin_z = water.origin
        water_values = resample_water_depth(depths, w_cols, w_rows, w_origin_x, w_origin_z, w_cell_x, w_cell_z,
                                            rows, cols, origin_x, origin_z, cell)
        if include_outside:
            city_min = segment.playable_offset
            city_max = (city_min.x + segment.playable_area.x, city_min.y + segment.playable_area.y)
            xs = np.float32(origin_x) + (np.arange(cols, dtype=np.float32) + np.float32(0.5)) * np.float32(cell)
            zs = np.float32(origin_z) + (np.arange(rows, dtype=np.float32) + np.float32(0.5)) * np.float32(cell)
            outside = ((xs < city_min.x) | (xs >= city_max[0]))[None, :] | ((zs < city_min.y) | (zs >= city_max[1]))[:, None]
            sea_cover = np.maximum(np.float32(0), np.float32(sea_level) - height)
            water_values = np.where(outside, sea_cover, water_values).astype(np.float32)
        return water_values, sea_level, water, ""
    except UnsupportedSaveFormat:
        raise
    except _RECOVERABLE as error:
        return None, sea_level, None, f"{type(error).__name__}: {error}"


def build(save, catalog, names, options) -> DomainResult:
    """地形域入口：``payload`` 含 ``terrain`` 与 ``sea_level``。

    ``options["include_outside_terrain"]`` 对应模组设置 ``IncludeOutsideTerrain``（模组默认关闭；
    键缺省时同样按关闭处理）。地形不可读时按上游写 ``TERRAIN_UNAVAILABLE`` 并省略地形，
    海平面记 0；存档格式版本不受支持时抛 :class:`UnsupportedSaveFormat`。
    """
    issues = IssueCollector()
    allow_outside = bool(options.get("include_outside_terrain", False))
    try:
        segment = parse_terrain_segment(save)
        if segment is None:
            raise CorruptSaveData(f"{TERRAIN_SYSTEM} 不存在")
        height, rows, cols, origin_x, origin_z, cell, src_cols, src_rows, include_outside, data = _terrain_grid(
            segment, issues, allow_outside)
        water_values, sea_level, water, water_error = _water_grid(
            save, issues, height, rows, cols, origin_x, origin_z, cell, include_outside, segment)
    except UnsupportedSaveFormat:
        raise
    except _RECOVERABLE as error:
        issues.warn(ISSUE_TERRAIN_UNAVAILABLE, f"地形无法读取，已省略: {type(error).__name__}: {error}")
        return DomainResult(DOMAIN, {"sea_level": 0.0}, {}, issues)

    if water_values is None:
        issues.warn(ISSUE_WATER_UNAVAILABLE, f"水域无法读取: {water_error}")
        water_values = np.maximum(np.float32(0), np.float32(sea_level) - height).astype(np.float32)
        issues.warn(ISSUE_WATER_DEPTH_APPROXIMATED,
                    f"水深改用海平面覆盖近似 max(0, 海平面 - 高程)，海平面取 {_fmt(sea_level)} m；"
                    f"原因: {water_error}")

    source_subsampled = max(1, src_cols // cols, src_rows // rows)
    terrain: dict = {
        "rows": rows,
        "cols": cols,
        "origin": {"x": _num(origin_x), "z": _num(origin_z)},
        "cell": _num(cell),
        "source_subsampled": source_subsampled,
        "height": _grid_dict(height, rows, cols, origin_x, origin_z, cell),
        "water_depth": _grid_dict(water_values, rows, cols, origin_x, origin_z, cell),
    }

    counters: dict = {
        "terrain_cells": rows * cols,
        "terrain_rows": rows,
        "terrain_cols": cols,
        "terrain_cell_m": _num(cell),
        "terrain_source_subsampled": source_subsampled,
        "terrain_min_m": _num(float(height.min())),
        "terrain_max_m": _num(float(height.max())),
        "water_cells": int(np.count_nonzero(water_values > 0)),
        "water_max_depth_m": _num(float(water_values.max())),
    }
    extensions = {
        "terrain": {
            "source_resolution": [src_cols, src_rows],
            "source_cell_m": [_num(data.source_cell[0]), _num(data.source_cell[1])],
            "outside_terrain": include_outside,
            "backdrop_downsample": "box4" if include_outside else None,
            "height_scale_offset": [segment.height_scale_offset.x, segment.height_scale_offset.y],
            "playable_offset": [segment.playable_offset.x, segment.playable_offset.y],
            "playable_area": [segment.playable_area.x, segment.playable_area.y],
            "world_offset": [segment.world_offset.x, segment.world_offset.y],
            "world_size": [segment.world_size.x, segment.world_size.y],
            "sea_level_source": "WaterSystem.m_SeaLevel" if water is not None else "unavailable",
            "water_depth_source": "WaterSystem.WaterTexture" if water is not None else "sea-level-approximation",
            "water_resolution": [water.width, water.height] if water is not None else None,
        },
    }
    return DomainResult(DOMAIN, {"terrain": terrain, "sea_level": float(sea_level)}, counters, issues, extensions)


__all__ = [
    "DOMAIN",
    "GRID_AXIS",
    "ISSUE_TERRAIN_GRID_NON_SQUARE",
    "ISSUE_TERRAIN_OUTSIDE_UNAVAILABLE",
    "ISSUE_TERRAIN_UNAVAILABLE",
    "ISSUE_WATER_DEPTH_APPROXIMATED",
    "ISSUE_WATER_UNAVAILABLE",
    "MAX_OUTSIDE_CELLS",
    "TARGET_CELLS_PER_AXIS",
    "TerrainHeightData",
    "build",
    "height_data",
    "resample_water_depth",
    "sample_heights",
]
