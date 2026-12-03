"""Offline Prefab catalog extractor for Cities: Skylines II (no game launch, pure Python).

Sources
  A) <game>/Cities2_Data/resources.assets          Unity ScriptableObjects (Game.Prefabs.*), no TypeTree -> layouts
                                                    reconstructed from Game.dll metadata (unity_mb.py)
  B) *.cok content packages (Prefabs_*.cok, PDX mods) Odin binary .Prefab entries (odin_binary.py)
  C) PrefabsMap / UnityObjectsMap UnityObjectsMap objects inside resources.assets -> 'UnityGUID:' keys

Outputs (in --out dir)
  prefabs.json     full records: every PrefabBase-derived object with resolved components
  summary.json     per-prefab derived fields the CSLModernMap exporter needs
  unityguid_map.json  UnityGUID -> (script, name, path_id)
  stats.json       counters

Usage:  python extract_prefabs.py [--out catalog] [--skip-cok] [--cok <path>]...
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
import zipfile

import UnityPy

import dnhelp
from unity_mb import MetaModel, UnityMBReader, Prim, Bool, Str, Enum, PPtr, Arr, Struct, Skip
import odin_binary
from odin_binary import Node, PrimitiveArrayValue, ExternalRef, InternalRef

#: 默认游戏目录可被 --game-dir 覆盖；PDX 模组缓存可被 --pdx-mods 覆盖。
GAME = os.environ.get("CS2_GAME_DIR") or r"D:\User App\Steam\steamapps\common\Cities Skylines II"
DATA = GAME + r"\Cities2_Data"
CONTENT = DATA + r"\Content\Game"
PDX_MODS = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "..", "LocalLow",
                        "Colossal Order", "Cities Skylines II", ".cache", "Mods", "pdx_mods")

# ----------------------------------------------------------------------------
# enum tables (verified from Game.dll Constant table; see notes/game_prefab_types.txt)
# ----------------------------------------------------------------------------
ENUMS = {
    "Game.City.CityService": {0: "Communications", 1: "Districts", 2: "Education", 3: "Electricity", 4: "FireAndRescue",
                              5: "GarbageManagement", 6: "HealthcareAndDeathcare", 7: "Landscaping", 8: "ParksAndRecreation",
                              9: "PoliceAndAdministration", 10: "Roads", 11: "Transportation", 12: "WaterAndSewage", 13: "Zones"},
    "Game.Prefabs.TransportType": {-1: "None", 0: "Bus", 1: "Train", 2: "Taxi", 3: "Tram", 4: "Ship", 5: "Post", 6: "Helicopter",
                                   7: "Airplane", 8: "Subway", 9: "Rocket", 10: "Work", 11: "Ferry", 12: "Bicycle", 13: "Car"},
    "Game.Net.RoadTypes": {0: "None", 1: "Car", 2: "Watercraft", 4: "Helicopter", 8: "Airplane", 16: "Bicycle"},
    "Game.Net.TrackTypes": {0: "None", 1: "Train", 2: "Tram", 4: "Subway"},
    "Game.Prefabs.LaneFlags": {1: "Invert", 2: "Slave", 4: "Master", 8: "Road", 16: "Pedestrian", 32: "Parking", 64: "Track",
                               128: "Twoway", 256: "DisconnectedStart", 512: "DisconnectedEnd", 1024: "Secondary", 2048: "Utility",
                               4096: "Underground", 8192: "CrossRoad", 16384: "PublicOnly", 32768: "OnWater", 65536: "Virtual",
                               131072: "FindAnchor", 262144: "LeftLimit", 524288: "RightLimit", 1048576: "ParkingLeft",
                               2097152: "ParkingRight", 4194304: "HasAuxiliary", 8388608: "EvenSpacing", 16777216: "PseudoRandom",
                               33554432: "BicyclesOnly", 67108864: "TrackFlow"},
    "Game.Prefabs.CompositionState": {1: "BlockUTurn", 2: "ExclusiveGround", 4: "HasSurface", 8: "HasForwardRoadLanes",
                                      16: "SeparatedCarriageways", 32: "HasPedestrianLanes", 64: "HasBackwardRoadLanes",
                                      128: "HasForwardTrackLanes", 256: "HasBackwardTrackLanes", 512: "Asymmetric", 1024: "Marker",
                                      2048: "BlockZone", 4096: "Multilane", 8192: "LowerToTerrain", 16384: "RaiseToTerrain",
                                      32768: "NoSubCollisions", 65536: "Airspace", 131072: "HalfLength", 262144: "Hidden"},
    "Game.Prefabs.CompositionFlags.General": {1: "Node", 2: "Edge", 4: "Invert", 8: "Flip", 16: "DeadEnd", 32: "Intersection",
                                              64: "Roundabout", 128: "LevelCrossing", 256: "Crosswalk", 512: "MedianBreak",
                                              1024: "TrafficLights", 2048: "Spillway", 4096: "Opening", 8192: "Front", 16384: "Back",
                                              65536: "Elevated", 131072: "Tunnel", 262144: "MiddlePlatform", 524288: "WideMedian",
                                              1048576: "PrimaryMiddleBeautification", 2097152: "SecondaryMiddleBeautification",
                                              33554432: "Pavement", 67108864: "Gravel", 134217728: "Tiles", 268435456: "Lighting",
                                              536870912: "Inside", 1073741824: "StyleBreak", 32768: "RemoveTrafficLights",
                                              4194304: "FixedNodeSize", 8388608: "StraightNodeEnd", 16777216: "AllWayStop"},
    "Game.Prefabs.RoadFlags": {1: "EnableZoning", 2: "SeparatedCarriageways", 4: "PreferTrafficLights", 8: "DefaultIsForward",
                               16: "UseHighwayRules", 32: "DefaultIsBackward", 64: "HasStreetLights"},
    "Game.Prefabs.TaxiwayFlags": {1: "Runway", 2: "Airspace"},
    "Game.Prefabs.NetPieceLayer": {0: "Surface", 1: "Bottom", 2: "Top", 3: "Side"},
    "Game.Zones.AreaType": {0: "Residential", 1: "Commercial", 2: "Industrial", 3: "Special"},
    "Game.Prefabs.ZoneFlags": {1: "SupportNarrow", 2: "SupportLeftCorner", 4: "SupportRightCorner", 8: "Office"},
}


def flag_names(table: dict, value: int) -> list[str]:
    return [n for v, n in table.items() if v and (value & v) == v] if value else []


# ----------------------------------------------------------------------------
# Part A: Unity resources.assets
# ----------------------------------------------------------------------------
class UnityCatalog:
    def __init__(self):
        self.model = MetaModel()
        self.objects: dict[int, dict] = {}      # path_id -> {script, name, fields}
        self.by_script_name: dict[tuple[str, str], list[int]] = collections.defaultdict(list)
        self.script_base: dict[str, list[str]] = {}
        self.prefabs_map: dict[str, int] = {}   # UnityGUID -> path_id
        self.unity_objects_map: dict[str, int] = {}
        self.errors: dict[str, int] = collections.Counter()

    def is_prefab_script(self, script: str) -> bool:
        if script not in self.script_base:
            self.script_base[script] = self.model.base_chain(script)
        return "Game.Prefabs.PrefabBase" in self.script_base[script]

    def short(self, script: str) -> str:
        return script.rsplit(".", 1)[-1]

    def load(self):
        t0 = time.time()
        env = UnityPy.load(DATA + r"\resources.assets")
        genv = UnityPy.load(DATA + r"\globalgamemanagers.assets")
        scripts = {}
        for o in genv.objects:
            if o.type.name == "MonoScript":
                d = o.read(check_read=False)
                ns = getattr(d, "m_Namespace", "") or ""
                scripts[o.path_id] = f"{ns}.{d.m_ClassName}" if ns else str(d.m_ClassName)
        n = 0
        for o in env.objects:
            if o.type.name != "MonoBehaviour":
                continue
            d = o.read(check_read=False)
            script = scripts.get(d.m_Script.m_PathID)
            if script is None:
                continue
            keep = script.startswith("Game.Prefabs.") or script in (
                "Colossal.IO.AssetDatabase.UnityObjectsMap", "Colossal.IO.AssetDatabase.AssetDatabaseResources")
            if not keep:
                continue
            if script in ("Game.Prefabs.EffectPrefab",):
                continue  # effect-only; not needed
            raw = o.get_raw_data()
            try:
                r = UnityMBReader(raw, self.model)
                fields = r.read_mono_behaviour(script)
                if r.pos != len(raw) and not (len(raw) - r.pos < 4 and not any(raw[r.pos:])):
                    self.errors[f"layout-mismatch:{script}"] += 1
                    continue
            except Exception as e:
                self.errors[f"parse-fail:{script}"] += 1
                continue
            rec = {"script": script, "name": fields.pop("m_Name"), "fields": fields}
            self.objects[o.path_id] = rec
            self.by_script_name[(self.short(script), rec["name"])].append(o.path_id)
            if script == "Colossal.IO.AssetDatabase.UnityObjectsMap":
                keys, vals = fields["m_Keys"], fields["m_Values"]
                target = self.prefabs_map if rec["name"] == "PrefabsMap" else self.unity_objects_map
                for k, v in zip(keys, vals):
                    if isinstance(v, tuple) and len(v) == 3:
                        target[k] = v[2]
            n += 1
        print(f"[unity] parsed {n} objects ({len(self.objects)}) in {time.time() - t0:.1f}s; errors={dict(self.errors)}")
        print(f"[unity] PrefabsMap entries={len(self.prefabs_map)} UnityObjectsMap entries={len(self.unity_objects_map)}")

    # ---- reference resolution ----
    def resolve_pptr(self, v, depth=0):
        """PPtr tuple -> {'$ref': 'Script:Name'} or {'$path_id': n} if unresolved, or None."""
        if not (isinstance(v, tuple) and len(v) == 3 and v[0] == "PPtr"):
            return v
        fid, pid = v[1], v[2]
        if pid == 0 and fid == 0:
            return None
        rec = self.objects.get(pid)
        if rec is None:
            return {"$ext": f"{fid}:{pid}"}
        return {"$ref": f"{self.short(rec['script'])}:{rec['name']}", "path_id": pid}

    def resolve_fields(self, fields, depth=0):
        out = {}
        for k, v in fields.items():
            out[k] = self.resolve_value(v, depth)
        return out

    def resolve_value(self, v, depth=0):
        if isinstance(v, tuple):
            return self.resolve_pptr(v)
        if isinstance(v, list):
            return [self.resolve_value(x, depth) for x in v]
        if isinstance(v, dict):
            return {k: self.resolve_value(x, depth) for k, x in v.items()}
        return v

    def record_for(self, path_id: int, with_components=True, seen=None) -> dict | None:
        rec = self.objects.get(path_id)
        if rec is None:
            return None
        fields = self.resolve_fields(rec["fields"])
        out = {"type": self.short(rec["script"]), "script": rec["script"], "name": rec["name"], "source": "resources.assets", "path_id": path_id}
        if with_components and self.is_prefab_script(rec["script"]):
            seen = seen or set()
            comps = []
            for c in fields.pop("components", []) or []:
                if isinstance(c, dict) and "$ref" in c:
                    pid = c.get("path_id")
                    crec = self.objects.get(pid) if pid else None
                    if crec is None:
                        comps.append({"type": "?", "ref": c})
                        continue
                    cfields = self.resolve_fields(crec["fields"])
                    cfields.pop("m_GameObject", None); cfields.pop("m_Enabled", None); cfields.pop("m_Script", None)
                    comps.append({"type": self.short(crec["script"]), "name": crec["name"], "fields": cfields})
                else:
                    comps.append({"type": "?", "ref": c})
            out["components"] = comps
        fields.pop("m_GameObject", None); fields.pop("m_Enabled", None); fields.pop("m_Script", None)
        out["fields"] = fields
        return out

    def prefabs(self):
        for pid, rec in self.objects.items():
            if self.is_prefab_script(rec["script"]):
                yield pid, rec


# ----------------------------------------------------------------------------
# Part B: Odin .cok packages
# ----------------------------------------------------------------------------
def odin_to_plain(node, depth=0):
    """Odin Node -> plain dict/list; ExternalRef kept as {'$ext': kind:value}.
    Arrays arrive as a reference node (type 'X[]') wrapping an unnamed StartOfArray -> unwrapped to a plain list."""
    if isinstance(node, Node):
        if node.kind == "array":
            return [odin_to_plain(x, depth + 1) for x in node.items]
        if node.type_name and node.type_name.endswith("[]") and list(node.members.keys()) == ["$unnamed_0"]:
            return odin_to_plain(node.members["$unnamed_0"], depth + 1)
        return {k: odin_to_plain(v, depth + 1) for k, v in node.members.items()}
    if isinstance(node, PrimitiveArrayValue):
        return {"$primitive_array": node.elem_size, "values": node.decode()}
    if isinstance(node, ExternalRef):
        return {"$ext": f"{node.kind}:{node.value}"}
    if isinstance(node, InternalRef):
        return {"$internal_ref": node.id}
    if isinstance(node, bytes):
        return node.hex()
    return node


def odin_component_ref(v):
    """Convert Odin component node into {type, name, fields} when possible."""
    if not isinstance(v, dict):
        return {"type": "?", "raw": v}
    t = v.get("$type") or v.get("__type")
    return v


def load_cok_prefabs(cok_path: str, source_label: str | None = None) -> list[dict]:
    out = []
    with zipfile.ZipFile(cok_path) as z:
        for info in z.infolist():
            if not info.filename.endswith(".Prefab"):
                continue
            data = z.read(info)
            try:
                if data[:1].lstrip() == b"{":
                    root = odin_json_loads(data)
                    fmt = "odin-json"
                else:
                    root = odin_binary.loads(data)
                    fmt = "odin-binary"
            except Exception as e:
                out.append({"type": "?", "name": info.filename, "source": cok_path, "error": repr(e)})
                continue
            if root is None or root.type_name is None:
                continue
            main_type = root.type_name.split(",")[0].strip().split("|")[-1]
            if not main_type.startswith("Game.Prefabs."):
                continue
            comps = root.members.get("components")
            comp_list = []
            if isinstance(comps, Node) and comps.kind in ("object", "ref"):
                arr = comps.members.get("$unnamed_0")
                if isinstance(arr, Node) and arr.kind == "array":
                    for c in arr.items:
                        if isinstance(c, Node):
                            m = c.members
                            comp_list.append({"type": (c.type_name or "?").split(",")[0].strip().split("|")[-1].rsplit(".", 1)[-1],
                                              "name": m.get("name"), "fields": odin_to_plain_dict(m)})
            fields = {k: odin_to_plain(v) for k, v in root.members.items() if k not in ("components", "name")}
            cid_name = info.filename[:-len(".Prefab")] + ".cid"
            cid = None
            try:
                cid = z.read(cid_name).decode("ascii").strip()
            except Exception:
                pass
            out.append({"type": main_type.rsplit(".", 1)[-1], "name": root.members.get("name"), "source": source_label or cok_path,
                        "entry": info.filename, "format": fmt, "cid": cid, "fields": fields, "components": comp_list})
    return out


_FSTRREF_RE = None
_BARE_VALUES_RE = None


def _compile_bare_values_re():
    import re
    scalar = r'(?:-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?|NaN|Infinity|-Infinity|true|false|null|"[^"]*")'
    return re.compile(r'(\{\s*"\$type"\s*:\s*"[^"]+"\s*,\s*)((?:' + scalar + r'\s*,\s*)*' + scalar + r'?)\s*\}')


def odin_json_loads(data: bytes) -> Node:
    """Parse Odin JSON format (DataFormat.JSON) into the same Node structure as the binary reader.
    Tolerates the non-standard `$fstrref:"..."` token emitted for IExternalStringReferenceResolver refs."""
    import re
    global _FSTRREF_RE, _BARE_VALUES_RE
    if _FSTRREF_RE is None:
        _FSTRREF_RE = re.compile(r'\$fstrref\s*:\s*"([^"]*)"')
        _BARE_VALUES_RE = _compile_bare_values_re()
    txt = data.decode("utf-8-sig", errors="replace")
    txt = _FSTRREF_RE.sub(lambda m: '{"$ext": "string:' + m.group(1) + '"}', txt)
    # Odin JSON writes ISelfFormatter types (e.g. UnityEngine.Color) as {"$type": "...", 1, 1, 1, 1} (bare entries)
    txt = _BARE_VALUES_RE.sub(lambda m: m.group(1) + '"$values": [' + m.group(2).strip().rstrip(",") + "]}", txt)
    obj = json.loads(txt)

    def conv(v):
        if isinstance(v, dict):
            if "$rcontent" in v:
                return [conv(x) for x in v["$rcontent"]]
            if "$ext" in v and len(v) == 1:
                return {"$ext": v["$ext"]}
            return {k: conv(x) for k, x in v.items() if not k.startswith("$")}
        if isinstance(v, list):
            return [conv(x) for x in v]
        return v

    # build a Node-compatible wrapper
    if not isinstance(obj, dict):
        raise ValueError("unexpected odin json root")
    members = {k: conv(v) for k, v in obj.items() if not k.startswith("$")}
    members["$unnamed_0"] = members.pop("components", None)
    root = Node(kind="ref", type_name=obj.get("$type", "").split("|")[-1] if "$type" in obj else None)
    root.members = members
    # re-wrap components into Node/list so load_cok_prefabs sees a uniform structure
    comps = members["$unnamed_0"]
    if isinstance(comps, list):
        lst = Node(kind="object", type_name="System.Collections.Generic.List`1[[Game.Prefabs.ComponentBase, Game]], mscorlib")
        arr = Node(kind="array")
        for c in comps:
            if isinstance(c, dict):
                n = Node(kind="ref", type_name=c.get("$type") if isinstance(c.get("$type"), str) else None)
                n.members = {k: v for k, v in c.items() if k != "$type"}
                arr.items.append(n)
        lst.members["$unnamed_0"] = arr
        members["components"] = lst
    return root


def odin_to_plain_dict(m: dict) -> dict:
    out = {}
    for k, v in m.items():
        if k == "name":
            continue
        out[k] = odin_to_plain(v)
    return out


# ----------------------------------------------------------------------------
# Derived summaries
# ----------------------------------------------------------------------------
def comp(rec: dict, ctype: str):
    for c in rec.get("components", []):
        if c.get("type") == ctype:
            return c.get("fields") or {}
    return None


def ref_name(v):
    if isinstance(v, dict) and "$ref" in v:
        return v["$ref"].split(":", 1)[1] if ":" in v["$ref"] else v["$ref"]
    return None


def ext_name(v):
    if isinstance(v, dict) and "$ext" in v:
        s = v["$ext"]
        return s.split(":", 1)[1] if ":" in s else s
    return None


def summarize(rec: dict, cat: "UnityCatalog | None", guid_lookup: dict[str, str]) -> dict:
    """Derive the fields CSLModernMap's exporter consumes, offline."""
    t = rec["type"]
    f = rec.get("fields", {}) or {}
    s: dict = {"type": t, "name": rec["name"], "source": rec["source"]}
    ui = comp(rec, "UIObject")
    if ui is not None:
        g = ui.get("m_Group")
        s["ui_group"] = ref_name(g) or guid_lookup.get(ext_name(g) or "") or ext_name(g)
        s["ui_priority"] = ui.get("m_Priority")
        s["ui_icon"] = ui.get("m_Icon")
    so = comp(rec, "ServiceObject")
    if so is not None:
        g = so.get("m_Service")
        s["service_prefab"] = ref_name(g) or guid_lookup.get(ext_name(g) or "") or ext_name(g)
    unl = comp(rec, "Unlockable")
    if unl is not None:
        s["unlock_require_all"] = [ref_name(x) or guid_lookup.get(ext_name(x) or "") for x in (unl.get("m_RequireAll") or [])]
    if t in ("BuildingPrefab", "GatePrefab", "BuildingExtensionPrefab"):
        s["lot_width"] = f.get("m_LotWidth")
        s["lot_depth"] = f.get("m_LotDepth")
        s["access_type"] = f.get("m_AccessType")
    if t in ("BuildingPrefab", "StaticObjectPrefab", "ObjectPrefab", "NetGeometryPrefab"):
        s["mesh_count"] = len(f.get("m_Meshes") or [])
        s["circular"] = f.get("m_Circular")
    sb = comp(rec, "SpawnableBuilding")
    if sb is not None:
        s["spawnable"] = True
        s["level"] = sb.get("m_Level")
        s["zone_prefab"] = ref_name(sb.get("m_ZoneType")) or guid_lookup.get(ext_name(sb.get("m_ZoneType")) or "")
    for ctype in ("School", "TransportStop", "TransportStation", "TransportLineFallback", "Workplace", "CompanyObject"):
        c = comp(rec, ctype)
        if c is not None:
            s[ctype] = c
    if t == "NetGeometryPrefab" or (cat is not None and rec.get("script") and "Game.Prefabs.NetGeometryPrefab" in cat.model.base_chain(rec["script"])):
        s["style_type"] = ref_name(f.get("m_StyleType"))
        s["aggregate_type"] = ref_name(f.get("m_AggregateType"))
        s["invert_mode"] = f.get("m_InvertMode")
        s["sections"] = [x.get("m_Section", {}).get("$ref", "").split(":")[-1] if isinstance(x, dict) else None for x in (f.get("m_Sections") or [])]
        s.update(net_default_composition(rec, cat, guid_lookup))
    if t == "TransportLinePrefab" or "TransportLinePrefab" in (rec.get("mixed_types") or []):
        pass
    if t == "ServicePrefab":
        s["city_service"] = ENUMS["Game.City.CityService"].get(f.get("m_Service"), str(f.get("m_Service")))
    if t == "ZonePrefab":
        s["area_type"] = ENUMS["Game.Zones.AreaType"].get(f.get("m_AreaType"), str(f.get("m_AreaType")))
        s["office"] = bool(f.get("m_Office"))
        s["color"] = f.get("m_Color")
    if t == "NetLanePrefab":
        pass
    return s


