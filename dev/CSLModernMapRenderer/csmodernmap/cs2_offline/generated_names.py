"""游戏自动生成名称的离线复现（街道、区域、线路、车站、可生长建筑门牌）。

规则来自 Game.dll（1.7.0f1）的 IL（研究记录见 ``docs/maintenance/research/cs2-names.md``）：

- ``NameSystem.GetRenderedLabelName``：自定义名优先；否则 ``GetId`` = prefab 的
  ``Localization.m_LocalizationID``，若为 ``RandomLocalization`` 且实体带
  ``RandomLocalizationIndex``，则 ``"{key}:{m_Index}"``。索引已写入存档，因此结果与加载
  顺序、随机种子无关——街道/区域/线路/品牌名**完全可复现**。
- 线路：``Assets.ROUTE_NAME[<prefab 名>]`` 以 ``{NUMBER}``（``RouteNumber.m_Number``）格式化。
- 车站：有 ``Marker`` 的沿 ``Owner`` 链取所属建筑名；静态型为 ``{NUMBER} {ROAD}``。
- 可生长建筑：``{NUMBER} {ROAD}``，非住宅区有品牌时 ``{NAME}，{NUMBER} {ROAD}``；门牌号
  ``number = RoundToInt(dist / 8) * 2 + (奇侧 ? 1 : 2)``，dist 沿聚合体累加边长（省略弯道
  宽度修正与环岛修正，直路精确、急弯处可能相差 1～2 号）。

名称表来自游戏的 ``Locale.cok``（见 :mod:`csmodernmap.cs2_offline.locale`）。
"""
from __future__ import annotations

import argparse
import json
import math
import re
import struct
import sys
from collections import defaultdict

import numpy as np

from . import savegame as _sg
from .savegame import SaveGameData, short_name
from .prefabs import PrefabCatalog
from .names import CustomNames

DEFAULT_LOCALE_COK = r"D:\User App\Steam\steamapps\common\Cities Skylines II\Cities2_Data\Content\Game\Locale.cok"

# ---- IL 实测的常量 ----------------------------------------------------------------
# RandomLocalization prefab → 本地化组（prefab_lookup.py 从 resources.assets 读出）
AGGREGATE_KEYS = {
    "Street": "Assets.STREET_NAME", "Park Road": "Assets.STREET_NAME", "Alley": "Assets.ALLEY_NAME",
    "Highway": "Assets.HIGHWAY_NAME", "Bridge": "Assets.BRIDGE_NAME", "Dam": "Assets.DAM_NAME",
}
DISTRICT_KEYS = {"District Area": "Assets.DISTRICT_NAME"}
LEISURE_KEYS = {"ParkArea": "Assets.LEISURE_DISTRICT_NAME"}
ADDRESS_FORMAT = "Assets.ADDRESS_NAME_FORMAT"           # '{NUMBER} {ROAD}'
NAMED_ADDRESS_FORMAT = "Assets.NAMED_ADDRESS_NAME_FORMAT"  # '{NAME}, {NUMBER} {ROAD}'
NONE_INDEX = -1
RESIDENTIAL_AREA_TYPE = 1   # Game.Zones.AreaType.Residential（IL: m_AreaType == 1 → 不加品牌）

# 缓冲区元素宽度（IL：sizeof(T)）。flags=4 的缓冲区是逐实体交错的 [i32 n][n×T]，解析器
# （长度表+负载模型）无法解码，本原型用 raw_block 自行解析；不修改仓库文件。
BUFFER_FLAGS = {}


