"""道路多边形轮廓：``Cs2Geometry.BuildRoadFootprint`` 的移植与存档重建。

纯几何部分用手工构造的几何验证与 C# 逐行对应的语义；存档部分在 1.6.4f1 / 1.7.0f1 两份存档上验证
数量、闭合性、与中心线的一致性以及环岛内圈弧。夹具缺失时跳过。
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from csmodernmap.cs2_offline import road_outline as ro
from csmodernmap.cs2_offline.domains import network
from csmodernmap.cs2_offline.names import CustomNames
from csmodernmap.cs2_offline.prefabs import PrefabCatalog


# ---------------------------------------------------------------- 纯几何移植 --

def _line(a, b):
    return ro._cubic_line(np.array(a, dtype=float), np.array(b, dtype=float))


def _offset_straight(curve, t0, t1, offset):
    """直线曲线向左（+z，朝 +x 行进时的左侧）偏移 offset 的子段。"""
    return ro._offset_sub_curve(curve, t0, t1, offset)


def _straight_edge(width=16.0, length=100.0):
    curve = np.array([[0, 0, 0], [length / 3, 0, 0], [2 * length / 3, 0, 0], [length, 0, 0]], dtype=float)
    half = width / 2
    geometry = ro.EdgeGeometry(
        ro.Segment(_offset_straight(curve, 0, 0.5, half), _offset_straight(curve, 0, 0.5, -half)),
        ro.Segment(_offset_straight(curve, 0.5, 1, half), _offset_straight(curve, 0.5, 1, -half)))
    return curve, geometry


def _xz_set(points):
    return {(round(float(p[0]), 6), round(float(p[2]), 6)) for p in points}


def test_azimuth_quadrants_match_upstream_formula():
    centre = np.array([0.0, 0.0])
    assert ro.azimuth(centre, np.array([0.0, 1.0])) == pytest.approx(0.0)          # +z
    assert ro.azimuth(centre, np.array([1.0, 0.0])) == pytest.approx(math.pi / 2)   # +x
    assert ro.azimuth(centre, np.array([0.0, -1.0])) == pytest.approx(math.pi)      # -z：π - asin(0)
    assert ro.azimuth(centre, np.array([-1.0, 0.0])) == pytest.approx(1.5 * math.pi)  # -x：2π + asin(-1)
    assert ro.azimuth(centre, np.array([-1.0, -1.0])) == pytest.approx(math.pi + math.pi / 4)
    assert ro.azimuth(centre, centre) == 0.0


def test_line_distance_clamps_and_handles_degenerate_segment():
    a, b = np.array([0.0, 0.0]), np.array([10.0, 0.0])
    distance, t = ro.line_distance(a, b, np.array([15.0, 3.0]))
    assert distance == pytest.approx(math.hypot(5.0, 3.0)) and t == pytest.approx(1.0)   # saturate 到末端
    distance, t = ro.line_distance(a, b, np.array([4.0, -2.0]))
    assert distance == pytest.approx(2.0) and t == pytest.approx(0.4)
    distance, t = ro.line_distance(a, a, np.array([3.0, 4.0]))                # 退化线段：t = 0
    assert distance == pytest.approx(5.0) and t == 0.0


def test_bezier_length_is_16_segment_polyline():
    curve, _ = _straight_edge()
    assert ro.bezier_length(curve) == pytest.approx(100.0)
    bent = np.array([[0, 0, 0], [0, 0, 100], [100, 0, 100], [100, 0, 0]], dtype=float)
    samples = ro.bezier_positions(bent, np.arange(17) / 16)
    expected = float(np.linalg.norm(np.diff(samples, axis=0), axis=1).sum())
    assert ro.bezier_length(bent) == pytest.approx(expected)
    assert ro.bezier_length(bent) < 300  # 控制多边形长度 341，弧长更短


def test_trim_and_is_continuous_follow_upstream():
    curve, _ = _straight_edge(16.0, 90.0)
    piece = ro.trim(curve, 1 / 3, 2 / 3)
    assert piece[0][0] == pytest.approx(30.0) and piece[3][0] == pytest.approx(60.0)
    assert piece[1][0] == pytest.approx(40.0) and piece[2][0] == pytest.approx(50.0)
    # secondT：second.d 落在主曲线上、second.a 远离 → continuous，t 为 second.d 的参数。
    # 上游 Distance 的 4 步细化只向左修正（右侧线段退化），点正好在曲线上时 t 偏小 1/64。
    connection = _line((-10.0, 0, 5.0), (18.0, 0, 0.0))
    continuous, t = ro.is_continuous(connection, curve, True)
    assert continuous and t == pytest.approx(0.2 - 1.0 / 64.0, abs=1e-6)
    # 非 secondT：second.a 在主曲线上、second.d 远离 → continuous，t 为 second.a 的参数；反之取 firstTD。
    continuous, t = ro.is_continuous(curve, _line((18.0, 0, 0.0), (60.0, 0, 5.0)), False)
    assert continuous and t == pytest.approx(0.2 - 1.0 / 64.0, abs=1e-6)
    continuous, t = ro.is_continuous(curve, connection, False)
    assert not continuous and t == pytest.approx(0.2 - 1.0 / 64.0, abs=1e-6)
    # 共线退化：两端都在主曲线上，距离同为 0 → 不连续，t 取 tA。
    continuous, t = ro.is_continuous(ro.trim(curve, 0.2, 0.4), curve, True)
    assert not continuous and t == pytest.approx(0.2 - 1.0 / 64.0, abs=1e-6)


def test_interpolate_straight_and_curved():
    curve, _ = _straight_edge(16.0, 50.0)
    assert _xz_set(ro.interpolate(curve, 1.0, 1.0, True)) == {(0.0, 0.0), (50.0, 0.0)}
    assert _xz_set(ro.interpolate(curve, 1.0, 1.0, False)) == {(0.0, 0.0)}
    bent = np.array([[0, 0, 0], [0, 0, 100], [100, 0, 100], [100, 0, 0]], dtype=float)
    points = ro.interpolate(bent, 1.0, 1.0, True)
    sections = math.ceil(ro.bezier_length(bent) / 1.0)
    assert len(points) == sections + 2 and _xz_set([points[-1]]) == {(100.0, 0.0)}
    without_last = ro.interpolate(bent, 1.0, 1.0, False)
    assert len(without_last) == sections + 1
    # 相邻重复点被 AddDistinct 去掉（float32 精度）。
    assert ro._equals(np.array([1.0, 0, 0]), np.array([1.0 + 1e-9, 0, 0]))
    assert not ro._equals(np.array([1.0, 0, 0]), np.array([1.001, 0, 0]))


def test_interpolate_roundabout_walks_decreasing_azimuth():
    centre = np.array([10.0, 0.0, 20.0])
    points = []
    # from < to：from += 2π，跨度为 0，只落一个点。
    ro.interpolate_roundabout(centre, 5.0, 1.2, 1.2, 0.5, points)
    assert len(points) == 1 and points[0][0] == pytest.approx(10 + 5 * math.sin(1.2))
    points = []
    ro.interpolate_roundabout(centre, 5.0, 1.2, 5.9, 0.1, points)
    radii = [math.hypot(p[0] - 10, p[2] - 20) for p in points]
    assert all(r == pytest.approx(5.0) for r in radii)
    maximum = 4 * math.asin(math.sqrt(0.1 / 2 / 5.0))
    span = 1.2 + 2 * math.pi - 5.9
    assert len(points) == math.ceil(span / maximum) + 1 == 5
    angles = np.unwrap([math.atan2(p[0] - 10, p[2] - 20) for p in points])
    steps = -np.diff(angles)
    assert np.all(steps > 0) and steps.max() <= maximum + 1e-9        # 方位角递减
    assert angles[0] % (2 * math.pi) == pytest.approx(1.2) and angles[-1] % (2 * math.pi) == pytest.approx(5.9)
    assert np.any((angles % (2 * math.pi)) < 1.2)                      # 递减穿越方位角 0（+z 一侧）
    assert points[0][2] == pytest.approx(20 + 5 * math.cos(1.2))
    empty: list = []
    ro.interpolate_roundabout(centre, 0.0, 0.0, 1.0, 0.5, empty)
    assert empty == []                                                   # 半径 ≤ 0 不落点


def test_build_road_footprint_straight_road_is_rectangle_through_node_centres():
    curve, geometry = _straight_edge(16.0, 100.0)
    start = np.array([0.0, 0, 0.0])
    end = np.array([100.0, 0, 0.0])
    start_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((0, 0, -8), start), _line(start, start)),
        ro.Segment(_line(start, start), _line((0, 0, 8), start)), _line(start, curve[0]))
    end_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((100, 0, 8), end), _line(end, end)),
        ro.Segment(_line(end, end), _line((100, 0, -8), end)), _line(curve[3], end))
    points = ro.build_road_footprint(geometry, start_geometry, end_geometry, start, end,
                                     None, None, False, False, 16.0)
    xz = [(round(float(p[0]), 6), round(float(p[2]), 6)) for p in points]
    assert xz[0] == xz[-1]
    assert _xz_set(points) == {(50.0, 8.0), (100.0, 8.0), (100.0, 0.0), (100.0, -8.0), (50.0, -8.0),
                               (0.0, -8.0), (0.0, 0.0), (0.0, 8.0)}
    # 顺序：终点侧左边界 → 终点节点 → 终点侧右边界（反向）→ 起点侧右边界（反向）→ 起点节点 → 起点侧左边界。
    assert xz[:4] == [(50.0, 8.0), (100.0, 8.0), (100.0, 0.0), (100.0, -8.0)]
    assert xz[-3:-1] == [(0.0, 0.0), (0.0, 8.0)]
    polygon = np.array([(p[0], p[2]) for p in points])
    area = 0.5 * np.sum(polygon[:-1, 0] * polygon[1:, 1] - polygon[1:, 0] * polygon[:-1, 1])
    assert abs(area) == pytest.approx(1600.0)


def test_build_road_footprint_terminus_and_preconditions():
    curve, geometry = _straight_edge(16.0, 100.0)
    start, end = np.array([0.0, 0, 0.0]), np.array([100.0, 0, 0.0])
    # 尽端节点：转角曲线退化（a == d == 边界端点）时多边形不经过节点中心。
    start_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((0, 0, -8), (0, 0, -8)), _line((0, 0, 8), (0, 0, 8))),
        ro.Segment(_line((0, 0, -8), (0, 0, -8)), _line((0, 0, 8), (0, 0, 8))), _line(start, start))
    end_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((100, 0, 8), (100, 0, 8)), _line((100, 0, -8), (100, 0, -8))),
        ro.Segment(_line((100, 0, 8), (100, 0, 8)), _line((100, 0, -8), (100, 0, -8))), _line(end, end))
    points = ro.build_road_footprint(geometry, start_geometry, end_geometry, start, end,
                                     None, None, True, True, 16.0)
    assert _xz_set(points) == {(50.0, 8.0), (100.0, 8.0), (100.0, -8.0), (50.0, -8.0), (0.0, -8.0), (0.0, 8.0)}
    # 上游前置条件：宽度 ≤ 0 或任一几何缺失都返回空表。
    assert ro.build_road_footprint(geometry, start_geometry, end_geometry, start, end, None, None, True, True, 0.0) == []
    assert ro.build_road_footprint(None, start_geometry, end_geometry, start, end, None, None, True, True, 16.0) == []
    assert ro.build_road_footprint(geometry, start_geometry, None, start, None, None, None, True, True, 16.0) == []


def test_build_road_footprint_roundabout_end_cuts_inner_arc():
    # 边沿 +x 进入环岛（中心 (100, 0, 0)，内圈半径 5）：外圈弧由重建层给出，这里直接给直线段。
    curve, geometry = _straight_edge(12.0, 100.0)
    start, centre = np.array([0.0, 0, 0.0]), np.array([100.0, 0, 0.0])
    far_azimuth = ro.azimuth(centre[[0, 2]], centre[[0, 2]] + np.array([-1.0, 0.0])) + math.pi  # +x 方向
    inner_minus = centre[[0, 2]] + 5.0 * ro._circle_unit(far_azimuth - 0.3)
    inner_plus = centre[[0, 2]] + 5.0 * ro._circle_unit(far_azimuth + 0.3)
    p_minus = np.array([inner_minus[0], 0.0, inner_minus[1]])
    p_plus = np.array([inner_plus[0], 0.0, inner_plus[1]])
    outer_left, outer_right = np.array([104.0, 0, 6.0]), np.array([104.0, 0, -6.0])
    # 四条曲线都从边界端点指向环内：左前/右前到外圈，左后/右后到内圈点（上游 rightRear/rightFront 取反后遍历）。
    end_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((100, 0, 6), outer_left), _line((100, 0, -6), outer_right)),
        ro.Segment(_line(outer_left, p_minus), _line(outer_right, p_plus)), _line(curve[3], centre))
    start_geometry = ro.EdgeNodeGeometry(
        ro.Segment(_line((0, 0, -6), start), _line(start, start)),
        ro.Segment(_line(start, start), _line((0, 0, 6), start)), _line(start, curve[0]))
    points = ro.build_road_footprint(geometry, start_geometry, end_geometry, start, centre,
                                     None, ro.RoundaboutData(centre, 5.0), False, False, 12.0)
    xz = np.array([(p[0], p[2]) for p in points])
    assert xz[0].tolist() == xz[-1].tolist()
    radii = np.linalg.norm(xz - centre[[0, 2]], axis=1)
    on_arc = np.flatnonzero(np.abs(radii - 5.0) < 1e-9)
    assert len(on_arc) >= 8 and np.all(np.diff(on_arc) == 1)          # 连续的内圈弧
    angles = np.arctan2(xz[on_arc, 0] - centre[0], xz[on_arc, 1] - centre[2])
    # 弧从左侧内圈点（方位角 far − 0.3）递减到右侧内圈点（far + 0.3），经过朝向进入边的 −x 一侧。
    unwrapped = np.unwrap(angles)
    assert np.all(np.diff(unwrapped) < 0)
    assert (np.abs(unwrapped - unwrapped[0]) > math.pi).any()
    assert (xz[on_arc, 0] < 96.0).any()                                 # 经过 x ≈ 95 的近侧点
    # 尽端环岛不画内圈弧：左右后段之间直接相连，只剩后段端点落在内圈上（至多 2 个）。
    terminus = ro.build_road_footprint(geometry, start_geometry, end_geometry, start, centre,
                                       None, ro.RoundaboutData(centre, 5.0), False, True, 12.0)
    terminus_radii = np.linalg.norm(np.array([(p[0], p[2]) for p in terminus]) - centre[[0, 2]], axis=1)
    assert np.count_nonzero(np.abs(terminus_radii - 5.0) < 1e-9) <= 2


def test_build_centerline_connects_node_positions():
    curve, geometry = _straight_edge(16.0, 100.0)
    start, end = np.array([-4.0, 0, 0.0]), np.array([103.0, 0, 0.0])
    # m_Middle：起点由节点指向主曲线，终点由主曲线指向节点；这里退化为直线。
    start_geometry = ro.EdgeNodeGeometry(ro.Segment(geometry.start.left, geometry.start.right),
                                         ro.Segment(geometry.start.left, geometry.start.right),
                                         _line(start, curve[0]))
    end_geometry = ro.EdgeNodeGeometry(ro.Segment(geometry.end.left, geometry.end.right),
                                       ro.Segment(geometry.end.left, geometry.end.right),
                                       _line(curve[3], end))
    points = ro.build_centerline(curve, start_geometry, end_geometry, start, end)
    xz = _xz_set(points)
    # 直线只取端点：节点位置 → 曲线起点 → 曲线终点 → 节点位置。
    assert xz == {(-4.0, 0.0), (0.0, 0.0), (100.0, 0.0), (103.0, 0.0)}
    assert points[0][0] == pytest.approx(-4.0) and points[-1][0] == pytest.approx(103.0)
    assert [round(float(p[0]), 3) for p in points] == [-4.0, 0.0, 100.0, 103.0]
    # 节点与曲线端点重合：连接曲线长度为 0，不多出点；几何缺失时直接采样主曲线。
    same = ro.build_centerline(curve, start_geometry, end_geometry, curve[0], curve[3])
    assert len(same) == 2 and _xz_set(same) == {(0.0, 0.0), (100.0, 0.0)}
    plain = ro.build_centerline(curve, None, None, None, None)
    assert _xz_set(plain) == {(0.0, 0.0), (100.0, 0.0)}


def test_offset_sub_curve_and_fallback_polygon():
    curve = np.array([[0, 0, 0], [100.0 / 3, 0, 0], [200.0 / 3, 0, 0], [100, 0, 0]], dtype=float)
    left = ro._offset_sub_curve(curve, 0.0, 1.0, 8.0)
    assert left[0][2] == pytest.approx(8.0) and left[3][2] == pytest.approx(8.0)
    right = ro._offset_sub_curve(curve, 0.0, 1.0, -8.0)
    assert right[2][2] == pytest.approx(-8.0)
    # 回退：中心线 ± 宽/2 的法线偏移多边形，闭合、毫米精度、-0 归零。
    fallback = network.build_footprint([np.array([0.0, 0, 0.0]), np.array([100.0, 0, 0.0])], 16.0)
    assert fallback[0] == fallback[-1] and {z for _, z in fallback} == {-8.0, 8.0}
    assert fallback[0][0] == 0.0 and math.copysign(1.0, fallback[0][0]) == 1.0
    assert network.build_footprint([np.array([0.0, 0, 0.0])], 16.0) == []


# ---------------------------------------------------------------- 存档重建 --

SURFACE_KINDS = {"ROAD", "BEAUTIFICATION"}


def _signed_area(points):
    polygon = np.asarray(points, dtype=float)
    return 0.5 * float(np.sum(polygon[:-1, 0] * polygon[1:, 1] - polygon[1:, 0] * polygon[:-1, 1]))


def _build(save):
    return network.build(save, PrefabCatalog(save), CustomNames(save), {"city_name": "昭平"})


@pytest.fixture(scope="module", params=["zhaoping3", "zhaoping4"])
def outline_case(request, save_game, save_17_path):
    """两份存档：1.6.4f1（昭平 3）与 1.7.0f1（昭平 4）。"""
    if request.param == "zhaoping3":
        save = save_game
    else:
        if not save_17_path.is_file():
            pytest.skip(f"save fixture missing: {save_17_path}")
        from csmodernmap.cs2_offline import CokPackage, SaveGameData

        with CokPackage(save_17_path) as package:
            save = SaveGameData(package.entry("SaveGameData").data, cache_sections=4096)
    result = _build(save)
    return save, result


def _surface_records(result):
    return [n for n in result.payload["networks"] if n["kind"] in SURFACE_KINDS and n["width"] > 0]


def test_every_surface_network_has_a_closed_footprint(outline_case):
    _, result = outline_case
    records = _surface_records(result)
    assert records
    missing = [n["id"] for n in records if len((n.get("footprint") or {}).get("points", [])) < 4]
    assert missing == []
    for record in records:
        points = record["footprint"]["points"]
        assert points[0] == points[-1]
        for point in points:
            assert isinstance(point, list) and len(point) == 2
            assert all(math.isfinite(value) and value == round(value, 3) for value in point)
    counters = result.counters
    with_footprint = sum(1 for n in result.payload["networks"] if n.get("footprint"))
    assert counters["road_footprints"] + counters["road_footprints_fallback"] == with_footprint
    # 轨道类网络不生成 footprint（上游 IsSurfaceNetworkKind）。
    assert not any(n.get("footprint") for n in result.payload["networks"] if n["kind"] not in SURFACE_KINDS)


def test_footprint_counters_and_extension(outline_case):
    _, result = outline_case
    counters = result.counters
    assert counters["road_footprints_fallback"] == 0            # 两份存档上不需要回退
    summary = result.extensions["road_outline"]
    assert summary["source"] == "cs2-offline-reconstructed-v1"
    assert summary["footprints"] == counters["road_footprints"] > 0
    assert 0 < summary["extents_from_lanes"] <= summary["footprints"]
    assert summary["roundabout_ends"] > 0 and summary["roundabout_ends_degenerate"] == 0
    assert summary["skipped"] == {}
    codes = {issue.code for issue in result.issues._items}
    assert "ROAD_OUTLINE_RECONSTRUCTED" in codes


def test_footprint_lies_within_half_width_of_centreline(outline_case):
    """非环岛的直路：多边形各点到中心线的距离 ≈ 宽/2（外扩不超过节点转角带来的延伸）。"""
    save, result = outline_case
    outline = ro.RoadOutlineBuilder(save, PrefabCatalog(save))
    checked = tight = 0
    for record in _surface_records(result):
        edge = outline._edges.get(record["id"])
        # 急弯（匝道）的内侧偏移曲线会靠近中心线另一段，只检查近似直线（控制点离弦 ≤ 0.5 m）的边。
        if (edge is None or edge.start in outline._roundabout_nodes or edge.end in outline._roundabout_nodes
                or not ro.is_straight_line(edge.curve, 0.5)):
            continue
        centre = ro.bezier_positions(edge.curve, np.linspace(0.0, 1.0, 129))[:, [0, 2]]
        polygon = np.array(record["footprint"]["points"])
        distances = np.sqrt(((polygon[:, None, :] - centre[None, :, :]) ** 2).sum(axis=2)).min(axis=1)
        half = record["width"] / 2.0
        node_gap = max(float(np.linalg.norm(outline._node_pos[edge.start][[0, 2]] - edge.curve[0][[0, 2]])),
                       float(np.linalg.norm(outline._node_pos[edge.end][[0, 2]] - edge.curve[3][[0, 2]])))
        # 转角取到节点中心的直线：曲线端点离节点越远，多边形沿路延伸越多。
        assert distances.max() <= half + node_gap + 2.0, record["id"]
        checked += 1
        if node_gap < 0.01:
            assert half - 1.0 <= distances.max() <= half + 1.0, record["id"]
            tight += 1
    assert checked > 100 and tight > 50


def test_footprint_area_matches_width_on_straight_roads(outline_case):
    """直路上 |面积 / (中心线 XZ 长度) − 宽度| / 宽度 < 15%；全体（不含环岛端与短边）中位数误差 < 20%。

    上游的多边形经过节点中心：曲线端点不在节点位置时转角三角形会多出面积，短边占比很大，所以只对
    中心线长度 ≥ 30 m 的直路做 15% 的断言；实测（昭平 3）直路误差的中位数 < 0.5%、95 分位 < 6%。
    """
    save, result = outline_case
    outline = ro.RoadOutlineBuilder(save, PrefabCatalog(save))
    straight_errors, all_errors = [], []
    for record in _surface_records(result):
        edge = outline._edges.get(record["id"])
        if edge is None or edge.start in outline._roundabout_nodes or edge.end in outline._roundabout_nodes:
            continue
        ts = np.linspace(0.0, 1.0, 65)
        centre = ro.bezier_positions(edge.curve, ts)[:, [0, 2]]
        length = float(np.linalg.norm(np.diff(centre, axis=0), axis=1).sum())
        if length < 30.0:
            continue
        error = abs(_signed_area(record["footprint"]["points"])) / length / record["width"] - 1.0
        all_errors.append(error)
        if ro.is_straight_line(edge.curve, 0.01):
            straight_errors.append(error)
    assert len(straight_errors) > 100
    straight_errors = np.array(straight_errors)
    # 面积只会因为转角三角形而偏大（误差 ≥ 0）；直路 95 分位 < 15%。
    assert np.quantile(straight_errors, 0.95) < 0.15
    assert np.median(np.abs(straight_errors)) < 0.05
    assert np.median(np.abs(all_errors)) < 0.20


def test_roundabout_footprints_contain_inner_circle_arc(outline_case):
    save, result = outline_case
    outline = ro.RoadOutlineBuilder(save, PrefabCatalog(save))
    found = 0
    for record in _surface_records(result):
        edge = outline._edges.get(record["id"])
        if edge is None:
            continue
        for node in (edge.start, edge.end):
            if node not in outline._roundabout_nodes:
                continue
            info = outline.roundabout_node(node)
            centre = outline._node_pos[node][[0, 2]]
            polygon = np.array(record["footprint"]["points"])
            radii = np.linalg.norm(polygon - centre, axis=1)
            on_arc = np.flatnonzero(np.abs(radii - info.inner_radius) < 0.002)
            if len(on_arc) < 4:
                continue
            assert np.all(np.diff(on_arc) == 1)
            angles = np.arctan2(polygon[on_arc, 0] - centre[0], polygon[on_arc, 1] - centre[1])
            steps = np.abs(np.diff(np.unwrap(angles)))
            assert steps.max() < 0.8                      # 相邻点角度增量小
            assert steps.min() > 0.0
            found += 1
    assert found >= 2                                  # 至少一个环岛的多边形含内圈弧


def test_network_payload_validates_without_errors(outline_case):
    from csmodernmap.cmm.model import MapDocument

    _, result = outline_case
    payload = result.payload
    document = MapDocument.from_dict({
        "schema_version": "cmm1.1",
        "metadata": {"origin": {"game": "cs2", "exporter": "test", "source_name": "t"}},
        "sea_level": 0, "terrain": {}, "buildings": [], "districts": [], "stops": [],
        "transit_lines": [], "routes": [], "derived": {},
        "nodes": payload["nodes"], "networks": payload["networks"],
    })
    errors = [issue for issue in document.validate() if issue.severity == "error"]
    assert errors == []
    # 渲染器模型能读回 footprint（Vec2.from_dict 接受 [x, z]）。
    segment = next(n for n in document.networks if n.footprint is not None)
    assert len(segment.footprint.points) >= 4 and segment.footprint.points[0] == segment.footprint.points[-1]