def net_default_composition(rec: dict, cat, guid_lookup: dict[str, str]) -> dict:
    """Approximate the runtime 'default' (edge, no state flags) composition:
    pieces from every section whose RequireAll/RequireAny are empty (RequireNone is ignored: the default
    state has none of those flags). Validated: Small/Medium/Large Road -> 16/24/32 m = sum of Surface-layer piece widths.
    NOTE: full fidelity needs NetCompositionHelpers.GetCompositionPieces + AddCompositionLanes (not replicated)."""
    out = {"width": None, "lanes": [], "lane_types": [], "approx": True}
    if cat is None:
        return out
    f = rec.get("fields", {})
    sections = f.get("m_Sections") or []
    if not sections:
        return out
    width = 0.0
    lanes = []
    types = []
    pieces_seen = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        pid = (sec.get("m_Section") or {}).get("path_id") if isinstance(sec.get("m_Section"), dict) else None
        srec = cat.objects.get(pid) if pid else None
        if srec is None:
            continue
        sfields = cat.resolve_fields(srec["fields"])
        for piece in sfields.get("m_Pieces") or []:
            if not isinstance(piece, dict):
                continue
            if piece.get("m_RequireAll") or piece.get("m_RequireAny"):
                continue  # conditional (elevated/tunnel/node-only...) piece: not part of the plain edge composition
            ppid = (piece.get("m_Piece") or {}).get("path_id") if isinstance(piece.get("m_Piece"), dict) else None
            prec = cat.objects.get(ppid) if ppid else None
            if prec is None:
                continue
            pfields = cat.resolve_fields(prec["fields"])
            layer = pfields.get("m_Layer")
            w = pfields.get("m_Width") or 0.0
            crec = cat.record_for(ppid, with_components=True)
            piece_comps = {}
            for c in (crec or {}).get("components", []):
                piece_comps[c.get("type")] = c.get("fields")
            pieces_seen.append({"piece": prec["name"], "layer": layer, "width": w, "section": srec["name"],
                                "section_invert": sec.get("m_Invert"), "offset": piece.get("m_Offset"),
                                "components": piece_comps})
            if layer == 0:
                width += w
            for c in (crec or {}).get("components", []):
                if c.get("type") != "NetPieceLanes":
                    continue
                for li in (c.get("fields") or {}).get("m_Lanes") or []:
                    if not isinstance(li, dict):
                        continue
                    lpid = (li.get("m_Lane") or {}).get("path_id") if isinstance(li.get("m_Lane"), dict) else None
                    lrec = cat.record_for(lpid, with_components=True) if lpid else None
                    lane = {"piece": prec["name"], "section": srec["name"], "position": li.get("m_Position"),
                            "find_anchor": li.get("m_FindAnchor"), "lane_prefab": lrec["name"] if lrec else None,
                            "lane_type": lrec["type"] if lrec else None, "section_invert": sec.get("m_Invert")}
                    if lrec:
                        comps = {}
                        for lc in lrec.get("components", []):
                            lt = lc.get("type")
                            if lt in ("CarLane", "TrackLane", "PedestrianLane", "ParkingLane", "UtilityLane", "NetLane",
                                      "LaneDirection", "Crosswalk", "BicycleLane", "BoardingLane", "NetCrosswalk"):
                                comps[lt] = lc.get("fields")
                                if lt not in types:
                                    types.append(lt)
                        lane["lane_components"] = comps
                        lane.update(derive_lane(comps, lrec.get("fields", {})))
                    lanes.append(lane)
    out["width"] = width
    out["lanes"] = lanes
    out["lane_types"] = types
    out["pieces"] = pieces_seen
    out["road_flags"] = collect_flags(pieces_seen, ("Road",), "m_Flags", ENUMS["Game.Prefabs.RoadFlags"])
    out["taxiway_flags"] = collect_flags(pieces_seen, ("Taxiway",), "m_Flags", ENUMS["Game.Prefabs.TaxiwayFlags"])
    out["kinds"] = sorted({k for p in pieces_seen for k in (p["components"] or {}) if k in
                           ("Road", "Track", "Taxiway", "Waterway", "Pathway", "Highway", "StreetLight", "NetSurface")})
    return out


