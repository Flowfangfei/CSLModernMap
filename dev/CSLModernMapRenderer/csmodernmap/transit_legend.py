"""公共交通图的线路配色与图注。

- :func:`assign_distinct_colors`：存档里同一类型的多条线路可能使用同一种颜色（例如两条地铁线
  都是绿色）。``auto`` 模式下只给"与其它线路同色"的线路分配标准色板里的颜色，按线路名中的
  序号排序（地铁1号线、地铁2号线……），其余线路保持玩家设定的颜色。
- :func:`draw_legend`：在成图上绘制图注（色块 + 线路名 + 站数），自动放在画面内容最少的角。
"""
from __future__ import annotations

import re

from PIL import Image, ImageDraw

#: 地铁标准色板：红、蓝、绿、橙、紫、青、洋红、棕（与明亮底图对比明显）。
PALETTE = ("#E4002B", "#0072CE", "#00A650", "#F7941D", "#8E44AD", "#00A8A8", "#C2185B", "#6D4C41")

_DEFAULT_TYPE_COLORS = {"Metro": "#E4002B", "Train": "#5B6270", "Ship": "#2E86C1", "Tram": "#C0392B",
                        "Bus": "#D35400", "Monorail": "#16A085", "Ferry": "#2E86C1"}
_CORNERS = ("top-left", "top-right", "bottom-right", "bottom-left")


def _line_number(name: str) -> tuple[int, str]:
    digits = re.findall(r"\d+", name or "")
    return (int(digits[0]) if digits else 10 ** 6, name or "")


def _as_hex(color) -> str | None:
    """``user_color``（0–255 的 RGBA/RGB 序列）→ ``#rrggbb``。"""
    if not color:
        return None
    try:
        values = [int(round(float(v))) for v in color][:3]
    except (TypeError, ValueError):
        return None
    if len(values) < 3 or max(values) > 255 or min(values) < 0:
        return None
    return "#%02X%02X%02X" % tuple(values)


def line_color(line, style=None) -> str:
    """线路的显示颜色：玩家设定色 → 主题中该类型的颜色 → 默认色。"""
    hex_color = _as_hex(getattr(line, "user_color", None))
    if hex_color:
        return hex_color
    kind = str(getattr(line, "kind", "") or "")
    try:
        type_cfgs = ((style.data.get("transports") or {}).get("types") or {})
        cfg = type_cfgs.get(kind) or type_cfgs.get(kind.title()) or {}
        if cfg.get("color"):
            return str(cfg["color"])
    except (AttributeError, TypeError):
        pass
    return _DEFAULT_TYPE_COLORS.get(kind) or _DEFAULT_TYPE_COLORS.get(kind.title(), "#5B6270")


def _rgb(hex_color: str) -> tuple[int, int, int, int]:
    value = hex_color.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16), 255


def assign_distinct_colors(lines, mode: str = "auto") -> list:
    """返回颜色被改动的线路列表（``lines`` 为将要绘制的 ``TransitLine``）。"""
    lines = list(lines)
    if mode == "off" or not lines:
        return []
    changed: list = []
    if mode == "on":
        # 全部线路按序号依次使用色板（已有独有颜色的线路也重新分配，保证互相区分）。
        used: set[str] = set()
        for index, line in enumerate(sorted(lines, key=lambda item: _line_number(item.name))):
            color = next((c for c in PALETTE if c.lower() not in used), PALETTE[index % len(PALETTE)])
            used.add(color.lower())
            line.user_color = list(_rgb(color))
            changed.append(line)
        return changed
    by_color: dict[str, list] = {}
    for line in lines:
        by_color.setdefault(line_color(line).lower(), []).append(line)
    used = {color for color in by_color if len(by_color[color]) == 1}
    for color, group in by_color.items():
        if len(group) < 2:
            continue
        for line in sorted(group, key=lambda item: _line_number(item.name)):
            palette_color = next((c for c in PALETTE if c.lower() not in used), None)
            if palette_color is None:
                break
            used.add(palette_color.lower())
            line.user_color = list(_rgb(palette_color))
            changed.append(line)
    return changed


