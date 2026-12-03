"""道路多边形轮廓：移植 ``codemod/CS2/Systems/Cs2Geometry.cs`` 的 ``BuildRoadFootprint``。

模块分两层。

**纯几何移植**（:func:`build_road_footprint`、:func:`build_centerline` 及 :func:`azimuth`、
:func:`interpolate_roundabout`、:func:`interpolate`、:func:`trim`、:func:`is_continuous` 等）：
输入是与上游同结构的几何数据（:class:`Segment` / :class:`EdgeGeometry` / :class:`EdgeNodeGeometry` /
:class:`RoundaboutData`），逐行对照 C#。``MathUtils`` 的语义取自 ``Colossal.Mathematics.dll`` 的 IL：
``Length(Bezier4x3)`` 是 16 段折线长度，``Distance(Bezier4x3, float2, out t)`` 是 16 段折线最近点加 4 步细化，
``Distance(Line2, float2, out t)`` 是 ``select(0, saturate(dot(ab, ap) / dot(ab, ab)), denom != 0)``。
贝塞尔曲线用 ``(4, 3)`` 的 ``float64`` 数组表示（a、b、c、d 四个控制点）；``float3.Equals`` 以 ``float32``
精度逐分量精确比较（:func:`_equals`），与上游一致。

**存档重建**（:class:`RoadOutlineBuilder`）：``Game.Net.EdgeGeometry``、``StartNodeGeometry``、
``EndNodeGeometry``、``Roundabout``、``ConnectedEdge``、``Composition`` 在存档中都是空标签
（类型标志 1，不写数据块；IL 中没有 ``Serialize``），数据由游戏读档后用 ``Game.Net.GeometrySystem`` 与
``NetComponentsSystem`` 重建。离线导出器按下面的近似重建这些输入（记录见
``docs/maintenance/research/cs2-net-composition.md``）：

- ``ConnectedEdge``：由 ``Edge.m_Start/m_End`` 反查，精确。
- ``Roundabout``：标签存盘；``m_Radius`` 不存盘。上游的 ``innerRadius`` 优先取附着对象
  （``Attached.m_Parent`` + ``ObjectGeometryData``，均存盘）→ 精确；没有附着对象时用环形车道的
  外沿半径近似 ``m_Radius``。
- ``EdgeGeometry``：左右边界为中心线 ``Curve.m_Bezier`` 的偏移曲线，偏移量取最外侧车道的外沿
  （存档的车道曲线 + ``NetLaneData.m_Width``），没有稳定车道时取 ``width/2``；每侧拆成前后两段三次曲线，
  对应上游的 ``m_Start`` / ``m_End``。
- ``StartNodeGeometry`` / ``EndNodeGeometry``：普通节点的转角曲线取边界端点到节点位置的直线
  （游戏的 ``m_NodeOffset`` 不存盘，边界不做节点裁切）；环岛端按中心线进入环外圈的位置裁切，
  前段沿外圈展开、后段绕到远端点后转入内圈，内圈弧由移植代码按 ``innerRadius`` 生成。

渲染器用 ``footprint`` 画路面（``csmodernmap/road_geometry.py``、``preview_scene.py``）。
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Callable

import numpy as np

from .issues import IssueCollector
from .prefabs import PrefabCatalog
from .savegame import SaveGameData

Bezier = np.ndarray   # (4, 3) float64：a、b、c、d
Vec3 = np.ndarray     # (3,) float64

NODE_INTERPOLATION_THRESHOLD = 1.0
NODE_INTERPOLATION_GAP = 0.5
ROUNDABOUT_INTERPOLATION_THRESHOLD = 0.5
ROUNDABOUT_INTERPOLATION_GAP = 0.2
SEGMENT_INTERPOLATION_THRESHOLD = 1.0
SEGMENT_INTERPOLATION_GAP = 1.0

TWO_PI = 2.0 * math.pi


# ------------------------------------------------------------------ 数据结构 --

@dataclass(frozen=True)
class Segment:
    """``Game.Net.Segment``：``m_Left`` / ``m_Right`` 两条 Bezier4x3（``m_Length`` 未用）。"""

    left: Bezier
    right: Bezier


@dataclass(frozen=True)
class EdgeGeometry:
    """``Game.Net.EdgeGeometry``：靠起点节点的 ``m_Start`` 段与靠终点节点的 ``m_End`` 段。

    两段的曲线都沿边的方向（a 靠起点、d 靠终点）。
    """

    start: Segment
    end: Segment


@dataclass(frozen=True)
class EdgeNodeGeometry:
    """``Game.Net.EdgeNodeGeometry``：``StartNodeGeometry`` / ``EndNodeGeometry`` 的 ``m_Geometry``。

    ``left`` / ``right`` 是 ``m_Geometry.m_Left`` / ``m_Geometry.m_Right`` 两个 ``Segment``，
    各含 ``m_Left`` / ``m_Right`` 两条曲线；``middle`` 是 ``m_Geometry.m_Middle``。
    """

    left: Segment
    right: Segment
    middle: Bezier


@dataclass(frozen=True)
class RoundaboutData:
    """环岛节点中心与内圈半径（上游 ``Cs2Geometry.RoundaboutData``）。"""

    position: Vec3
    inner_radius: float


def _as_curve(value) -> Bezier:
    curve = np.array(value, dtype=np.float64, copy=True)
    if curve.shape != (4, 3):
        raise ValueError(f"Bezier4x3 需要 (4, 3)，得到 {curve.shape}")
    return curve


def _equals(a, b) -> bool:
    """``Unity.Mathematics.float3.Equals``：按 float32 逐分量精确相等（float64 相等是它的充分条件）。"""
    a = np.asarray(a)
    b = np.asarray(b)
    if a.shape == b.shape and np.array_equal(a, b):
        return True
    return bool(np.array_equal(a.astype(np.float32), b.astype(np.float32)))


def _xz(point) -> np.ndarray:
    return np.asarray(point, dtype=np.float64)[[0, 2]]


# ------------------------------------------------------------------ MathUtils --

def bezier_positions(curve: Bezier, ts) -> np.ndarray:
    """``MathUtils.Position(Bezier4x3, t)`` 的向量化形式，返回 ``(n, 3)``。"""
    ts = np.asarray(ts, dtype=np.float64)
    u = 1.0 - ts
    return ((u ** 3)[:, None] * curve[0] + 3.0 * (u ** 2 * ts)[:, None] * curve[1]
            + 3.0 * (u * ts ** 2)[:, None] * curve[2] + (ts ** 3)[:, None] * curve[3])


def bezier_position(curve: Bezier, t: float) -> Vec3:
    """``MathUtils.Position(Bezier4x3, t)``。"""
    a, b, c, d = curve
    u = 1.0 - t
    return (u ** 3) * a + 3.0 * (u ** 2) * t * b + 3.0 * u * (t ** 2) * c + (t ** 3) * d


def bezier_tangent(curve: Bezier, t: float) -> Vec3:
    """``MathUtils.Tangent(Bezier4x3, t)``。"""
    a, b, c, d = curve
    u = 1.0 - t
    return 3.0 * (u ** 2) * (b - a) + 6.0 * u * t * (c - b) + 3.0 * (t ** 2) * (d - c)


def bezier_tangents_xz(curve: Bezier, ts) -> np.ndarray:
    """``MathUtils.Tangent`` 的 XZ 分量向量化形式，返回 ``(n, 2)``。"""
    ts = np.asarray(ts, dtype=np.float64)
    u = 1.0 - ts
    tangents = ((3.0 * (u ** 2))[:, None] * (curve[1] - curve[0]) + (6.0 * u * ts)[:, None] * (curve[2] - curve[1])
                + (3.0 * ts ** 2)[:, None] * (curve[3] - curve[2]))
    return tangents[:, [0, 2]]


def bezier_length(curve: Bezier) -> float:
    """``MathUtils.Length(Bezier4x3)``：16 段折线长度。"""
    points = bezier_positions(curve, np.arange(17) / 16.0)
    return float(np.linalg.norm(np.diff(points, axis=0), axis=1).sum())


def line_distance(a_xz, b_xz, point_xz) -> tuple[float, float]:
    """``MathUtils.Distance(Line2, float2, out t)``，返回 ``(distance, t)``。

    ``t = select(0, saturate(dot(ab, ap) / dot(ab, ab)), denom != 0)``：退化线段（a == d）时 t 为 0，
    距离即到 a 的距离。
    """
    ab = np.asarray(b_xz, dtype=np.float64) - np.asarray(a_xz, dtype=np.float64)
    ap = np.asarray(point_xz, dtype=np.float64) - np.asarray(a_xz, dtype=np.float64)
    denominator = float(np.dot(ab, ab))
    if denominator != 0.0:
        t = min(1.0, max(0.0, float(np.dot(ab, ap)) / denominator))
    else:
        t = 0.0
    return float(np.linalg.norm(ab * t - ap)), t


def bezier_distance(curve: Bezier, point_xz) -> tuple[float, float]:
    """``MathUtils.Distance(Bezier4x3, float2, out t)``（参数范围 [0, 1]），返回 ``(distance, t)``。

    先在 16 段折线上取最近点，再做 4 步细化；细化时右侧线段是退化的 ``(pRight, pRight)``，
    因此 ``dRight >= dLeft`` 恒成立——与上游 IL 一致，照搬。
    """
    lo, hi = 0.0, 1.0
    best = float.fromhex("0x1.fffffep+127")   # float.MaxValue
    result = lo
    previous_t = lo
    previous = curve[0]
    for i in range(1, 17):
        t = lo + (hi - lo) * i / 16.0
        current = bezier_position(curve, t)
        distance, line_t = line_distance(_xz(previous), _xz(current), point_xz)
        if distance < best:
            best = distance
            result = previous_t + (t - previous_t) * line_t
            previous_t = t
            previous = current
    step = (hi - lo) * 0.03125
    for _ in range(4):
        p_left = bezier_position(curve, max(lo, result - step))
        current = bezier_position(curve, result)
        p_right = bezier_position(curve, min(hi, result + step))
        d_left, left_t = line_distance(_xz(p_right), _xz(p_left), point_xz)
        d_right, right_t = line_distance(_xz(p_right), _xz(p_right), point_xz)
        if d_left < d_right:
            result = max(lo, result - left_t * step)
            best = d_left
        else:
            result = min(hi, result + right_t * step)
            best = d_right
        step *= 0.5
    return best, result


def invert(curve: Bezier) -> Bezier:
    """``MathUtils.Invert(Bezier4x3)``。"""
    return np.array(curve[::-1], dtype=np.float64, copy=True)


def is_straight_line(curve: Bezier, threshold: float) -> bool:
    """``Cs2Geometry.IsStraightLine``：控制点 b、c 到弦 a-d 的 XZ 距离都不超过阈值。"""
    a_xz, d_xz = _xz(curve[0]), _xz(curve[3])
    return (line_distance(a_xz, d_xz, _xz(curve[1]))[0] <= threshold
            and line_distance(a_xz, d_xz, _xz(curve[2]))[0] <= threshold)


# ------------------------------------------------------------------ Cs2Geometry --

def add_distinct(points: list[Vec3], point) -> None:
    """``Cs2Geometry.AddDistinct``：与最后一点不同才追加。"""
    if not points or not _equals(points[-1], point):
        points.append(np.asarray(point, dtype=np.float64))


def interpolate_into(curve: Bezier, points: list[Vec3], threshold: float, gap: float,
                     include_last: bool) -> None:
    """``Cs2Geometry.Interpolate``：直线只取端点，否则按 ``Length / gap`` 的段数等参数采样。"""
    if is_straight_line(curve, threshold):
        add_distinct(points, curve[0])
        if include_last:
            add_distinct(points, curve[3])
        return
    sections = int(math.ceil(bezier_length(curve) / gap))
    # i = 0 … sections+1 共 sections+2 个采样；不含末点时停在 i = sections。
    count = sections + 2 if include_last else sections + 1
    for position in bezier_positions(curve, np.arange(count) / (sections + 1)):
        add_distinct(points, position)


def interpolate(curve: Bezier, threshold: float, gap: float, include_last: bool) -> list[Vec3]:
    points: list[Vec3] = []
    interpolate_into(curve, points, threshold, gap, include_last)
    return points


def is_continuous(first: Bezier, second: Bezier, second_t: bool) -> tuple[bool, float]:
    """``Cs2Geometry.IsContinuous``：判断两条曲线首尾相接的位置并返回相接参数。"""
    if second_t:
        distance_a, t_a = bezier_distance(second, _xz(first[0]))
        distance_d, t_d = bezier_distance(second, _xz(first[3]))
        continuous = distance_a > distance_d
        return continuous, (t_d if continuous else t_a)
    first_distance_a, first_ta = bezier_distance(first, _xz(second[0]))
    first_distance_d, first_td = bezier_distance(first, _xz(second[3]))
    continuous = first_distance_d > first_distance_a
    return continuous, (first_ta if continuous else first_td)


def trim(curve: Bezier, t0: float, t1: float) -> Bezier:
    """``Cs2Geometry.Trim``：取曲线 ``[t0, t1]`` 子段的控制点。"""
    u0 = 1.0 - t0
    u1 = 1.0 - t1
    a, b, c, d = curve
    q1 = (u0 ** 3) * a + 3.0 * t0 * (u0 ** 2) * b + 3.0 * (t0 ** 2) * u0 * c + (t0 ** 3) * d
    q2 = (u0 ** 2) * u1 * a + (2.0 * t0 * u0 * u1 + t1 * (u0 ** 2)) * b \
        + (2.0 * t0 * t1 * u0 + (t0 ** 2) * u1) * c + (t0 ** 2) * t1 * d
    q3 = u0 * (u1 ** 2) * a + (2.0 * t1 * u0 * u1 + t0 * (u1 ** 2)) * b \
        + (2.0 * t0 * t1 * u1 + (t1 ** 2) * u0) * c + t0 * (t1 ** 2) * d
    q4 = (u1 ** 3) * a + 3.0 * t1 * (u1 ** 2) * b + 3.0 * (t1 ** 2) * u1 * c + (t1 ** 3) * d
    return np.array([q1, q2, q3, q4], dtype=np.float64)


def azimuth(from_xz, to_xz) -> float:
    """``Cs2Geometry.Azimuth``：从 +z 起向 +x 计量的方位角，范围 [0, 2π)。"""
    vector = np.asarray(to_xz, dtype=np.float64) - np.asarray(from_xz, dtype=np.float64)
    length = math.sqrt(float(vector[0]) * float(vector[0]) + float(vector[1]) * float(vector[1]))
    if length <= 0.0:
        return 0.0
    angle = math.asin(float(vector[0]) / length)
    if float(vector[1]) < 0.0:
        return math.pi - angle
    return angle if float(vector[0]) >= 0.0 else TWO_PI + angle


def interpolate_roundabout(center: Vec3, radius: float, from_azimuth: float, to_azimuth: float,
                           threshold: float, points: list[Vec3]) -> None:
    """``Cs2Geometry.InterpolateRoundabout``：沿内圈从 ``from_azimuth`` 向方位角递减方向画到 ``to_azimuth``。

    ``maximumAngle > 60`` 的上限把弧度与角度混用，实际上永不触发（asin ≤ π/2 → 上界 2π < 60），照搬。
    """
    if radius <= 0.0:
        return
    if from_azimuth < to_azimuth:
        from_azimuth += TWO_PI
    maximum_angle = 4.0 * math.asin(math.sqrt(threshold / 2.0 / radius))
    if maximum_angle > 60.0:
        maximum_angle = 60.0
    count = int(math.ceil((from_azimuth - to_azimuth) / maximum_angle)) + 1
    step = (from_azimuth - to_azimuth) / max(count - 1, 1)
    for i in range(count):
        angle = from_azimuth - step * i
        add_distinct(points, (center[0] + math.sin(angle) * radius,
                              center[1],
                              center[2] + math.cos(angle) * radius))


def start_trim(line_a: Vec3, line_b: Vec3, length: float) -> Vec3:
    """``Cs2Geometry.StartTrim``：从 ``line_a`` 起沿 a→b 方向截取 ``length``（``Line3.Segment`` 的 b）。"""
    direction = np.asarray(line_b, dtype=np.float64) - np.asarray(line_a, dtype=np.float64)
    norm = float(np.linalg.norm(direction))
    return np.asarray(line_a, dtype=np.float64) + direction / norm * length


def build_start_connection(node_position: Vec3, boundary_point: Vec3, boundary_tangent: Vec3) -> Bezier:
    """``Cs2Geometry.BuildStartConnection``：节点位置 → 主曲线起点的连接曲线。"""
    span = float(np.linalg.norm(np.asarray(node_position, dtype=np.float64)
                                - np.asarray(boundary_point, dtype=np.float64)))
    handle = start_trim(boundary_point, boundary_tangent, -span * 0.33)
    # 进入侧控制点必须落在主曲线起点之后：正的裁切量会越过边界使连接折叠（上游注释）。
    return np.array([node_position, node_position, handle, boundary_point], dtype=np.float64)


def build_end_connection(boundary_point: Vec3, boundary_tangent: Vec3, node_position: Vec3) -> Bezier:
    """``Cs2Geometry.BuildEndConnection``：主曲线终点 → 节点位置的连接曲线。"""
    span = float(np.linalg.norm(np.asarray(boundary_point, dtype=np.float64)
                                - np.asarray(node_position, dtype=np.float64)))
    handle = start_trim(boundary_point, boundary_tangent, -span * 0.33)
    # boundary_tangent 是主曲线的前一个控制点：向远离它的方向延伸以继续 toward 终点节点（上游注释）。
    return np.array([boundary_point, handle, node_position, node_position], dtype=np.float64)


def build_centerline(curve: Bezier, start_geometry: EdgeNodeGeometry | None, end_geometry: EdgeNodeGeometry | None,
                     start_node_position: Vec3 | None, end_node_position: Vec3 | None) -> list[Vec3]:
    """``Cs2Geometry.BuildCenterline``：裁切后的中心线连接到节点，交由渲染端处理宽度过渡。

    任一几何缺失（``None``）时直接采样主曲线，与上游的组件缺失分支一致。
    """
    curve = _as_curve(curve)
    points: list[Vec3] = []
    if (start_geometry is None or end_geometry is None
            or start_node_position is None or end_node_position is None):
        interpolate_into(curve, points, 1.0, 1.0, True)
        return points
    start_curve = start_geometry.middle
    end_curve = end_geometry.middle
    include_start = bezier_length(start_curve) > 0.0
    include_end = bezier_length(end_curve) > 0.0

    _, start_t = is_continuous(start_curve, curve, True)
    _, end_t = is_continuous(curve, end_curve, False)
    trimmed_main = trim(curve, start_t if include_start else 0.0, end_t if include_end else 1.0)

    if include_start:
        interpolate_into(build_start_connection(start_node_position, trimmed_main[0], trimmed_main[1]),
                         points, NODE_INTERPOLATION_THRESHOLD, NODE_INTERPOLATION_GAP, False)
    interpolate_into(trimmed_main, points, 1.0, 1.0, not include_end)
    if include_end:
        interpolate_into(build_end_connection(trimmed_main[3], trimmed_main[2], end_node_position),
                         points, NODE_INTERPOLATION_THRESHOLD, NODE_INTERPOLATION_GAP, True)
    return points


def build_road_footprint(edge_geometry: EdgeGeometry | None, start_geometry: EdgeNodeGeometry | None,
                         end_geometry: EdgeNodeGeometry | None, start_node_position: Vec3 | None,
                         end_node_position: Vec3 | None, start_roundabout: RoundaboutData | None,
                         end_roundabout: RoundaboutData | None, start_terminus: bool, end_terminus: bool,
                         width: float) -> list[Vec3]:
    """``Cs2Geometry.BuildRoadFootprint``：围绕一条边闭合的道路轮廓（float3 点列，首尾相同）。

    参数为 ``None`` 表示上游 ``HasComponent`` 前置条件不满足（``width <= 0`` 同样返回空表）。
    多边形顺序：终点侧左边界 → 终点节点 → 终点侧右边界（反向）→ 起点侧右边界（反向）→ 起点节点
    → 起点侧左边界 → 闭合。环岛节点不经过节点中心，而是沿内圈画弧。
    """
    points: list[Vec3] = []
    if (width <= 0.0 or edge_geometry is None or start_geometry is None or end_geometry is None
            or start_node_position is None or end_node_position is None):
        return points

    scaler = 1.0 if width > 8.0 else width / 8.0
    node_gap = NODE_INTERPOLATION_GAP * scaler
    node_threshold = NODE_INTERPOLATION_THRESHOLD * scaler
    roundabout_gap = ROUNDABOUT_INTERPOLATION_GAP * scaler
    roundabout_threshold = ROUNDABOUT_INTERPOLATION_THRESHOLD * scaler
    segment_gap = SEGMENT_INTERPOLATION_GAP * scaler
    segment_threshold = SEGMENT_INTERPOLATION_THRESHOLD * scaler

    main_left_end = edge_geometry.end.left
    main_left_start = edge_geometry.start.left
    main_right_end = invert(edge_geometry.end.right)
    main_right_start = invert(edge_geometry.start.right)

    if end_roundabout is not None:
        left_front = end_geometry.left.left
        left_rear = end_geometry.right.left
        right_front = invert(end_geometry.left.right)
        right_rear = invert(end_geometry.right.right)
        left_continuous = _equals(main_left_end[3], left_front[0])
        right_continuous = _equals(main_right_end[0], right_front[3])

        interpolate_into(main_left_end, points, segment_threshold, segment_gap, not left_continuous)
        interpolate_into(left_front, points, roundabout_threshold, roundabout_gap, False)
        interpolate_into(left_rear, points, roundabout_threshold, roundabout_gap, not end_terminus)
        if not end_terminus:
            interpolate_roundabout(end_roundabout.position, end_roundabout.inner_radius,
                                   azimuth(_xz(end_roundabout.position), _xz(left_rear[3])),
                                   azimuth(_xz(end_roundabout.position), _xz(right_rear[0])),
                                   roundabout_gap, points)
        interpolate_into(right_rear, points, roundabout_threshold, roundabout_gap, False)
        interpolate_into(right_front, points, roundabout_threshold, roundabout_gap, not right_continuous)
        interpolate_into(main_right_end, points, segment_threshold, segment_gap, False)
    else:
        left = end_geometry.left.left
        right = invert(end_geometry.right.right)
        left_continuous = _equals(main_left_end[3], left[0])
        right_continuous = _equals(main_right_end[0], right[3])

        interpolate_into(main_left_end, points, segment_threshold, segment_gap, not left_continuous)
        interpolate_into(left, points, node_threshold, node_gap, True)
        if not end_terminus:
            add_distinct(points, end_node_position)
        interpolate_into(right, points, node_threshold, node_gap, not right_continuous)
        interpolate_into(main_right_end, points, segment_threshold, segment_gap, False)

    if start_roundabout is not None:
        left_front = invert(start_geometry.left.right)
        left_rear = invert(start_geometry.right.right)
        right_front = start_geometry.left.left
        right_rear = start_geometry.right.left
        left_continuous = _equals(main_left_start[0], left_front[3])
        right_continuous = _equals(main_right_start[3], right_front[0])

        interpolate_into(main_right_start, points, segment_threshold, segment_gap, not right_continuous)
        interpolate_into(right_front, points, roundabout_threshold, roundabout_gap, False)
        interpolate_into(right_rear, points, roundabout_threshold, roundabout_gap, not start_terminus)
        if not start_terminus:
            interpolate_roundabout(start_roundabout.position, start_roundabout.inner_radius,
                                   azimuth(_xz(start_roundabout.position), _xz(right_rear[3])),
                                   azimuth(_xz(start_roundabout.position), _xz(left_rear[0])),
                                   roundabout_gap, points)
        interpolate_into(left_rear, points, roundabout_threshold, roundabout_gap, False)
        interpolate_into(left_front, points, roundabout_threshold, roundabout_gap, not left_continuous)
        interpolate_into(main_left_start, points, segment_threshold, segment_gap, False)
    else:
        left = invert(start_geometry.right.right)
        right = start_geometry.left.left
        left_continuous = _equals(main_left_start[0], left[3])
        right_continuous = _equals(main_right_start[3], right[0])

        interpolate_into(main_right_start, points, segment_threshold, segment_gap, not right_continuous)
        interpolate_into(right, points, node_threshold, node_gap, True)
        if not start_terminus:
            add_distinct(points, start_node_position)
        interpolate_into(left, points, node_threshold, node_gap, not left_continuous)
        interpolate_into(main_left_start, points, segment_threshold, segment_gap, False)

    if points:
        add_distinct(points, points[0])
    return points


# ------------------------------------------------------------------ 存档重建 --

#: 记录布局（IL：各类型 ``Serialize(IWriter)`` 的 Write 顺序）。
ATTACHED = np.dtype([("m_Parent", "<i4"), ("m_CurvePosition", "<f4")])             # Game.Objects.Attached，8 B
NET_OBJECT_DATA = np.dtype([("m_General", "<u4"), ("m_Left", "<u4"), ("m_Right", "<u4")])  # 12 B
OBJECT_GEOMETRY_DATA = np.dtype([                                                     # Game.Prefabs.ObjectGeometryData，72 B
    ("m_Bounds", "<f4", (6,)), ("m_Size", "<f4", (3,)), ("m_Pivot", "<f4", (3,)),
    ("m_LegSize", "<f4", (3,)), ("m_LegOffset", "<f4", (2,)), ("m_Flags", "<u4"),
])
NET_LANE_DATA = np.dtype([("m_PathfindPrefab", "<i4"), ("m_Flags", "<u4"), ("m_Width", "<f4")])  # 12 B
NET_GEOMETRY_DATA = np.dtype(                                                         # Game.Prefabs.NetGeometryData，68 B
    [(name, "<f4") for name in ("dh_min", "dh_max", "eh_min", "eh_max", "dsh_min", "dsh_max",
                                "el_min", "el_max")]
    + [("merge_layers", "<u4"), ("intersect_layers", "<u4"), ("flags", "<u4")]
    + [(name, "<f4") for name in ("default_width", "elevated_width", "min_node_offset",
                                  "elevation_limit", "max_slope", "hanging")]
)
NODE = np.dtype([("pos", "<f4", 3), ("rot", "<f4", 4)])
EDGE = np.dtype([("start", "<i4"), ("end", "<i4")])
CURVE = np.dtype([("pts", "<f4", (4, 3))])
PREFAB_REF = "<i4"

#: 枚举常量（IL 常量表）。
GENERAL_ROUNDABOUT = 0x40        # Game.Prefabs.CompositionFlags.General.Roundabout
GEOMETRY_CIRCULAR = 0x1          # Game.Objects.GeometryFlags.Circular
GEOMETRY_CIRCULAR_LEG = 0x100    # Game.Objects.GeometryFlags.CircularLeg

C_NODE = "Game.Net.Node"
C_EDGE = "Game.Net.Edge"
C_CURVE = "Game.Net.Curve"
C_EDGE_GEOMETRY = "Game.Net.EdgeGeometry"
C_START_NODE_GEOMETRY = "Game.Net.StartNodeGeometry"
C_END_NODE_GEOMETRY = "Game.Net.EndNodeGeometry"
C_ROUNDABOUT = "Game.Net.Roundabout"
C_CONNECTED_EDGE = "Game.Net.ConnectedEdge"
C_COMPOSITION = "Game.Net.Composition"
C_ROAD = "Game.Net.Road"
C_TRAM_TRACK = "Game.Net.TramTrack"
C_TRAIN_TRACK = "Game.Net.TrainTrack"
C_SUBWAY_TRACK = "Game.Net.SubwayTrack"
C_PREFAB_REF = "Game.Prefabs.PrefabRef"
C_ATTACHED = "Game.Objects.Attached"
P_NET_OBJECT_DATA = "Game.Prefabs.NetObjectData"
P_OBJECT_GEOMETRY_DATA = "Game.Prefabs.ObjectGeometryData"
P_NET_LANE_DATA = "Game.Prefabs.NetLaneData"
P_NET_GEOMETRY_DATA = "Game.Prefabs.NetGeometryData"
P_PATHWAY_DATA = "Game.Prefabs.PathwayData"
P_TAXIWAY_DATA = "Game.Prefabs.TaxiwayData"
P_ROAD_DATA = "Game.Prefabs.RoadData"

#: 车道横向位置在边上允许的抖动；超过视为匝道/变宽车道，不参与边界偏移。
_LANE_STABILITY = 0.25


@dataclass(frozen=True)
class _EdgeRecord:
    entity: int
    start: int
    end: int
    curve: Bezier
    prefab_id: int | None
    components: frozenset[int]


@dataclass(frozen=True)
class RoundaboutNode:
    """重建的环岛节点：中心、内圈半径（上游 ``innerRadius``）、环外沿半径与半径来源。"""

    position: Vec3
    inner_radius: float
    outer_radius: float
    radius_source: str


def _left_normal_xz(tangent_xz) -> np.ndarray:
    """XZ 平面上方向 ``t`` 的左侧法线（Unity 左手系：朝 +z 时左侧为 −x）。"""
    tangent = np.asarray(tangent_xz, dtype=np.float64)
    norm = float(np.linalg.norm(tangent))
    if norm < 1e-12:
        return np.zeros(2)
    return np.array([-tangent[1] / norm, tangent[0] / norm])


def _cubic_line(a, b) -> Bezier:
    """直线段的三次退化表示（控制点在三分之一处）。"""
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    return np.array([a, a + (b - a) / 3.0, b - (b - a) / 3.0, b], dtype=np.float64)


def _circle_unit(angle: float) -> np.ndarray:
    """``InterpolateRoundabout`` 的圆参数化：``(sin θ, cos θ)``。"""
    return np.array([math.sin(angle), math.cos(angle)])


def _azimuth_toward(far_azimuth: float, begin_azimuth: float) -> float:
    """把 ``begin_azimuth`` 展开到与 ``far_azimuth`` 相差不超过 π 的位置（可超出 [0, 2π)）。"""
    delta = (far_azimuth - begin_azimuth) % TWO_PI
    if delta <= math.pi:
        return far_azimuth - delta
    return far_azimuth + (TWO_PI - delta)


def _arc_cubic(center_xz: np.ndarray, radius: float, a0: float, a1: float, y0: float, y1: float) -> Bezier:
    """圆弧 ``[a0, a1]`` 的三次逼近，端点切向为圆的切线，高度线性插值；方位角递减时取反生成。"""
    if a1 < a0:
        return invert(_arc_cubic(center_xz, radius, a1, a0, y1, y0))
    p0 = center_xz + radius * _circle_unit(a0)
    p3 = center_xz + radius * _circle_unit(a1)
    k = 4.0 / 3.0 * math.tan((a1 - a0) / 4.0)
    p1 = p0 + k * radius * np.array([math.cos(a0), -math.sin(a0)])
    p2 = p3 - k * radius * np.array([math.cos(a1), -math.sin(a1)])
    return np.array([[p0[0], y0, p0[1]],
                     [p1[0], y0 + (y1 - y0) / 3.0, p1[1]],
                     [p2[0], y0 + 2.0 * (y1 - y0) / 3.0, p2[1]],
                     [p3[0], y1, p3[1]]], dtype=np.float64)


def _fit_cubic(samples: np.ndarray) -> Bezier:
    """固定首尾、按累计弦长参数化的最小二乘三次贝塞尔拟合；``samples`` 为 ``(n, 3)``。"""
    chords = np.linalg.norm(np.diff(samples, axis=0), axis=1)
    parameters = np.concatenate([[0.0], np.cumsum(chords)])
    if parameters[-1] > 0.0:
        parameters /= parameters[-1]
    else:
        parameters = np.linspace(0.0, 1.0, len(samples))
    u = 1.0 - parameters
    design = np.column_stack([3.0 * u ** 2 * parameters, 3.0 * u * parameters ** 2])
    residual = samples - (u ** 3)[:, None] * samples[0] - (parameters ** 3)[:, None] * samples[-1]
    try:
        controls, *_ = np.linalg.lstsq(design, residual, rcond=None)
    except np.linalg.LinAlgError:
        controls = np.array([(samples[0] * 2.0 + samples[-1]) / 3.0, (samples[0] + samples[-1] * 2.0) / 3.0])
    return np.array([samples[0], controls[0], controls[1], samples[-1]], dtype=np.float64)


def _ring_turn_cubic(center_xz: np.ndarray, radius: float, a_begin: float, a_end: float,
                     inner_point: np.ndarray, y: float) -> Bezier:
    """沿外圈从 ``a_begin`` 走到 ``a_end`` 再沿半径转入 ``inner_point`` 的路径，拟合成一条三次曲线。"""
    arc = _arc_cubic(center_xz, radius, a_begin, a_end, y, y)
    samples = bezier_positions(arc, np.linspace(0.0, 1.0, 13))
    outer = samples[-1]
    inner = np.array([inner_point[0], y, inner_point[1]])
    radial = np.linspace(0.0, 1.0, 4)[1:, None] * (inner - outer) + outer
    return _fit_cubic(np.vstack([samples, radial]))


def _offset_sub_curve(curve: Bezier, t0: float, t1: float, offset: float) -> Bezier:
    """把 ``curve`` 的 ``[t0, t1]`` 子段向左侧偏移 ``offset``（负值向右）。

    控制点按对应参数处的切向左法线偏移；近似游戏 ``OffsetCurveLeftSmooth`` 的偏移曲线。
    """
    sub = trim(curve, t0, t1)
    chord_normal = _left_normal_xz(_xz(sub[3]) - _xz(sub[0]))
    out = np.empty((4, 3))
    for index, share in enumerate((0.0, 1.0 / 3.0, 2.0 / 3.0, 1.0)):
        tangent = bezier_tangent(curve, t0 + (t1 - t0) * share)
        normal = _left_normal_xz(np.array([tangent[0], tangent[2]]))
        if not normal.any():
            normal = chord_normal
        out[index] = sub[index] + offset * np.array([normal[0], 0.0, normal[1]])
    return out


def _circle_entry(curve: Bezier, center_xz: np.ndarray, radius: float, at_start: bool) -> float | None:
    """中心线进入（``at_start``）或离开半径 ``radius`` 圆的参数；整条曲线在圆内时返回 ``None``。"""
    ts = np.linspace(0.0, 1.0, 129)
    distances = np.linalg.norm(bezier_positions(curve, ts)[:, [0, 2]] - center_xz, axis=1)
    inside = distances < radius
    if at_start:
        if not inside[0]:
            return 0.0
        leaving = np.flatnonzero(inside[:-1] & ~inside[1:])
        if not len(leaving):
            return None
        i = int(leaving[0])
    else:
        if not inside[-1]:
            return 1.0
        entering = np.flatnonzero(~inside[:-1] & inside[1:])
        if not len(entering):
            return None
        i = int(entering[-1])
    lo, hi = float(ts[i]), float(ts[i + 1])
    for _ in range(40):
        mid = (lo + hi) / 2.0
        if (float(np.linalg.norm(_xz(bezier_position(curve, mid)) - center_xz)) < radius) == bool(inside[i]):
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


def _circle_radius_around(curve: Bezier, center_xz: np.ndarray) -> float | None:
    """曲线若落在以 ``center_xz`` 为圆心的圆上，返回半径；否则 ``None``。

    代数圆拟合（Kasa）：``x² + z² + a·x + b·z + c = 0``；要求拟合圆心与给定圆心偏差 ≤ 0.3 m、
    径向残差 ≤ 0.1 m。环形车道被每条进入边切成 90°～180° 的弧，三次逼近的中点可能偏离圆 ~3% 半径，
    所以不用"端点/中点等距"的判据。
    """
    points = bezier_positions(curve, np.linspace(0.0, 1.0, 9))[:, [0, 2]]
    design = np.column_stack([points[:, 0], points[:, 1], np.ones(len(points))])
    target = -(points ** 2).sum(axis=1)
    try:
        solution, *_ = np.linalg.lstsq(design, target, rcond=None)
    except np.linalg.LinAlgError:
        return None
    a, b, c = (float(value) for value in solution)
    fit_center = np.array([-a / 2.0, -b / 2.0])
    squared = float(np.dot(fit_center, fit_center)) - c
    if squared <= 0.0 or float(np.linalg.norm(fit_center - center_xz)) > 0.3:
        return None
    radius = math.sqrt(squared)
    residuals = np.abs(np.linalg.norm(points - fit_center, axis=1) - radius)
    if float(residuals.max()) > 0.1:
        return None
    return float(np.linalg.norm(points - center_xz, axis=1).mean())


class RoadOutlineBuilder:
    """从存档重建 ``BuildRoadFootprint`` 所需的几何并生成道路轮廓。

    ``edge_width(entity) -> float | None`` 给出各边在游戏中的组合宽度（上游 ``GetRoundaboutData`` 用它
    计算 ``m_Radius - width`` 回退）；``None`` 时取网络 Prefab 的 ``m_DefaultWidth``。
    """

    def __init__(self, save: SaveGameData, catalog: PrefabCatalog, *, lanes=None,
                 edge_width: Callable[[int], float | None] | None = None,
                 issues: IssueCollector | None = None) -> None:
        self.save = save
        self.catalog = catalog
        self.lanes = lanes
        self._edge_width = edge_width
        self.issues = issues if issues is not None else IssueCollector()
        self.counters: Counter = Counter()
        self._index = {name: (save.component_index(name) if save.has_component(name) else None)
                       for name in (C_NODE, C_EDGE, C_CURVE, C_EDGE_GEOMETRY, C_START_NODE_GEOMETRY,
                                    C_END_NODE_GEOMETRY, C_ROUNDABOUT, C_CONNECTED_EDGE, C_COMPOSITION,
                                    C_ROAD, C_TRAM_TRACK, C_TRAIN_TRACK, C_SUBWAY_TRACK)}
        self._node_pos: dict[int, Vec3] = {}
        self._node_components: dict[int, frozenset[int]] = {}
        self._edges: dict[int, _EdgeRecord] = {}
        self._connected: defaultdict[int, list[int]] = defaultdict(list)
        self._roundabout_nodes: set[int] = set()
        self._attached_radius: dict[int, float] = {}
        self._lane_width: dict[int, float] = {}
        self._prefab_kind: dict[int, str] = {}
        self._geometry_cache: dict[tuple[int, float, float], EdgeGeometry] = {}
        self._node_cache: dict[tuple[int, int], EdgeNodeGeometry] = {}
        self._roundabout_cache: dict[int, RoundaboutNode | None] = {}
        self._extent_cache: dict[int, tuple[float, float]] = {}
        self._load_nodes()
        self._load_edges()
        self._load_attached_radii()
        self._load_lane_widths()

    # -- 加载 ------------------------------------------------------------

    def _has(self, components: frozenset[int], name: str) -> bool:
        index = self._index.get(name)
        return index is not None and index in components

    def _load_nodes(self) -> None:
        save, index = self.save, self._index
        if index[C_NODE] is None:
            return
        for archetype in save.archetypes_with(C_NODE):
            arch = save.archetypes[archetype]
            block = save.archetype_block(archetype, C_NODE)
            if block is None or not block.decoded or block.record_size != NODE.itemsize:
                self.counters["skipped_nodes_undecoded"] += arch.entity_count
                continue
            positions = block.records(NODE)["pos"]
            components = frozenset(arch.serializers)
            roundabout = self._has(components, C_ROUNDABOUT)
            for row in range(arch.entity_count):
                entity = arch.entity_start + row
                self._node_pos[entity] = positions[row].astype(np.float64)
                self._node_components[entity] = components
                if roundabout:
                    self._roundabout_nodes.add(entity)

    def _load_edges(self) -> None:
        save, index = self.save, self._index
        if index[C_EDGE] is None or index[C_CURVE] is None:
            return
        for archetype in save.archetypes_with(C_EDGE, C_CURVE):
            arch = save.archetypes[archetype]
            edge_block = save.archetype_block(archetype, C_EDGE)
            curve_block = save.archetype_block(archetype, C_CURVE)
            if (edge_block is None or not edge_block.decoded or edge_block.record_size != EDGE.itemsize
                    or curve_block is None or not curve_block.decoded
                    or curve_block.record_size != CURVE.itemsize):
                self.counters["skipped_edges_undecoded"] += arch.entity_count
                continue
            edge_rows = edge_block.records(EDGE)
            curves = curve_block.records(CURVE)["pts"]
            ref_block = save.archetype_block(archetype, C_PREFAB_REF) if save.has_component(C_PREFAB_REF) else None
            refs = (ref_block.records(PREFAB_REF)
                    if ref_block is not None and ref_block.decoded and ref_block.record_size == 4 else None)
            components = frozenset(arch.serializers)
            for row in range(arch.entity_count):
                entity = arch.entity_start + row
                start, end = int(edge_rows[row]["start"]), int(edge_rows[row]["end"])
                prefab_id = self.catalog.prefab_id_of(int(refs[row])) if refs is not None else None
                self._edges[entity] = _EdgeRecord(entity, start, end, curves[row].astype(np.float64),
                                                  prefab_id, components)
                self._connected[start].append(entity)
                self._connected[end].append(entity)

    def _load_attached_radii(self) -> None:
        """复刻 ``BuildRoadGeometryContext``：附着到节点的圆形环岛对象 → 内圈半径。"""
        save = self.save
        if not (save.has_component(C_ATTACHED) and save.has_component(C_PREFAB_REF)):
            return
        for archetype in save.archetypes_with(C_ATTACHED, C_PREFAB_REF):
            arch = save.archetypes[archetype]
            attached_block = save.archetype_block(archetype, C_ATTACHED)
            ref_block = save.archetype_block(archetype, C_PREFAB_REF)
            if (attached_block is None or not attached_block.decoded
                    or attached_block.record_size != ATTACHED.itemsize
                    or ref_block is None or not ref_block.decoded or ref_block.record_size != 4):
                continue
            parents = attached_block.records(ATTACHED)["m_Parent"]
            refs = ref_block.records(PREFAB_REF)
            for row in range(arch.entity_count):
                parent = int(parents[row])
                if parent < 0:
                    continue
                prefab_id = self.catalog.prefab_id_of(int(refs[row]))
                if prefab_id is None:
                    continue
                radius = self._circular_radius(prefab_id)
                if radius > 0.0:
                    self._attached_radius[parent] = radius

    def _circular_radius(self, prefab_id: int) -> float:
        """``NetObjectData.m_CompositionFlags.m_General & Roundabout`` 且 ``ObjectGeometryData`` 为圆形时的半径。"""
        net_object = self.catalog.component(prefab_id, P_NET_OBJECT_DATA)
        geometry = self.catalog.component(prefab_id, P_OBJECT_GEOMETRY_DATA)
        if (net_object is None or not net_object.decoded
                or net_object.record_size != NET_OBJECT_DATA.itemsize
                or geometry is None or not geometry.decoded
                or geometry.record_size != OBJECT_GEOMETRY_DATA.itemsize):
            return 0.0
        row = self.catalog.row_of(prefab_id)
        if not int(net_object.records(NET_OBJECT_DATA)[row]["m_General"]) & GENERAL_ROUNDABOUT:
            return 0.0
        record = geometry.records(OBJECT_GEOMETRY_DATA)[row]
        flags = int(record["m_Flags"])
        circular = bool(flags & GEOMETRY_CIRCULAR)
        circular_leg = bool(flags & GEOMETRY_CIRCULAR_LEG)
        radius = 0.0
        if circular:
            radius = max(float(record["m_Size"][0]), float(record["m_Size"][2])) / 2.0
        if circular_leg:
            leg_radius = max(float(record["m_LegSize"][0]), float(record["m_LegSize"][2])) / 2.0
            radius = min(radius, leg_radius) if circular else leg_radius
        return radius

    def _load_lane_widths(self) -> None:
        for prefab_id in self.catalog.ids_with(P_NET_LANE_DATA):
            block = self.catalog.component(prefab_id, P_NET_LANE_DATA)
            if block is None or not block.decoded or block.record_size != NET_LANE_DATA.itemsize:
                continue
            self._lane_width[prefab_id] = float(
                block.records(NET_LANE_DATA)[self.catalog.row_of(prefab_id)]["m_Width"])

    def _kind_of_prefab(self, prefab_id: int | None) -> str:
        """网络 Prefab 的类别：``road`` / ``pathway`` / ``taxiway`` / ``other``（组合 Prefab 不存盘，近似）。"""
        if prefab_id is None:
            return "other"
        cached = self._prefab_kind.get(prefab_id)
        if cached is not None:
            return cached
        blocks = self.catalog.blocks_of_id(prefab_id)
        type_name = self.catalog.entry(prefab_id).type_name
        if P_TAXIWAY_DATA in blocks or type_name == "TaxiwayPrefab":
            kind = "taxiway"
        elif P_PATHWAY_DATA in blocks or type_name == "PathwayPrefab":
            kind = "pathway"
        elif type_name == "RoadPrefab" or P_ROAD_DATA in blocks:
            kind = "road"
        else:
            kind = "other"
        self._prefab_kind[prefab_id] = kind
        return kind

    # -- 上游查询 ---------------------------------------------------------

    def connected_edges(self, node: int) -> list[int]:
        """节点的 ``ConnectedEdge`` 缓冲区（由 ``Edge.m_Start/m_End`` 反查，精确）。"""
        return list(self._connected.get(node, ()))

    def _has_track(self, components: frozenset[int]) -> bool:
        return any(self._has(components, name) for name in (C_TRAM_TRACK, C_TRAIN_TRACK, C_SUBWAY_TRACK))

    def is_terminus(self, node: int, roundabout: bool) -> bool:
        """``Cs2Geometry.IsTerminus``：道路类连接边 ≤ 2 且没有轨道；环岛节点有两条以上道路时不算尽端。"""
        road_count = path_road_count = track_count = 0
        for entity in self.connected_edges(node):
            record = self._edges.get(entity)
            if record is None:
                continue
            if self._has(record.components, C_ROAD):
                road_count += 1
                continue
            if self._has(record.components, C_COMPOSITION):
                kind = self._kind_of_prefab(record.prefab_id)
                if kind in ("road", "taxiway", "pathway"):
                    path_road_count += 1
                    continue
            if self._has_track(record.components):
                track_count += 1
        result = road_count + path_road_count <= 2 and track_count == 0
        if result and roundabout and road_count > 1:
            result = False
        return result

    def _width_of_edge(self, entity: int) -> float:
        """边在游戏中的组合宽度（``NetCompositionData.m_Width``）；优先用调用方给出的值。"""
        width = self._edge_width(entity) if self._edge_width is not None else None
        if width is None:
            record = self._edges.get(entity)
            block = (self.catalog.component(record.prefab_id, P_NET_GEOMETRY_DATA)
                     if record is not None and record.prefab_id is not None else None)
            if block is None or not block.decoded or block.record_size != NET_GEOMETRY_DATA.itemsize:
                return 0.0
            width = float(block.records(NET_GEOMETRY_DATA)[self.catalog.row_of(record.prefab_id)]["default_width"])
        return float(width) if width else 0.0

    def _roundabout_half_width(self, node: int) -> float:
        """``GetRoundaboutData``：连接道路/轨道组合宽度一半的最大值（组合不存盘，取 Prefab 宽度）。"""
        width = 0.0
        for entity in self.connected_edges(node):
            record = self._edges.get(entity)
            if record is None or not self._has(record.components, C_COMPOSITION):
                continue
            if not (self._has(record.components, C_ROAD) or self._has_track(record.components)):
                continue
            width = max(width, self._width_of_edge(entity) / 2.0)
        return width

    # -- 环岛节点 ---------------------------------------------------------

    def _ring_radii(self, node: int, center_xz: np.ndarray) -> tuple[float | None, float | None]:
        """环岛的 ``(外沿半径, m_Radius 近似)``，取不到都为 ``None``。

        节点车道中曲线落在以节点为圆心的圆上的（代数圆拟合，圆心偏差 ≤ 0.3 m、残差 ≤ 0.1 m）即环形车道或
        边线；外沿半径 = 最外侧圆弧的半径（边线在车行道外沿），没有边线时取最外侧环形车行道半径加半个车道宽。
        ``m_Radius`` 近似取环外沿半径。
        """
        if self.lanes is None:
            return None, None
        arc_radius: float | None = None
        car_radius: float | None = None
        car_width = 0.0
        for lane in self.lanes.of_edge(node):
            if lane.curve is None or lane.master:
                continue
            radius = _circle_radius_around(lane.curve, center_xz)
            if radius is None:
                continue
            # 边线（次要车道，零宽）标出车行道外沿，同样参与外沿半径。
            arc_radius = radius if arc_radius is None else max(arc_radius, radius)
            if lane.car_flags is not None and not lane.secondary:
                car_radius = radius if car_radius is None else max(car_radius, radius)
                car_width = max(car_width, self._lane_width.get(self.lanes.prefab_id(self.catalog, lane) or -1, 0.0))
        outer = arc_radius if arc_radius is not None else (
            car_radius + car_width / 2.0 if car_radius is not None else None)
        return outer, outer

    def roundabout_node(self, node: int) -> RoundaboutNode | None:
        """环岛节点的中心、内圈半径与环外沿半径；无法确定内圈时返回 ``None``。"""
        if node in self._roundabout_cache:
            return self._roundabout_cache[node]
        result: RoundaboutNode | None = None
        position = self._node_pos.get(node)
        if position is not None:
            center_xz = _xz(position)
            attached = self._attached_radius.get(node)
            outer, radius = self._ring_radii(node, center_xz)
            half_width = self._roundabout_half_width(node)
            if attached is not None and math.isfinite(attached) and attached > 0.0:
                inner, source = attached, "attached"
            elif radius is not None and radius - half_width > 0.0:
                # 上游回退 innerRadius = Roundabout.m_Radius - width。
                inner, source = radius - half_width, "estimated"
            else:
                inner, source = None, "unavailable"
            if inner is not None:
                outer_radius = outer if outer is not None and outer > inner else inner + max(half_width, inner)
                result = RoundaboutNode(position.copy(), float(inner), float(outer_radius), source)
        self._roundabout_cache[node] = result
        return result

    # -- 几何重建 ---------------------------------------------------------

    def _extents(self, record: _EdgeRecord, width: float) -> tuple[float, float]:
        """边中心线到左右边界的有符号偏移 ``(left, right)``：取最外侧车道的外沿，无稳定车道时 ``width/2``。"""
        cached = self._extent_cache.get(record.entity)
        if cached is not None:
            return cached
        left = right = width / 2.0
        candidates: list[tuple[float, float]] = []
        if self.lanes is not None:
            curve = record.curve
            for lane in self.lanes.of_edge(record.entity):
                if lane.curve is None or lane.delta is None or lane.master or lane.secondary or lane.node_lane:
                    continue
                lane_width = self._lane_width.get(self.lanes.prefab_id(self.catalog, lane) or -1, 0.0)
                if lane_width <= 0.0:
                    continue
                reversed_ = lane.delta[1] < lane.delta[0]
                # 反向车道（曲线相对边取反）在参数 t 处对应边的参数 1-t。
                ts = np.array((0.2, 0.35, 0.5, 0.65, 0.8))
                te = 1.0 - ts if reversed_ else ts
                tangents = bezier_tangents_xz(curve, te)
                norms = np.linalg.norm(tangents, axis=1)
                if bool((norms < 1e-12).any()):
                    continue
                normals = np.column_stack([-tangents[:, 1], tangents[:, 0]]) / norms[:, None]
                offsets = bezier_positions(lane.curve, ts)[:, [0, 2]] - bezier_positions(curve, te)[:, [0, 2]]
                laterals = (offsets * normals).sum(axis=1).tolist()
                if (max(laterals) - min(laterals) > _LANE_STABILITY
                        or not all(math.isfinite(value) for value in laterals)):
                    continue
                candidates.append((sorted(laterals)[len(laterals) // 2], lane_width))
        if candidates:
            # 左右两侧各自取本侧最外侧车道的外沿；某一侧没有稳定车道（匝道、并入车道）时该侧退回 width/2。
            lane_left = max((lateral + w / 2.0 for lateral, w in candidates if lateral >= 0.0), default=0.0)
            lane_right = max((w / 2.0 - lateral for lateral, w in candidates if lateral <= 0.0), default=0.0)
            lane_left = lane_left if lane_left > 0.0 else width / 2.0
            lane_right = lane_right if lane_right > 0.0 else width / 2.0
            # 车道只能可靠地给出左右的分配比例（外圈车道可能缺失或被滤掉），总宽取 Prefab 的组合宽度；
            # 分配与宽度相差过大时视为噪声，退回对称偏移。
            if 0.5 * width <= lane_left + lane_right <= 1.5 * width + 1.0:
                left = width * lane_left / (lane_left + lane_right)
                right = width - left
                self.counters["extents_from_lanes"] += 1
        self._extent_cache[record.entity] = (left, right)
        return left, right

    def edge_geometry(self, record: _EdgeRecord, width: float, t0: float = 0.0, t1: float = 1.0) -> EdgeGeometry:
        """重建 ``Game.Net.EdgeGeometry``：左右边界曲线，按上游 ``m_Start`` / ``m_End`` 拆为前后两段。

        ``t0`` / ``t1`` 是中心线上保留的参数范围（环岛端裁切到环外沿）。
        """
        key = (record.entity, round(width, 3), round(t0, 6), round(t1, 6))
        cached = self._geometry_cache.get(key)
        if cached is not None:
            return cached
        curve = record.curve
        left_extent, right_extent = self._extents(record, width)
        middle = (t0 + t1) / 2.0
        result = EdgeGeometry(
            Segment(_offset_sub_curve(curve, t0, middle, left_extent),
                    _offset_sub_curve(curve, t0, middle, -right_extent)),
            Segment(_offset_sub_curve(curve, middle, t1, left_extent),
                    _offset_sub_curve(curve, middle, t1, -right_extent)))
        self._geometry_cache[key] = result
        return result

    def node_geometry(self, record: _EdgeRecord, edge_geometry: EdgeGeometry, at_start: bool,
                      roundabout: RoundaboutNode | None, t_entry: float) -> EdgeNodeGeometry:
        """重建 ``StartNodeGeometry`` / ``EndNodeGeometry``。

        ``t_entry`` 是中心线进入环外圈的参数（普通节点忽略）。所有曲线都沿边的方向存储，环岛端的四条
        曲线都从边的边界端点指向环岛远端点（见 :meth:`_roundabout_geometry`）。
        """
        key = (record.entity, 1 if at_start else 0)
        cached = self._node_cache.get(key)
        if cached is not None:
            return cached
        node = record.start if at_start else record.end
        position = self._node_pos[node]
        segment = edge_geometry.start if at_start else edge_geometry.end
        # 起点：m_Middle 由节点指向主曲线；终点：由主曲线指向节点（上游 IsContinuous 的方向）。
        middle = _cubic_line(position, record.curve[0]) if at_start else _cubic_line(record.curve[3], position)
        if at_start:
            left_end, right_end = segment.left[0], segment.right[0]
        else:
            left_end, right_end = segment.left[3], segment.right[3]
        degenerate = _cubic_line(position, position)
        if roundabout is None:
            # 普通节点：两条转角曲线都从边界端点指向节点位置（上游 leftContinuous/rightContinuous 的方向）。
            if at_start:
                result = EdgeNodeGeometry(Segment(_cubic_line(right_end, position), degenerate),
                                          Segment(degenerate, _cubic_line(left_end, position)), middle)
            else:
                result = EdgeNodeGeometry(Segment(_cubic_line(left_end, position), degenerate),
                                          Segment(degenerate, _cubic_line(right_end, position)), middle)
        else:
            result = self._roundabout_geometry(record, roundabout, at_start, t_entry, left_end, right_end,
                                               middle, position)
        self._node_cache[key] = result
        return result

    def _roundabout_geometry(self, record: _EdgeRecord, roundabout: RoundaboutNode, at_start: bool, t_entry: float,
                             left_end: Vec3, right_end: Vec3, middle: Bezier, position: Vec3) -> EdgeNodeGeometry:
        """环岛端的 ``EdgeNodeGeometry``：前段沿外圈展开，后段绕到远端点后转入内圈点。

        上游 ``InterpolateRoundabout`` 的弧从 ``leftRear.d`` 的方位角递减到 ``rightRear.a`` 的方位角，
        经过内圈朝向进入边的一侧；因此左右两侧的前/后段必须沿外圈绕到远端点并在那里转入内圈，环带才
        落在多边形内，内圈弧则排除整座岛（只剩远端约 1 m 弦长的小帽）。四条存储曲线都从边的边界端点
        指向环岛远端点：终点节点左侧按遍历方向直接存入 ``m_Left.m_Left`` / ``m_Right.m_Left``，右侧
        以取反的形式存入 ``m_Right.m_Right`` / ``m_Left.m_Right``；起点节点左右互换。
        """
        center_xz = _xz(position)
        node_y = float(position[1])
        # 进入边在环外的方向：中心线在裁切点处的切向（起点沿边离开节点，终点逆行指向边）。
        toward_edge = _xz(bezier_tangent(record.curve, t_entry))
        if not at_start:
            toward_edge = -toward_edge
        if float(np.linalg.norm(toward_edge)) < 1e-9:
            toward_edge = _xz(bezier_position(record.curve, 0.5)) - center_xz
        far_azimuth = azimuth(center_xz, center_xz + toward_edge) + math.pi
        left_radius = float(np.linalg.norm(_xz(left_end) - center_xz))
        right_radius = float(np.linalg.norm(_xz(right_end) - center_xz))
        # 把每侧边界端点的方位角归一化到远端点附近（与远端点相差不超过 π），得到外圈的起点：
        # 边界端点在远端点"之前"（沿递增方向不到半圈）则外圈递增，否则递减。
        left_begin = _azimuth_toward(far_azimuth, azimuth(center_xz, _xz(left_end)))
        right_begin = _azimuth_toward(far_azimuth, azimuth(center_xz, _xz(right_end)))
        left_span, right_span = abs(far_azimuth - left_begin), abs(far_azimuth - right_begin)
        if (not (0.0 < left_radius and 0.0 < right_radius)
                or not (0.2 < left_span < math.pi + 0.5) or not (0.2 < right_span < math.pi + 0.5)):
            # 进入边在环上的位置异常（整条边都在环内等）：按普通节点处理。
            self.counters["roundabout_ends_degenerate"] += 1
            if at_start:
                return EdgeNodeGeometry(Segment(_cubic_line(right_end, position), _cubic_line(position, position)),
                                        Segment(_cubic_line(position, position), _cubic_line(position, left_end)),
                                        middle)
            return EdgeNodeGeometry(Segment(_cubic_line(left_end, position), _cubic_line(position, position)),
                                    Segment(_cubic_line(position, position), _cubic_line(position, right_end)),
                                    middle)

        # 内圈点：远端点两侧方位角相差 2δ 的两点之间是环带缺口（弦长约 1 m），内圈弧走另一侧几乎一整圈。
        # 上游从 ``leftRear.d`` 画到 ``rightRear.a``：终点节点左侧后段终于 far − δ、右侧始于 far + δ；
        # 起点节点 ``rightRear.d`` / ``leftRear.a`` 的左右互换，故内圈点也互换。
        delta = math.asin(min(0.5 / roundabout.inner_radius, 1.0))
        inner_minus = center_xz + roundabout.inner_radius * _circle_unit(far_azimuth - delta)
        inner_plus = center_xz + roundabout.inner_radius * _circle_unit(far_azimuth + delta)
        left_inner, right_inner = (inner_plus, inner_minus) if at_start else (inner_minus, inner_plus)
        # 每条曲线都从边的边界端点指向远端点：前段 = 外圈精确圆弧，后段 = 外圈圆弧转入内圈点的最小二乘拟合。
        left_mid = (left_begin + far_azimuth) / 2.0
        right_mid = (right_begin + far_azimuth) / 2.0
        front_left = _arc_cubic(center_xz, left_radius, left_begin, left_mid, left_end[1], node_y)
        front_right = _arc_cubic(center_xz, right_radius, right_begin, right_mid, right_end[1], node_y)
        rear_left = _ring_turn_cubic(center_xz, left_radius, left_mid, far_azimuth, left_inner, node_y)
        rear_right = _ring_turn_cubic(center_xz, right_radius, right_mid, far_azimuth, right_inner, node_y)
        self.counters["roundabout_ends_geometry"] += 1
        if at_start:
            # 起点：m_Left.m_Left = 右前，m_Right.m_Left = 右后，m_Right.m_Right = 左后，m_Left.m_Right = 左前。
            return EdgeNodeGeometry(Segment(front_right, front_left),
                                    Segment(rear_right, rear_left), middle)
        # 终点：m_Left.m_Left = 左前，m_Right.m_Left = 左后，m_Right.m_Right = 右后，m_Left.m_Right = 右前。
        return EdgeNodeGeometry(Segment(front_left, front_right),
                                Segment(rear_left, rear_right), middle)

    # -- 入口 ---------------------------------------------------------------

    def footprint(self, entity: int, width: float) -> list[tuple[float, float]] | None:
        """边 ``entity`` 的道路轮廓 ``[(x, z), ...]``（毫米精度，首尾闭合）；无法生成时返回 ``None``。

        ``width`` 是该边在游戏中的组合宽度（上游 ``section.Width``）。
        """
        record = self._edges.get(entity)
        if record is None or not (width > 0.0) or not math.isfinite(width):
            self.counters["skipped_no_edge_or_width"] += 1
            return None
        # 上游 HasComponent 前置条件。
        if not (self._has(record.components, C_EDGE_GEOMETRY) and self._has(record.components, C_START_NODE_GEOMETRY)
                and self._has(record.components, C_END_NODE_GEOMETRY)):
            self.counters["skipped_missing_geometry_tag"] += 1
            return None
        start_pos = self._node_pos.get(record.start)
        end_pos = self._node_pos.get(record.end)
        # ConnectedEdge 是节点上的缓冲区（HasBuffer<ConnectedEdge>(edge.m_Start/m_End)）。
        if (start_pos is None or end_pos is None
                or not self._has(self._node_components[record.start], C_CONNECTED_EDGE)
                or not self._has(self._node_components[record.end], C_CONNECTED_EDGE)):
            self.counters["skipped_missing_node"] += 1
            return None

        # 环岛端：中心线裁切到进入环外圈的位置；进不了环（或整条边在环内）时按普通节点处理。
        t0, t1 = 0.0, 1.0
        start_roundabout = self.roundabout_node(record.start) if record.start in self._roundabout_nodes else None
        end_roundabout = self.roundabout_node(record.end) if record.end in self._roundabout_nodes else None
        if start_roundabout is not None:
            entry = _circle_entry(record.curve, _xz(start_roundabout.position), start_roundabout.outer_radius, True)
            if entry is None or entry <= 0.0:
                self.counters["roundabout_ends_untrimmed"] += 1
                start_roundabout = None
            else:
                t0 = entry
                self.counters["roundabout_ends"] += 1
        if end_roundabout is not None:
            entry = _circle_entry(record.curve, _xz(end_roundabout.position), end_roundabout.outer_radius, False)
            if entry is None or entry >= 1.0 or entry <= t0:
                self.counters["roundabout_ends_untrimmed"] += 1
                end_roundabout = None
            else:
                t1 = entry
                self.counters["roundabout_ends"] += 1
        start_terminus = self.is_terminus(record.start, start_roundabout is not None)
        end_terminus = self.is_terminus(record.end, end_roundabout is not None)

        edge_geometry = self.edge_geometry(record, width, t0, t1)
        start_geometry = self.node_geometry(record, edge_geometry, True, start_roundabout, t0)
        end_geometry = self.node_geometry(record, edge_geometry, False, end_roundabout, t1)
        points = build_road_footprint(
            edge_geometry, start_geometry, end_geometry, start_pos, end_pos,
            RoundaboutData(start_roundabout.position, start_roundabout.inner_radius) if start_roundabout else None,
            RoundaboutData(end_roundabout.position, end_roundabout.inner_radius) if end_roundabout else None,
            start_terminus, end_terminus, width)
        if len(points) < 4:
            self.counters["skipped_few_points"] += 1
            return None
        if not all(math.isfinite(float(value)) for point in points for value in point):
            self.counters["skipped_non_finite"] += 1
            self.issues.warn("ROAD_OUTLINE_INVALID",
                             f"Segment {entity} footprint omitted: non-finite coordinate", ("network", entity))
            return None
        self.counters["footprints"] += 1
        return [(round(float(point[0]), 3) + 0.0, round(float(point[2]), 3) + 0.0) for point in points]

    def extension(self) -> dict[str, Any]:
        """写入 ``extensions.cs2`` 的摘要：生成/跳过数量与原因。"""
        counters = self.counters
        return {
            "source": "cs2-offline-reconstructed-v1",
            "footprints": int(counters.get("footprints", 0)),
            "extents_from_lanes": int(counters.get("extents_from_lanes", 0)),
            "roundabout_ends": int(counters.get("roundabout_ends", 0)),
            "roundabout_ends_degenerate": int(counters.get("roundabout_ends_degenerate", 0)),
            "roundabout_ends_untrimmed": int(counters.get("roundabout_ends_untrimmed", 0)),
            "skipped": {key: int(value) for key, value in sorted(counters.items()) if key.startswith("skipped")},
            "note": ("EdgeGeometry/StartNodeGeometry/EndNodeGeometry/Roundabout 不存盘：边界取中心线的偏移曲线"
                     "（偏移量来自存档车道），节点转角取到节点中心的直线，环岛端沿外圈展开并按内圈半径裁出内圈"),
        }