def collect_flags(pieces, comp_names, field, table):
    found = set()
    for p in pieces:
        comps = p.get("components") or {}
        for cn in comp_names:
            if cn in comps and isinstance(comps[cn], dict) and field in comps[cn]:
                for n in flag_names(table, comps[cn][field] or 0):
                    found.add(n)
    return sorted(found)


def derive_lane(comps: dict, lane_fields: dict) -> dict:
    """Approximate Game.Prefabs.NetLaneData.m_Flags (LaneFlags) + CarLaneData.m_RoadTypes / TrackLaneData.m_TrackTypes
    from the lane prefab's components. Verified mapping (component -> flag): CarLane->Road, TrackLane->Track,
    PedestrianLane->Pedestrian, ParkingLane->Parking, UtilityLane->Utility; m_Twoway->Twoway; m_OnWater->OnWater;
    m_Underground->Underground. Master/Slave/Invert/CrossRoad/PublicOnly are set by NetCompositionHelpers.AddCompositionLanes
    and are NOT derived here."""
    flags = []
    width = None
    road_types = track_types = None
    kind = None
    if "CarLane" in comps:
        c = comps["CarLane"] or {}
        kind = "CarLane"; flags.append("Road"); width = c.get("m_Width"); road_types = c.get("m_RoadType")
        if c.get("m_Twoway"): flags.append("Twoway")
    if "TrackLane" in comps:
        c = comps["TrackLane"] or {}
        kind = "TrackLane"; flags.append("Track"); width = c.get("m_Width") if width is None else width; track_types = c.get("m_TrackType")
        if c.get("m_Twoway"): flags.append("Twoway")
    if "PedestrianLane" in comps:
        c = comps["PedestrianLane"] or {}
        kind = kind or "PedestrianLane"; flags.append("Pedestrian"); width = c.get("m_Width") if width is None else width
        if c.get("m_OnWater"): flags.append("OnWater")
    if "ParkingLane" in comps:
        c = comps["ParkingLane"] or {}
        kind = kind or "ParkingLane"; flags.append("Parking"); road_types = c.get("m_RoadType") if road_types is None else road_types
    if "UtilityLane" in comps:
        c = comps["UtilityLane"] or {}
        kind = kind or "UtilityLane"; flags.append("Utility"); width = c.get("m_Width") if width is None else width
        if c.get("m_Underground"): flags.append("Underground")
    return {"kind": kind, "lane_flags": flags, "width": width,
            "road_types": flag_names(ENUMS["Game.Net.RoadTypes"], road_types or 0),
            "track_types": flag_names(ENUMS["Game.Net.TrackTypes"], track_types or 0),
            "road_types_raw": road_types, "track_types_raw": track_types}


