"""Transit legend: distinct line colours and legend box for the transit map."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image

from csmodernmap import transit_legend


def line(id_, name, color=None, kind="METRO"):
    return SimpleNamespace(id=id_, name=name, kind=kind, user_color=list(color) if color else [])


def test_auto_mode_recolours_only_lines_that_share_a_colour():
    red, blue = line(1, "地铁1号线", (84, 192, 35, 255)), line(2, "地铁2号线", (84, 192, 35, 255))
    keep = line(3, "地铁3号线", (10, 20, 30, 255))
    changed = transit_legend.assign_distinct_colors([red, blue, keep], "auto")
    assert {item.id for item in changed} == {1, 2}
    assert transit_legend.line_color(red).upper() == transit_legend.PALETTE[0]
    assert transit_legend.line_color(blue).upper() == transit_legend.PALETTE[1]
    assert transit_legend.line_color(keep) == "#0A141E"           # 独有颜色保持不变
    assert transit_legend.line_color(red) != transit_legend.line_color(blue)


def test_auto_mode_leaves_unique_colours_and_respects_numbering():
    second = line(7, "地铁 2号线", (1, 2, 3, 255))
    first = line(8, "地铁 1号线", (1, 2, 3, 255))
    tenth = line(9, "地铁 10号线", (1, 2, 3, 255))
    transit_legend.assign_distinct_colors([tenth, second, first], "auto")
    colours = [transit_legend.line_color(item) for item in (first, second, tenth)]
    assert colours == [c.upper() for c in transit_legend.PALETTE[:3]]   # 1、2、10 号线依次取色板


def test_on_and_off_modes():
    a, b = line(1, "A", (200, 0, 0, 255)), line(2, "B", (0, 0, 200, 255))
    assert transit_legend.assign_distinct_colors([a, b], "off") == [] and a.user_color == [200, 0, 0, 255]
    assert {item.id for item in transit_legend.assign_distinct_colors([a, b], "on")} == {1, 2}
    assert transit_legend.line_color(a) != transit_legend.line_color(b)


def test_line_colour_falls_back_to_style_then_default():
    assert transit_legend.line_color(line(1, "x")) == transit_legend.PALETTE[0]        # Metro 默认红
    assert transit_legend.line_color(line(1, "x", kind="TRAIN")) == "#5B6270"
    style = SimpleNamespace(data={"transports": {"types": {"SHIP": {"color": "#123456"}}}})
    assert transit_legend.line_color(line(1, "x", kind="SHIP"), style) == "#123456"
    assert transit_legend.line_color(line(1, "x", color="bad")) == transit_legend.PALETTE[0]   # 非法颜色回退


def test_station_count_unions_route_stops():
    routes = [SimpleNamespace(line_id=1, stop_ids=[5, 6, 7]), SimpleNamespace(line_id=1, stop_ids=[7, 8]),
              SimpleNamespace(line_id=2, stop_ids=[9])]
    assert transit_legend.station_count(line(1, "A"), routes) == 4                   # 5、6、7、8


def test_legend_is_drawn_with_swatch_rows_and_returns_its_box():
    image = Image.new("RGB", (1200, 900), (246, 247, 249))
    a, b = line(1, "地铁1号线", (228, 0, 43, 255)), line(2, "地铁2号线", (0, 114, 206, 255))
    box = transit_legend.draw_legend(image, [(a, []), (b, [])], corner="top-left", title="图例")
    assert box[0] >= 0 and box[1] >= 0 and box[2] <= image.width and box[3] <= image.height and box[2] > box[0]
    pixels = image.load()
    colours = {pixels[x, y] for y in range(box[1], box[3]) for x in range(box[0], box[2])}
    assert (228, 0, 43) in colours and (0, 114, 206) in colours                      # 两个色块
    assert (38, 44, 56) in colours                                                    # 标题与文字


def test_auto_corner_avoids_content_and_watermark_corner_is_last():
    image = Image.new("RGB", (1600, 1600), (246, 247, 249))
    for x in range(40, 900):                        # 左上角画一条深色线
        for y in range(60, 70):
            image.putpixel((x, y), (20, 20, 20))
    entry = (line(1, "地铁1号线", (228, 0, 43, 255)), [])
    box = transit_legend.draw_legend(image.copy(), [entry], corner="auto")
    assert box[0] > 1600 // 2                                                        # 避开左上角 → 右侧
    assert box == transit_legend.draw_legend(image.copy(), [entry], corner="top-right")
    empty = Image.new("RGB", (1600, 1600), (246, 247, 249))
    assert transit_legend.draw_legend(empty.copy(), [entry], corner="auto")[1] < 1600 // 2   # 空图取左上角
    assert transit_legend.draw_legend(empty, [], corner="auto") == (0, 0, 0, 0)


@pytest.mark.parametrize("mode", ["RGBA", "RGB"])
def test_legend_supports_rgba_and_rgb_images(mode):
    image = Image.new(mode, (800, 800))
    box = transit_legend.draw_legend(image, [(line(3, "地铁3号线", (0, 166, 80, 255)), [])], corner="bottom-right")
    assert box[3] == 800 - 36 and box[2] == 800 - 36 and image.mode == mode