def station_count(line, routes) -> int:
    """线路经停的不同站点数（各条路线的站序列取并集）。"""
    stops: set = set()
    for route in routes or ():
        if getattr(route, "line_id", None) != line.id:
            continue
        stops.update(int(stop) for stop in (getattr(route, "stop_ids", None) or ()))
    return len(stops)


def _busy_fraction(img: Image.Image, box: tuple[int, int, int, int]) -> float:
    region = img.crop(box).convert("RGB")
    small = region.resize((max(1, region.width // 8), max(1, region.height // 8)))
    pixels = small.getdata()
    ink = 0
    for r, g, b in pixels:
        saturation = max(r, g, b) - min(r, g, b)
        if saturation > 48 or (r + g + b) / 3 < 150:
            ink += 1
    return ink / max(1, len(pixels))


def draw_legend(img: Image.Image, entries, *, corner: str = "auto", title: str = "图例",
                style=None) -> tuple[int, int, int, int]:
    """在 ``img``（就地修改）上绘制图注，返回图注的像素边界。

    ``entries``：``(line, routes)`` 序列；线路颜色取 :func:`line_color`。
    ``corner`` 为 ``auto`` 时选择内容最少的角（左下角有水印，排在最后）。
    """
    if not entries:
        return (0, 0, 0, 0)
    from .fonts import load_pillow_font

    scale = max(1.0, img.width / 4096.0)
    pad = int(30 * scale)
    row_h = int(62 * scale)
    swatch_w, swatch_h = int(76 * scale), int(16 * scale)
    gap = int(18 * scale)
    title_size, text_size = int(40 * scale), int(34 * scale)
    title_font = load_pillow_font(title_size, bold=True, text=title)
    text_font = load_pillow_font(text_size, text="".join(line.name for line, _ in entries) + "站0123456789")
    rows = []
    for line, routes in entries:
        name = str(line.name or "").strip() or f"线路 {line.id}"
        count = station_count(line, routes)
        label = f"{name}  ({count} 站)" if count else name
        rows.append((line_color(line, style), label))
    text_w = max((text_font.getlength(label) for _, label in rows), default=0)
    box_w = int(pad * 2 + swatch_w + gap + text_w)
    box_h = int(pad * 2 + title_size * 1.4 + row_h * len(rows))
    margin = int(36 * scale)
    width, height = img.size
    positions = {
        "top-left": (margin, margin),
        "top-right": (width - box_w - margin, margin),
        "bottom-right": (width - box_w - margin, height - box_h - margin),
        "bottom-left": (margin, height - box_h - margin),
    }
    if corner == "auto":
        order = sorted(_CORNERS, key=lambda name: (_busy_fraction(img, (
            positions[name][0], positions[name][1],
            min(width, positions[name][0] + box_w), min(height, positions[name][1] + box_h))), _CORNERS.index(name)))
        corner = order[0]
    x0, y0 = positions.get(corner, positions["top-left"])
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    radius = int(18 * scale)
    draw.rounded_rectangle((x0, y0, x0 + box_w, y0 + box_h), radius=radius,
                           fill=(255, 255, 255, 238), outline=(120, 128, 140, 200), width=max(2, int(2 * scale)))
    y = y0 + pad
    draw.text((x0 + pad, y), title, font=title_font, fill=(38, 44, 56, 255))
    y += int(title_size * 1.4)
    for color, label in rows:
        r, g, b, _ = _rgb(color)
        draw.rounded_rectangle((x0 + pad, y + (row_h - swatch_h) // 2, x0 + pad + swatch_w, y + (row_h + swatch_h) // 2),
                               radius=max(2, swatch_h // 2), fill=(r, g, b, 255))
        draw.text((x0 + pad + swatch_w + gap, y + (row_h - text_size) // 2 - int(2 * scale)), label,
                  font=text_font, fill=(38, 44, 56, 255))
        y += row_h
    img.alpha_composite(overlay) if img.mode == "RGBA" else img.paste(Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB"))
    return (x0, y0, x0 + box_w, y0 + box_h)