def minimal_record(rec: dict, cat, guid_lookup: dict[str, str]) -> dict:
    """Compact per-prefab record keyed by 'Type/Name' (matches PrefabID m_Type + m_Name), holding only what the CMM
    exporter needs. None of the fields here exist in the savegame: all are rebuilt from content packages."""
    s = summarize(rec, cat, guid_lookup)
    t = s["type"]
    f = rec.get("fields", {}) or {}
    m = {k: v for k, v in s.items() if k not in ("lanes", "pieces", "approx")}
    # UI group chain: group -> (UIAssetCategoryPrefab.m_Menu -> UIAssetMenuPrefab ...) parent names
    ui = comp(rec, "UIObject")
    if ui is not None:
        chain = []
        g = ui.get("m_Group")
        seen = set()
        while isinstance(g, dict) and "$ref" in g and g["$ref"] not in seen:
            seen.add(g["$ref"])
            gname = ref_name(g)
            chain.append(g["$ref"])
            pid = g.get("path_id")
            grec = cat.record_for(pid, with_components=False) if (cat is not None and pid) else None
            if grec is None:
                break
            g = grec["fields"].get("m_Menu") or grec["fields"].get("m_Parent")
        m["ui_group_chain"] = chain
    # transit line
    if t == "TransportLinePrefab" or (cat is not None and rec.get("script") and "Game.Prefabs.TransportLinePrefab" in cat.model.base_chain(rec["script"])):
        m["transit_line"] = {k: f.get(k) for k in ("m_TransportType", "m_Color", "m_Width", "m_SegmentLength", "m_LocaleID",
                                                    "m_DefaultVehicleInterval", "m_StopDuration", "m_PassengerTransport", "m_CargoTransport",
                                                    "m_AccessTrackType", "m_RouteTrackType", "m_AccessRoadType", "m_RouteRoadType")}
        tt = f.get("m_TransportType")
        if isinstance(tt, int):
            m["transit_line"]["m_TransportType"] = ENUMS["Game.Prefabs.TransportType"].get(tt, tt)
    # transport stop / station
    for ctype in ("TransportStop", "TransportStation", "TransportDepot"):
        c = comp(rec, ctype)
        if c is not None:
            d = dict(c)
            if isinstance(d.get("m_TransportType"), int):
                d["m_TransportType"] = ENUMS["Game.Prefabs.TransportType"].get(d["m_TransportType"], d["m_TransportType"])
            m[ctype] = d
    # building footprint & height inputs: SubMesh/MeshData equivalent from m_Meshes (ObjectMeshInfo -> RenderPrefab bounds/size)
    if "m_Meshes" in f:
        meshes = []
        for mi in f.get("m_Meshes") or []:
            if not isinstance(mi, dict):
                continue
            mref = mi.get("m_Mesh")
            entry = {"mesh": ref_name(mref), "position": mi.get("m_Position"), "rotation": mi.get("m_Rotation"),
                     "require_state": mi.get("m_RequireState"), "is_placeholder": mi.get("m_IsPlaceholder")}
            if cat is not None and isinstance(mref, dict) and mref.get("path_id"):
                mrec = cat.objects.get(mref["path_id"])
                if mrec:
                    mf = cat.resolve_fields(mrec["fields"])
                    entry["bounds"] = mf.get("m_Bounds")
                    entry["size"] = None
                    b = mf.get("m_Bounds")
                    if isinstance(b, dict) and isinstance(b.get("min"), dict) and isinstance(b.get("max"), dict):
                        entry["size"] = {ax: round(b["max"][ax] - b["min"][ax], 4) for ax in ("x", "y", "z")}
                    entry["vertex_count"] = mf.get("m_VertexCount")
            meshes.append(entry)
        m["meshes"] = meshes
        # union bounds of non-placeholder meshes (footprint/height approximation of ObjectGeometryData.m_Size)
        lo = [1e9] * 3; hi = [-1e9] * 3; any_mesh = False
        for e in meshes:
            b = e.get("bounds")
            if e.get("is_placeholder") or not isinstance(b, dict):
                continue
            pos = e.get("position") or {"x": 0, "y": 0, "z": 0}
            for i, ax in enumerate("xyz"):
                lo[i] = min(lo[i], b["min"][ax] + pos[ax]); hi[i] = max(hi[i], b["max"][ax] + pos[ax])
            any_mesh = True
        if any_mesh:
            m["geometry_size_approx"] = {ax: round(hi[i] - lo[i], 3) for i, ax in enumerate("xyz")}
            m["geometry_min_approx"] = {ax: round(lo[i], 3) for i, ax in enumerate("xyz")}
            m["geometry_max_approx"] = {ax: round(hi[i], 3) for i, ax in enumerate("xyz")}
    if t in ("NetGeometryPrefab",) or (cat is not None and rec.get("script") and "Game.Prefabs.NetGeometryPrefab" in cat.model.base_chain(rec.get("script", ""))):
        net = net_default_composition(rec, cat, guid_lookup)
        # Class-level fields of NetGeometryPrefab subclasses (verified in NetInitializeSystem.OnUpdate IL):
        #   RoadPrefab: m_SpeedLimit/3.6 -> RoadData.m_SpeedLimit; m_ZoneBlock!=null -> EnableZoning(1);
        #               m_TrafficLights -> PreferTrafficLights(4); m_HighwayRules -> UseHighwayRules(16)
        #   TaxiwayPrefab: m_Runway -> Runway(1); m_Airspace -> Airspace(2); m_Taxiway (false => not a taxiway)
        #   TrackPrefab: m_TrackType -> TrackData.m_TrackType ; Waterway/Pathway: m_SpeedLimit only
        class_fields = {k: (ref_name(f.get(k)) if k == "m_ZoneBlock" else f.get(k)) for k in
                        ("m_RoadType", "m_SpeedLimit", "m_ZoneBlock", "m_TrafficLights", "m_HighwayRules",
                         "m_Taxiway", "m_Runway", "m_Airspace", "m_TrackType") if k in f}
        road_flags = []
        if t == "RoadPrefab":
            if class_fields.get("m_ZoneBlock"): road_flags.append("EnableZoning")
            if class_fields.get("m_TrafficLights"): road_flags.append("PreferTrafficLights")
            if class_fields.get("m_HighwayRules"): road_flags.append("UseHighwayRules")
        taxiway_flags = []
        if t == "TaxiwayPrefab":
            if class_fields.get("m_Runway"): taxiway_flags.append("Runway")
            if class_fields.get("m_Airspace"): taxiway_flags.append("Airspace")
        m["net"] = {"width": net["width"], "lane_types": net["lane_types"],
                    "road_flags": road_flags, "taxiway_flags": taxiway_flags, "class_fields": class_fields,
                    "composition_kind": {"road": t == "RoadPrefab", "track": t == "TrackPrefab", "taxiway": t == "TaxiwayPrefab",
                                         "waterway": t == "WaterwayPrefab", "pathway": t == "PathwayPrefab", "prefab_class": t},
                    "sections": s.get("sections"),
                    "lanes": net["lanes"], "pieces": [{"piece": p["piece"], "layer": p["layer"], "width": p["width"], "section": p["section"],
                                                      "section_invert": p["section_invert"], "components": list((p["components"] or {}).keys())}
                                                     for p in net["pieces"]],
                    "state_derived": derive_state(net["lanes"])}
    for k in ("School", "Workplace", "CompanyObject", "BuildingProperties"):
        c = comp(rec, k)
        if c is not None:
            m[k] = c
    return m