# ---- locale -----------------------------------------------------------------------
def read_7bit(d, i):
    n = shift = 0
    while True:
        b = d[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not (b & 0x80):
            return n, i
        shift += 7


def read_str(d, i):
    n, i = read_7bit(d, i)
    return d[i:i + n].decode("utf-8"), i + n


def parse_loc(d: bytes) -> dict:
    i = 2
    _lang, i = read_str(d, i)
    loc_id, i = read_str(d, i)
    _name, i = read_str(d, i)
    cnt = int.from_bytes(d[i:i + 4], "little"); i += 4
    entries = {}
    for _ in range(cnt):
        k, i = read_str(d, i)
        v, i = read_str(d, i)
        entries[k] = v
    n = int.from_bytes(d[i:i + 4], "little"); i += 4
    index_counts = {}
    for _ in range(n):
        k, i = read_str(d, i)
        index_counts[k] = int.from_bytes(d[i:i + 4], "little"); i += 4
    return {"localeId": loc_id, "entries": entries, "index_counts": index_counts}


def load_locale(cok_path: str, locale: str) -> dict:
    import zipfile
    with zipfile.ZipFile(cok_path) as z:
        return parse_loc(z.read(locale + ".loc"))


def format_message(fmt: str, args: dict) -> str:
    """UI 侧 names.FormattedName：{KEY} → 参数值（参数若是本地化 key 则先本地化）。"""
    return re.sub(r"\{([A-Z_]+)\}", lambda m: str(args.get(m.group(1), m.group(0))), fmt)


# ---- 几何 -----------------------------------------------------------------------
def bezier_point(p, t):
    u = 1.0 - t
    return u * u * u * p[0] + 3 * u * u * t * p[1] + 3 * u * t * t * p[2] + t * t * t * p[3]


def bezier_tangent(p, t):
    u = 1.0 - t
    return 3 * u * u * (p[1] - p[0]) + 6 * u * t * (p[2] - p[1]) + 3 * t * t * (p[3] - p[2])


def bezier_length(p, t0=0.0, t1=1.0, n=32):
    # Gauss-Legendre 风格的细分求和；游戏 MathUtils.Length 为数值积分，误差 < 1e-3 m
    ts = np.linspace(t0, t1, n + 1)
    pts = np.array([bezier_point(p, t) for t in ts])
    return float(np.sum(np.linalg.norm(np.diff(pts, axis=0), axis=1)))


def right(v):
    return np.array([v[1], -v[0]], dtype=float)


def fit_dtype(dtype, record_size: int):
    """按实际记录宽度补齐 'rest' 填充字段。"""
    if isinstance(dtype, str):
        dtype = [("v", dtype)]
    fields = [list(f) for f in dtype if f[0] != "rest"]
    used = sum(np.dtype([tuple(f)]).itemsize for f in fields)
    if used > record_size:
        raise ValueError(f"记录宽度 {record_size} 小于字段之和 {used}")
    if used < record_size:
        fields.append(["rest", f"V{record_size - used}"])
    return np.dtype([tuple(f) for f in fields])



def _memo(method):
    """记录函数按参数记忆化（同一存档重复调用直接返回缓存）。"""
    cache_name = "_memo_" + method.__name__

    def wrapper(self, *args, **kwargs):
        key = (args, tuple(sorted(kwargs.items())))
        cache = getattr(self, cache_name, None)
        if cache is None:
            cache = {}
            setattr(self, cache_name, cache)
        if key not in cache:
            result = method(self, *args, **kwargs)
            cache[key] = {entity: {**record, "name": (None if str(record.get("name", "")).startswith("Assets.")
                                                      else record.get("name"))}
                          for entity, record in result.items()}
        return cache[key]

    return wrapper

class NamesGenerator:
    def __init__(self, save: SaveGameData, locale: dict, fallback: dict, address: bool = True):
        self.save = save
        self.cat = PrefabCatalog(save)
        self.custom = CustomNames(save)
        self.locale = locale
        self.fallback = fallback
        self.address = address
        self._cache: dict[str, dict] = {}
        self.warnings = defaultdict(int)

    # -- 基础读取 -------------------------------------------------------------------
    @staticmethod
    def resolved(text: str | None) -> str | None:
        """名称表缺项时 localize 返回 key 原文；导出器不把未解析的 key 当作名称。"""
        if text is None or str(text).startswith("Assets."):
            return None
        return str(text)

    def localize(self, key: str) -> str:
        if not key:
            self.warnings["localize_none"] += 1
            return ""
        v = self.locale["entries"].get(key)
        if v is None:
            v = self.fallback["entries"].get(key)
            if v is not None:
                self.warnings["fallback_en"] += 1
        if v is None:
            self.warnings["missing:" + key.split(":")[0].split("[")[0]] += 1
            return key
        return v

    def table(self, component: str, dtype) -> dict[int, tuple]:
        """实体 → 组件记录（按需解码含该组件的原型）。"""
        if isinstance(dtype, str):
            dtype = [("v", dtype)]
        key = component + str(dtype)
        if key in self._cache:
            return self._cache[key]
        out = {}
        if self.save.has_component(component):
            for a in self.save.archetypes_with(component):
                block = self.save.archetype_block(a, component)
                if block is None or not block.decoded:
                    continue
                start = self.save.archetypes[a].entity_start
                if block.runs is not None:
                    # 共享组件（flags 8）：游程 (value, run) 展开
                    dt = fit_dtype(dtype, block.record_size)
                    row = 0
                    for value, run in block.runs:
                        rec = np.frombuffer(value, dtype=dt)[0]
                        for _ in range(run):
                            out[int(start + row)] = tuple(rec.tolist())
                            row += 1
                    continue
                if block.record_size == 0:
                    continue
                rec = np.frombuffer(block.data, dtype=fit_dtype(dtype, block.record_size))
                start = self.save.archetypes[a].entity_start
                rows = block.active_rows(self.save.archetypes[a].entity_count)
                for i, row in enumerate(rows):
                    out[int(start + row)] = tuple(rec[i].tolist())
        self._cache[key] = out
        return out

    def raw_block(self, a: int, component: str):
        """沿块链取出某组件的原始字节（不解码）；Empty 类型返回 None。"""
        arch = self.save.archetypes[a]
        target = self.save._component_index.get(component)
        if target is None or target not in arch.serializers:
            return None
        from .binary import Reader
        reader = Reader(self.save.section(3 + arch.index))
        for serializer in arch.serializers:
            ctype = self.save.component_types[serializer]
            if ctype.base == _sg.FLAG_EMPTY and not ctype.enableable:
                continue
            size = reader.i32()
            raw = reader.raw(size)
            if serializer == target:
                return raw
        return None

    def buffer(self, component: str, elem_dtype) -> dict[int, list]:
        """实体 → 缓冲区元素列表。
        flags=4：逐实体交错 [i32 n][n×T]（RandomLocalizationIndex / AggregateElement / Renter 实测）；
        flags=36：[i32 长度 × count][滤波负载]，交给解析器解码。"""
        key = "buf:" + component + str(elem_dtype)
        if key in self._cache:
            return self._cache[key]
        out = {}
        if self.save.has_component(component):
            ct = self.save.component(component)
            BUFFER_FLAGS[component] = (ct.base, ct.filtered, ct.enableable)
            itemsize = np.dtype(elem_dtype).itemsize
            for a in self.save.archetypes_with(component):
                arch = self.save.archetypes[a]
                if ct.base != 4:
                    block = self.save.archetype_block(a, component)
                    if block is None or not block.decoded or block.lengths is None:
                        continue
                    for row in range(arch.entity_count):
                        vals = block.elements(row, elem_dtype).tolist() if block.element_count(row) else []
                        out[int(arch.entity_start + row)] = [tuple(v) if isinstance(v, list) else v for v in vals]
                    continue
                raw = self.raw_block(a, component)
                if raw is None:
                    continue
                if ct.enableable:
                    raw = raw[(arch.entity_count + 7) // 8:]
                vals = struct.unpack("<%di" % (len(raw) // 4), raw)
                per = max(1, itemsize // 4)
                pos = 0
                for row in range(arch.entity_count):
                    n = vals[pos]; pos += 1
                    elems = []
                    for _ in range(n):
                        chunk = vals[pos:pos + per]; pos += per
                        elems.append(tuple(chunk) if per > 1 else chunk[0])
                    out[int(arch.entity_start + row)] = elems
                if pos != len(vals):
                    self.warnings["buffer_layout:" + component] += 1
        self._cache[key] = out
        return out

    def prefab_name(self, prefab_entity: int) -> str:
        return self.cat.name_of(prefab_entity)

    def prefab_info(self, prefab_entity: int):
        pid = self.cat.prefab_id_of(prefab_entity)
        if pid is None or not 0 <= pid < len(self.cat):
            return None
        return self.cat.entry(pid)

    def prefab_field(self, prefab_entity: int, component: str, dtype) -> tuple | None:
        pid = self.cat.prefab_id_of(prefab_entity)
        if pid is None:
            return None
        block = self.cat.component(pid, component)
        if block is None or not block.decoded or block.record_size == 0:
            return None
        rec = np.frombuffer(block.data, dtype=fit_dtype(dtype, block.record_size))
        row = self.cat.row_of(pid)
        return tuple(rec[row].tolist())

    def custom_name(self, entity: int) -> str:
        return self.custom.get(entity)

    # -- NameSystem.GetId ------------------------------------------------------------
    def get_id(self, entity: int, allow_random: bool = True) -> str | None:
        prefab = None
        pref = self.table("Game.Prefabs.PrefabRef", "<i4").get(entity)
        if pref is not None:
            prefab = pref[0]
            # 非 PlaceableZonedBuildingData 且有 SpawnableBuildingData → 取 m_ZonePrefab
            info = self.prefab_info(prefab)
            if info is not None and self.cat.has(self.cat.prefab_id_of(prefab), "Game.Prefabs.SpawnableBuildingData") \
                    and not self.cat.has(self.cat.prefab_id_of(prefab), "Game.Prefabs.PlaceableZonedBuildingData"):
                zp = self.prefab_field(prefab, "Game.Prefabs.SpawnableBuildingData", "<i4")
                if zp is not None and zp[0] != 0:
                    prefab = int(zp[0])
        # Localization 组件不随存档保存 → 由 prefab 名称按实测规则推导 key
        key = self.localization_key(prefab if prefab is not None else entity)
        if key is None:
            return None
        if allow_random:
            rli = self.buffer("Game.Common.RandomLocalizationIndex", "<i4").get(entity)
            if rli and self.is_random_key(key):
                idx = rli[0]
                if idx != NONE_INDEX:          # LocalizationUtils.AppendIndex
                    return f"{key}:{idx}"
        return key

    def localization_key(self, prefab_entity: int | None) -> str | None:
        """prefab 实体 → Localization/RandomLocalization.m_LocalizationID（规则见 NOTES Step4）。"""
        if prefab_entity is None:
            return None
        info = self.prefab_info(prefab_entity)
        if info is None:
            return None
        t, n = info.type_name, info.name
        if t == "AggregateNetPrefab":
            return AGGREGATE_KEYS.get(n)
        if t == "DistrictPrefab":
            return DISTRICT_KEYS.get(n)
        if t == "LeisureDistrictPrefab":
            return LEISURE_KEYS.get(n)
        if t == "MarkerObjectPrefab":
            return "Assets.CITY_NAME"
        if t == "CitizenPrefab":
            return "Assets.CITIZEN_NAME_MALE" if n == "CitizenMale" else "Assets.CITIZEN_NAME_FEMALE"
        if t in ("HouseholdPetPrefab", "AnimalPrefab"):
            return "Assets.ANIMAL_NAME_DOG"
        if self.cat.has(self.cat.prefab_id_of(prefab_entity), "Game.Prefabs.BrandData"):
            return f"Assets.NAME[{n}]"
        # 其它 prefab：Localization.m_LocalizationID = 'Assets.NAME[<prefab 名>]'（Locale 中 7327 条）
        return f"Assets.NAME[{n}]"

    @staticmethod
    def is_random_key(key: str) -> bool:
        base = key.split(":")[0]
        return base in ("Assets.STREET_NAME", "Assets.ALLEY_NAME", "Assets.HIGHWAY_NAME", "Assets.BRIDGE_NAME",
                        "Assets.DAM_NAME", "Assets.DISTRICT_NAME", "Assets.LEISURE_DISTRICT_NAME", "Assets.CITY_NAME",
                        "Assets.CITIZEN_NAME_MALE", "Assets.CITIZEN_NAME_FEMALE", "Assets.ANIMAL_NAME_DOG")

    def rendered_label(self, entity: int) -> str:
        """NameSystem.GetRenderedLabelName：自定义名优先，否则 GetId 本地化（查不到返回 key 本身）。"""
        c = self.custom_name(entity)
        if c:
            return c
        key = self.get_id(entity, True)
        if key is None:
            return ""
        if key in self.locale["entries"]:
            return self.locale["entries"][key]
        if key in self.fallback["entries"]:
            self.warnings["fallback_en"] += 1
            return self.fallback["entries"][key]
        return key

    # -- BuildingUtils.GetAddress -----------------------------------------------------
    def get_address(self, entity: int):
        """BuildingUtils.GetAddress 的离线近似。返回 (aggregate, number, dist) 或 None。
        已复刻：AggregateElement 顺序累加、反向判定、t=曲线位置、左右侧奇偶、RoundToInt(dist/8)*2。
        未复刻（缺数据/罕见）：cellWidth·angle 项（需 NetCompositionData 宽度）、环岛半径与首末端前脸修正。"""
        if not self.address:
            return None
        building = self.table("Game.Buildings.Building", [("road", "<i4"), ("t", "<f4"), ("rest", "V8")]).get(entity)
        if building is not None:
            edge, t_pos = int(building[0]), float(building[1])
        else:
            att = self.table("Game.Objects.Attached", [("parent", "<i4"), ("t", "<f4")]).get(entity)
            if att is None:
                return None
            edge, t_pos = int(att[0]), float(att[1])
        if edge == 0:
            return None
        elements_by_agg = self.buffer("Game.Net.AggregateElement", "<i4")
        if not hasattr(self, "_edge_to_agg"):
            # Game.Net.Aggregated / Composition 是 Empty 标签（不存数据）→ 由聚合体的元素表反查
            rev = {}
            for agg, lst in elements_by_agg.items():
                for e in lst:
                    rev.setdefault(int(e), int(agg))
            self._edge_to_agg = rev
        aggregate = self._edge_to_agg.get(edge)
        if aggregate is None:
            return None
        elements = elements_by_agg.get(aggregate) or []
        edges = self.table("Game.Net.Edge", [("start", "<i4"), ("end", "<i4")])
        curves = self.table("Game.Net.Curve", [("p", "<f4", (4, 3))])
        transforms = self.table("Game.Objects.Transform", [("pos", "<f4", 3), ("rot", "<f4", 4)])

        def geom(e):  # Composition 为 Empty 标签，边的几何即自身的 Curve
            return e, edges.get(e), curves.get(e)

        edge_len_cache = self._cache.setdefault("edge_len", {})

        def edge_length(g, bez):
            v = edge_len_cache.get(g)
            if v is None:
                v = bezier_length(np.array(bez[0], dtype=float)) if bez is not None else 0.0
                edge_len_cache[g] = v
            return v

        running = 0.0
        n = len(elements)
        for i, el in enumerate(elements):
            e = int(el)
            prev_len = running
            g, cur, bez = geom(e)
            edge_len = edge_length(g, bez)
            running = prev_len + edge_len
            first, last, target = i == 0, i == n - 1, e == edge
            if not (target or first or last) or cur is None:
                continue
            reversed_ = False
            if not first:
                _, pe, _ = geom(int(elements[i - 1]))
                if pe is not None and cur[1] == pe[1]:
                    reversed_ = True
                if not last:
                    _, ne, _ = geom(int(elements[i + 1]))
                    if ne is not None and (cur[0] == ne[0] or cur[0] == ne[1]):
                        reversed_ = True
            if not target:
                continue
            if bez is None:
                continue
            p = np.array(bez[0], dtype=float)
            t = min(1.0, max(0.0, t_pos if reversed_ else 1.0 - t_pos))
            dist = prev_len + edge_len * t
            tr = transforms.get(entity)
            side = True
            if tr is not None:
                pos = np.array(tr[0], dtype=float)[:2]
                pt = bezier_point(p, t_pos)[:2]
                tg = bezier_tangent(p, t_pos)[:2]
                nrm = np.linalg.norm(tg)
                if nrm > 1e-9:
                    side = (float(np.dot(right(tg / nrm), pos - pt)) > 0) == (not reversed_)
            number = int(np.around(dist / 8.0)) * 2 + (1 if side else 2)   # Mathf.RoundToInt：.5 取偶
            return aggregate, number, dist
        self.warnings["address_edge_not_in_aggregate"] += 1
        return None

    # -- 各类名称 -------------------------------------------------------------------
    @_memo
    def street_records(self) -> dict:
        out = {}
        for a in self.save.archetypes_with("Game.Net.Aggregate", "Game.Prefabs.PrefabRef"):
            arch = self.save.archetypes[a]
            pref = np.frombuffer(self.save.archetype_block(a, "Game.Prefabs.PrefabRef").data, "<i4")
            rli = self.buffer("Game.Common.RandomLocalizationIndex", "<i4")
            elems = self.buffer("Game.Net.AggregateElement", "<i4")
            for row in range(arch.entity_count):
                e = int(arch.entity_start + row)
                pinfo = self.prefab_info(int(pref[row]))
                idx = rli.get(e, [NONE_INDEX])[0] if e in rli else NONE_INDEX
                key = self.localization_key(int(pref[row]))
                named = key is not None and self.is_random_key(key)
                name_id = (key if idx == NONE_INDEX else f"{key}:{idx}") if named else None
                custom = self.custom_name(e)
                out[e] = {
                    "entity": e, "kind": "street", "named": named, "prefab": pinfo.name if pinfo else None,
                    "index": idx if named else None, "name_id": name_id,
                    "name": custom or (self.localize(name_id) if name_id else None),
                    "name_en": self.fallback["entries"].get(name_id) if name_id else None,
                    "custom": custom or None, "edge_count": len(elems.get(e, [])),
                }
        return out

    @_memo
    def district_records(self) -> dict:
        out = {}
        for a in self.save.archetypes_with("Game.Areas.District", "Game.Common.RandomLocalizationIndex"):
            arch = self.save.archetypes[a]
            pref = np.frombuffer(self.save.archetype_block(a, "Game.Prefabs.PrefabRef").data, "<i4")
            rli = self.buffer("Game.Common.RandomLocalizationIndex", "<i4")
            for row in range(arch.entity_count):
                e = int(arch.entity_start + row)
                pinfo = self.prefab_info(int(pref[row]))
                idx = rli.get(e, [NONE_INDEX])[0]
                key = self.localization_key(int(pref[row]))
                name_id = f"{key}:{idx}" if key else None
                custom = self.custom_name(e)
                out[e] = {"entity": e, "kind": "district", "prefab": pinfo.name if pinfo else None, "index": idx,
                          "name_id": name_id, "name": custom or (self.localize(name_id) if name_id else ""),
                          "name_en": self.fallback["entries"].get(name_id) if name_id else None, "custom": custom or None}
        return out

    @_memo
    def line_records(self) -> dict:
        out = {}
        for a in self.save.archetypes_with("Game.Routes.TransportLine", "Game.Prefabs.PrefabRef"):
            arch = self.save.archetypes[a]
            pref = np.frombuffer(self.save.archetype_block(a, "Game.Prefabs.PrefabRef").data, "<i4")
            rn_block = self.save.archetype_block(a, "Game.Routes.RouteNumber")
            numbers = np.frombuffer(rn_block.data, "<i4") if rn_block is not None and rn_block.decoded else None
            for row in range(arch.entity_count):
                e = int(arch.entity_start + row)
                pinfo = self.prefab_info(int(pref[row]))
                pname = pinfo.name if pinfo else "?"
                custom = self.custom_name(e)
                if numbers is not None:
                    num = int(numbers[row])
                    name_id = f"Assets.ROUTE_NAME[{pname}]"     # RoutePrefab.m_LocaleID + "[" + name + "]"
                    args = {"NUMBER": str(num)}
                    name = custom or format_message(self.localize(name_id), args)
                    name_en = format_message(self.fallback["entries"].get(name_id, name_id), args)
                else:
                    name_id = None
                    name = custom or f"{pname} "      # 无 RouteNumber → CustomName(GetPrefabName + " " + number)
                    name_en = name
                out[e] = {"entity": e, "kind": "line", "prefab": pname, "number": int(numbers[row]) if numbers is not None else None,
                          "name_id": name_id, "name": name, "name_en": name_en, "custom": custom or None}
        return out

    @_memo
    def stop_records(self) -> dict:
        out = {}
        owners = self.table("Game.Common.Owner", "<i4")
        for a in self.save.archetypes_with("Game.Routes.TransportStop"):
            comps = set(save_comp_names(self.save, a))
            if "Game.Objects.OutsideConnection" in comps or "Game.Routes.BicycleParking" in comps:
                continue
            arch = self.save.archetypes[a]
            # HasComponent<Marker>：Marker 是 Empty 标签，原型含该类型即为 true（可启用类型才看启用位）
            marker_block = self.save.archetype_block(a, "Game.Objects.Marker") if "Game.Objects.Marker" in comps else None
            marker_type = self.save.component("Game.Objects.Marker") if "Game.Objects.Marker" in comps else None

            def marker_on(row):
                if "Game.Objects.Marker" not in comps:
                    return False
                if marker_type.enableable and marker_block is not None and marker_block.enabled is not None:
                    return bool(marker_block.enabled[row])
                return True

            for row in range(arch.entity_count):
                e = int(arch.entity_start + row)
                custom = self.custom_name(e)
                rec = {"entity": e, "kind": "stop", "custom": custom or None, "name_id": None, "name": None, "name_en": None}
                if marker_on(row):                         # GetMarkerTransportStopName：沿 Owner 向上 ≤8 层
                    cur = e
                    key = None
                    for _ in range(8):
                        o = owners.get(cur)
                        if o is None:
                            break
                        cur = int(o[0])
                    key = self.get_id(cur, True)
                    rec.update({"name_id": key, "name": custom or self.localize(key) if key else custom,
                                "name_en": self.fallback["entries"].get(key) if key else None, "via": "owner"})
                else:                                       # GetStaticTransportStopName
                    addr = self.get_address(e)
                    if addr is None:
                        key = self.get_id(e, True)
                        rec.update({"name_id": key, "name": custom or self.localize(key) if key else custom,
                                    "name_en": self.fallback["entries"].get(key) if key else None, "via": "id"})
                    else:
                        road, number, dist = addr
                        rc = self.custom_name(road)
                        road_id = rc or self.get_id(road, True)
                        road_name = self.resolved(rc or self.localize(road_id))
                        if road_name is None:
                            out[e] = rec
                            continue
                        args = {"NUMBER": str(number), "ROAD": road_name}
                        args_en = {"NUMBER": str(number), "ROAD": self.fallback["entries"].get(road_id, road_id)}
                        rec.update({"name_id": ADDRESS_FORMAT, "road": road, "number": number, "dist": round(dist, 2),
                                    "road_name_id": None if rc else road_id,
                                    "name": custom or format_message(self.localize(ADDRESS_FORMAT), args),
                                    "name_en": format_message(self.fallback["entries"][ADDRESS_FORMAT], args_en), "via": "address"})
                out[e] = rec
        return out

    @_memo
    def building_records(self, all_buildings: bool = False, limit: int | None = None) -> dict:
        out = {}
        buildings = self.table("Game.Buildings.Building", [("road", "<i4"), ("t", "<f4"), ("rest", "V8")])
        companies = self.table("Game.Companies.CompanyData", [("seed", "<u4"), ("brand", "<i4"), ("rest", "V64")])
        for e in buildings:
            if limit is not None and len(out) >= limit:
                break
            arch = self.save.archetype_of(e)
            comps = save_comp_names(self.save, arch)
            if "Game.Prefabs.PrefabRef" not in comps:
                continue
            pref = self.table("Game.Prefabs.PrefabRef", "<i4").get(e)
            if pref is None:
                continue
            pid = self.cat.prefab_id_of(int(pref[0]))
            if pid is None:
                continue
            spawnable = self.cat.has(pid, "Game.Prefabs.SpawnableBuildingData")
            placeable = self.cat.has(pid, "Game.Prefabs.PlaceableZonedBuildingData")
            if not spawnable and not all_buildings:
                continue
            custom = self.custom_name(e)
            rec = {"entity": e, "kind": "building", "prefab": self.cat.entry(pid).name, "spawnable": spawnable,
                   "custom": custom or None}
            if not spawnable and placeable:
                #GetName：PlaceableZonedBuilding → 不走 GetSpawnableBuildingName，走通用 GetId(building)
                key = self.get_id(e, True)
                rec.update({"name_id": key, "name": custom or self.localize(key) if key else custom, "via": "id"})
                out[e] = rec
                continue
            addr = self.get_address(e)
            if addr is None:
                key = self.get_id(e, True)
                rec.update({"name_id": key, "name": custom or self.localize(key) if key else custom, "via": "id"})
                out[e] = rec
                continue
            road, number, dist = addr
            rc = self.custom_name(road)
            road_id = rc or self.get_id(road, True)
            road_name = self.resolved(rc or self.localize(road_id))
            if road_name is None:
                rec["via"] = "unresolved-road"
                out[e] = rec
                continue
            brand_id = None
            zp = self.prefab_field(int(pref[0]), "Game.Prefabs.SpawnableBuildingData", "<i4")
            if zp is not None and int(zp[0]) != 0:
                area_type = self.prefab_field(int(zp[0]), "Game.Prefabs.ZoneData", [("zt", "<i2"), ("at", "<i2")])
                if area_type is not None and int(area_type[1]) != RESIDENTIAL_AREA_TYPE:
                    brand_id = self.get_brand_id(e, companies)
            if brand_id and self.resolved(self.localize(brand_id)):
                args = {"NAME": self.localize(brand_id), "NUMBER": str(number), "ROAD": road_name}
                args_en = {"NAME": self.fallback["entries"].get(brand_id, brand_id), "NUMBER": str(number),
                           "ROAD": self.fallback["entries"].get(road_id, road_id)}
                fmt = NAMED_ADDRESS_FORMAT
            else:
                args = {"NUMBER": str(number), "ROAD": road_name}
                args_en = {"NUMBER": str(number), "ROAD": self.fallback["entries"].get(road_id, road_id)}
                fmt = ADDRESS_FORMAT
            rec.update({"name_id": fmt, "road": road, "number": number, "dist": round(dist, 2), "brand_id": brand_id,
                        "road_name_id": None if rc else road_id,
                        "name": custom or format_message(self.localize(fmt), args),
                        "name_en": format_message(self.fallback["entries"][fmt], args_en), "via": "address"})
            out[e] = rec
        return out

    def get_brand_id(self, building: int, companies) -> str | None:
        """GetBrandId：遍历 building.Renter（Renter 为 Empty 标签，运行时由 PropertyRenter 反向重建）→
        租户 CompanyData.m_Brand → 品牌 prefab 的 GetId。"""
        if not hasattr(self, "_building_to_renters"):
            pr = self.table("Game.Buildings.PropertyRenter", [("property", "<i4"), ("rest", "V8")])
            rev = defaultdict(list)
            for company, rec in pr.items():
                rev[int(rec[0])].append(company)
            self._building_to_renters = rev
        for r in self._building_to_renters.get(building, []):
            cd = companies.get(int(r))
            if cd is None:
                continue
            brand = int(cd[1])
            if brand != 0:
                return self.get_id(brand, True)
        return None


    def edge_streets(self) -> dict:
        """边实体 → 所属街道聚合体的记录（``AggregateElement`` 反查；``Aggregated`` 是空标签）。"""
        if hasattr(self, "_edge_streets"):
            return self._edge_streets
        streets = self.street_records()
        elems = self.buffer("Game.Net.AggregateElement", "<i4")
        out = {}
        for aggregate, record in streets.items():
            if not record["name"]:
                continue
            for edge in elems.get(aggregate, ()):
                out.setdefault(int(edge), record)
        self._edge_streets = out
        return out


def save_comp_names(save: SaveGameData, a: int) -> list[str]:
    arch = save.archetypes[a]
    return [save.component_types[i].name for i in arch.component_indices()]