def derive_state(lanes):
    """Approximate CompositionState from the default composition's lanes."""
    st = []
    kinds = {l.get("kind") for l in lanes}
    if "PedestrianLane" in kinds: st.append("HasPedestrianLanes")
    if "CarLane" in kinds or "ParkingLane" in kinds: st.append("HasForwardRoadLanes"); st.append("HasBackwardRoadLanes")
    if "TrackLane" in kinds: st.append("HasForwardTrackLanes"); st.append("HasBackwardTrackLanes")
    return st


NET_GEOMETRY_TYPES = {"NetGeometryPrefab", "RoadPrefab", "TrackPrefab", "TaxiwayPrefab", "WaterwayPrefab", "PathwayPrefab",
                      "NetFencePrefab", "AggregateNetPrefab", "PowerLinePrefab", "PipelinePrefab", "HighwayPrefab",
                      "NetGeometryPrefabBase"}


def _odin_ref_record(v, cok_by_cid, cat: "UnityCatalog | None"):
    """Resolve an Odin reference value (dict) to a prefab record: {'$ref': 'Type:Name'} (unity) or {'$ext': 'string:CID:..'}."""
    if not isinstance(v, dict):
        return None, None
    if "$ref" in v:
        t, _, n = v["$ref"].partition(":")
        # Unity refs are expanded through the UnityCatalog (script short name + m_Name) so components (lanes) are available
        if cat is not None and n:
            pids = cat.by_script_name.get((t, n))
            if pids:
                return ("unity", t, n), cat.record_for(pids[0], with_components=True)
        return ("unity", t, n), None
    ext = v.get("$ext")
    if isinstance(ext, str) and ext.startswith("string:CID:"):
        cid = ext[len("string:CID:"):]
        r = cok_by_cid.get(cid)
        if r is not None:
            return ("cok", r["type"], r.get("name")), r
        return ("cid", cid, None), None
    if isinstance(ext, str) and ext.startswith("string:UnityGUID:"):
        return ("unityguid", ext[len("string:UnityGUID:"):], None), None
    return None, None


def net_default_composition_odin(rec: dict, cok_by_cid: dict, guid_lookup: dict[str, str], cat: "UnityCatalog | None" = None) -> dict:
    """Same approximation as net_default_composition but for Odin (.cok) net prefabs whose sections/pieces/lanes are
    referenced by CID (same mod package) or UnityGUID (base game)."""
    out = {"width": None, "lanes": [], "lane_types": [], "pieces": [], "unresolved": [], "approx": True}
    f = rec.get("fields") or {}
    sections = f.get("m_Sections") or []
    if not isinstance(sections, list):
        return out
    width = 0.0
    kinds = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        _, srec = _odin_ref_record(sec.get("m_Section"), cok_by_cid, cat)
        if srec is None:
            key, _ = _odin_ref_record(sec.get("m_Section"), cok_by_cid, cat)
            out["unresolved"].append(str(key)); continue
        for piece in (srec.get("fields") or {}).get("m_Pieces") or []:
            if not isinstance(piece, dict):
                continue
            if piece.get("m_RequireAll") or piece.get("m_RequireAny"):
                continue
            _, prec = _odin_ref_record(piece.get("m_Piece"), cok_by_cid, cat)
            if prec is None:
                key, _ = _odin_ref_record(piece.get("m_Piece"), cok_by_cid, cat)
                out["unresolved"].append(str(key)); continue
            pf = prec.get("fields") or {}
            if pf.get("m_Layer") == 0:
                width += pf.get("m_Width") or 0.0
            out["pieces"].append({"piece": prec.get("name"), "layer": pf.get("m_Layer"), "width": pf.get("m_Width"),
                                  "section": srec.get("name"), "section_invert": sec.get("m_Invert"),
                                  "components": [c.get("type") for c in prec.get("components", [])]})
            for c in prec.get("components", []):
                if c.get("type") != "NetPieceLanes":
                    continue
                for li in (c.get("fields") or {}).get("m_Lanes") or []:
                    if not isinstance(li, dict):
                        continue
                    _, lrec = _odin_ref_record(li.get("m_Lane"), cok_by_cid, cat)
                    lane = {"piece": prec.get("name"), "section": srec.get("name"), "position": li.get("m_Position"),
                            "find_anchor": li.get("m_FindAnchor"), "section_invert": sec.get("m_Invert"),
                            "lane_prefab": lrec.get("name") if lrec else None}
                    if lrec is not None:
                        comps = {lc.get("type"): lc.get("fields") for lc in lrec.get("components", [])
                                 if lc.get("type") in ("CarLane", "TrackLane", "PedestrianLane", "ParkingLane", "UtilityLane", "NetLane", "NetCrosswalk")}
                        lane["lane_components"] = comps
                        lane.update(derive_lane(comps, lrec.get("fields") or {}))
                        for k in comps:
                            if k not in kinds:
                                kinds.append(k)
                    out["lanes"].append(lane)
    out["width"] = width
    out["lane_types"] = kinds
    out["state_derived"] = derive_state(out["lanes"])
    return out


# ----------------------------------------------------------------------------
def main(argv=None):
    """Build the offline prefab catalog (no game launch, pure Python).

    Usage: python extract_prefabs.py --game-dir "<game>" [--pdx-mods <dir>] --out <dir>
    Produces minimal_catalog.json (keyed by "<Type>/<Name>", consumed by the
    CSLModernMap offline exporter), plus full records and stats.
    """
    global GAME, DATA, CONTENT, PDX_MODS
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--game-dir", default=None, help="Cities: Skylines II installation directory")
    ap.add_argument("--pdx-mods", default=None, help="Paradox Mods cache directory (default: auto)")
    ap.add_argument("--out", default="catalog")
    ap.add_argument("--skip-cok", action="store_true", help="only parse resources.assets")
    ap.add_argument("--cok", action="append", default=[], help="extra .cok package to parse")
    ap.add_argument("--no-mods", action="store_true", help="skip PDX mod packages")
    ap.add_argument("--minimal-only", action="store_true", help="write only minimal_catalog.json and stats.json")
    args = ap.parse_args(argv)
    if args.game_dir:
        GAME = os.path.abspath(args.game_dir)
        os.environ['CS2_GAME_DIR'] = GAME
        import dnhelp
        dnhelp.MANAGED = os.path.join(GAME, 'Cities2_Data', 'Managed')
    DATA = GAME + os.sep + "Cities2_Data"
    CONTENT = DATA + os.sep + "Content" + "Game"
    if args.pdx_mods:
        PDX_MODS = os.path.abspath(args.pdx_mods)
    if not os.path.isfile(os.path.join(DATA, "resources.assets")):
        ap.error(f"resources.assets not found under {DATA}; pass --game-dir")
    os.makedirs(args.out, exist_ok=True)

    cat = UnityCatalog()
    cat.load()
    guid_lookup = {g: f"{cat.short(r['script'])}:{r['name']}" for g, pid in cat.prefabs_map.items() for r in [cat.objects.get(pid)] if r}

    # full prefab records (unity side); pure geometry classes stay in memory for traversal but are not dumped
    # (NetLaneGeometryPrefab IS dumped: lane prefabs such as 'Car Drive Lane 3' are NetLaneGeometryPrefab : NetLanePrefab)
    skip_dump = {"RenderPrefab", "NetSurfacePrefab"}
    prefabs = []
    for pid, rec in cat.prefabs():
        if cat.short(rec["script"]) in skip_dump:
            continue
        prefabs.append(cat.record_for(pid))
    print(f"[unity] prefabs: {len(prefabs)}")

    # cok side
    cok_prefabs = []
    if not args.skip_cok:
        coks = [CONTENT + r"\Prefabs_FreeUpdate02.cok"]
        coks += args.cok
        if not args.no_mods and os.path.isdir(PDX_MODS):
            for root, _, files in os.walk(PDX_MODS):
                for fn in files:
                    if fn.lower().endswith(".cok"):
                        coks.append(os.path.join(root, fn))
        for c in coks:
            try:
                recs = load_cok_prefabs(c, source_label=c.replace(PDX_MODS, "%PDX_MODS%"))
            except Exception as e:
                print(f"[cok] {c}: FAILED {e!r}")
                continue
            print(f"[cok] {os.path.basename(c)}: {len(recs)} prefabs")
            for r in recs:
                # resolve UnityGUID refs against the unity PrefabsMap
                def fix(v):
                    if isinstance(v, dict):
                        if "$ext" in v and isinstance(v["$ext"], str) and v["$ext"].startswith("string:UnityGUID:"):
                            g = v["$ext"][len("string:UnityGUID:"):]
                            return {"$ref": guid_lookup.get(g, "UnityGUID:" + g)} if g in guid_lookup else v
                        return {k: fix(x) for k, x in v.items()}
                    if isinstance(v, list):
                        return [fix(x) for x in v]
                    return v
                r["components"] = [{"type": cc["type"], "fields": fix(cc["fields"])} for cc in r.get("components", [])]
                r["fields"] = fix(r.get("fields", {}))
                for cc in r["components"]:
                    if cc["type"] == "UIObject":
                        g = cc["fields"].get("m_Group")
                        r["ui_group"] = (g or {}).get("$ref", "").split(":")[-1] if isinstance(g, dict) else None
                cok_prefabs.append(r)

    summaries = [summarize(p, cat, guid_lookup) for p in prefabs]
    for r in cok_prefabs:
        summaries.append(summarize_odin(r, guid_lookup))

    # Minimal catalog keyed by "<PrefabID.m_Type>/<PrefabID.m_Name>" (type = C# class short name as written in the savegame)
    minimal = {}
    cok_by_cid = {r["cid"]: r for r in cok_prefabs if r.get("cid")}
    for p in prefabs:
        key = f"{p['type']}/{p['name']}"
        try:
            minimal[key] = minimal_record(p, cat, guid_lookup)
        except Exception as e:
            minimal[key] = {"type": p["type"], "name": p["name"], "error": repr(e)}
    for r in cok_prefabs:
        if r.get("type") == "?":
            continue
        key = f"{r['type']}/{r.get('name')}"
        sm = summarize_odin(r, guid_lookup)
        sm["format"] = r.get("format")
        sm["cid"] = r.get("cid")
        sm["entry"] = r.get("entry")
        if "m_Meshes" in (r.get("fields") or {}):
            sm["meshes"] = [{"mesh": (mi.get("m_Mesh") or {}).get("$ext") if isinstance(mi, dict) else mi,
                             "position": mi.get("m_Position") if isinstance(mi, dict) else None,
                             "rotation": mi.get("m_Rotation") if isinstance(mi, dict) else None,
                             "is_placeholder": mi.get("m_IsPlaceholder") if isinstance(mi, dict) else None}
                            for mi in (r["fields"].get("m_Meshes") or [])]
        if r["type"] in NET_GEOMETRY_TYPES:
            sm["net"] = net_default_composition_odin(r, cok_by_cid, guid_lookup, cat)
            sm["width"] = (sm.get("net") or {}).get("width")
        if r["type"] == "TransportLinePrefab" or "m_TransportType" in (r.get("fields") or {}):
            sm["transit_line"] = {k: (r["fields"] or {}).get(k) for k in
                                  ("m_TransportType", "m_Color", "m_Width", "m_SegmentLength", "m_LocaleID", "m_PassengerTransport", "m_CargoTransport")}
            tt = sm["transit_line"].get("m_TransportType")
            if isinstance(tt, int):
                sm["transit_line"]["m_TransportType"] = ENUMS["Game.Prefabs.TransportType"].get(tt, tt)
        minimal[key] = sm

    def dump(name, obj):
        p = os.path.join(args.out, name)
        with open(p, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=None, separators=(",", ":"))
        print(f"wrote {p} ({os.path.getsize(p) / 1e6:.1f} MB)")

    if not args.minimal_only:
        dump("prefabs.json", {"unity": prefabs, "cok": cok_prefabs})
        dump("summary.json", summaries)
        dump("unityguid_map.json", guid_lookup)
    dump("minimal_catalog.json", minimal)
    types = collections.Counter(p["type"] for p in prefabs)
    dump("stats.json", {"unity_prefab_types": dict(types.most_common()), "unity_objects": len(cat.objects),
                        "cok_prefabs": len(cok_prefabs), "prefabs_map": len(cat.prefabs_map), "errors": dict(cat.errors),
                        "minimal_catalog_entries": len(minimal)})
    print("types:", dict(types.most_common(25)))


def summarize_odin(rec: dict, guid_lookup: dict[str, str]) -> dict:
    s = {"type": rec["type"], "name": rec["name"], "source": rec["source"], "cid": rec.get("cid")}
    for c in rec.get("components", []):
        ft = c.get("fields", {})
        if c["type"] == "UIObject":
            g = ft.get("m_Group")
            s["ui_group"] = resolve_odin_ref(g, guid_lookup)
        elif c["type"] == "ServiceObject":
            s["service_prefab"] = resolve_odin_ref(ft.get("m_Service"), guid_lookup)
        elif c["type"] == "Unlockable":
            s["unlock_require_all"] = [resolve_odin_ref(x, guid_lookup) for x in (ft.get("m_RequireAll") or [])]
        else:
            s.setdefault("components", {})[c["type"]] = ft
    if rec["type"] == "BuildingPrefab":
        s["lot_width"] = rec["fields"].get("m_LotWidth")
        s["lot_depth"] = rec["fields"].get("m_LotDepth")
        s["access_type"] = rec["fields"].get("m_AccessType")
    s["mesh_count"] = len(rec["fields"].get("m_Meshes") or []) if isinstance(rec["fields"].get("m_Meshes"), (list, dict)) else None
    return s


def resolve_odin_ref(v, guid_lookup: dict[str, str]):
    if isinstance(v, dict) and "$ref" in v:
        return v["$ref"].split(":", 1)[-1]
    if isinstance(v, dict) and "$ext" in v and isinstance(v["$ext"], str) and v["$ext"].startswith("string:UnityGUID:"):
        return guid_lookup.get(v["$ext"][len("string:UnityGUID:"):], v["$ext"])
    return None


if __name__ == "__main__":
    main()
