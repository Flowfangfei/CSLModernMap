"""Validate the metadata-driven Unity field parser against resources.assets MonoBehaviours.

For each relevant script class, parse a sample of objects and check that the parser consumes exactly the
object's raw length (strong self-check of the reconstructed field layout).
"""
import collections
import os
import sys
import time
import UnityPy

from unity_mb import MetaModel, UnityMBReader

DATA = os.path.join(os.environ.get("CS2_GAME_DIR") or r"D:\User App\Steam\steamapps\common\Cities Skylines II", "Cities2_Data")
env = UnityPy.load(DATA + r"\resources.assets")
genv = UnityPy.load(DATA + r"\globalgamemanagers.assets")
script_by_pathid = {}
for o in genv.objects:
    if o.type.name == "MonoScript":
        d = o.read(check_read=False)
        ns = getattr(d, "m_Namespace", "") or ""
        script_by_pathid[o.path_id] = f"{ns}.{d.m_ClassName}" if ns else str(d.m_ClassName)

model = MetaModel()
print("model ready; indexed types:", len(model.type_index))

WANTED = sys.argv[1:] or [
    "Game.Prefabs.UIObject", "Game.Prefabs.ServicePrefab", "Game.Prefabs.ServiceObject", "Game.Prefabs.NetPrefab",
    "Game.Prefabs.NetGeometryPrefab", "Game.Prefabs.StaticObjectPrefab", "Game.Prefabs.BuildingPrefab",
    "Game.Prefabs.SpawnableBuilding", "Game.Prefabs.PlaceableNet", "Game.Prefabs.NetPieceLanes",
    "Game.Prefabs.ZonePrefab", "Game.Prefabs.TransportLinePrefab", "Game.Prefabs.UIGroupPrefab",
    "Game.Prefabs.UIAssetCategoryPrefab", "Game.Prefabs.NetLanePrefab", "Game.Prefabs.Unlockable",
    "Game.Prefabs.ObsoleteIdentifiers", "Game.Prefabs.PrefabBase", "Game.Prefabs.RenderPrefab",
]
stats = collections.defaultdict(lambda: {"ok": 0, "fail": 0, "mismatch": 0, "sample": None, "err": None})
t0 = time.time()
n = 0
for o in env.objects:
    if o.type.name != "MonoBehaviour":
        continue
    d = o.read(check_read=False)
    key = script_by_pathid.get(d.m_Script.m_PathID)
    if key not in WANTED:
        continue
    raw = o.get_raw_data()
    st = stats[key]
    try:
        r = UnityMBReader(raw, model)
        parsed = r.read_mono_behaviour(key)
        n += 1
        if r.pos == len(raw) or (len(raw) - r.pos < 4 and not any(raw[r.pos:])):
            st["ok"] += 1 if r.pos == len(raw) else 0
            if r.pos != len(raw):
                st["pad"] = st.get("pad", 0) + 1
            if st["sample"] is None:
                st["sample"] = (d.m_Name, parsed)
        else:
            st["mismatch"] += 1
            if st["err"] is None:
                st["err"] = f"consumed {r.pos} of {len(raw)} for {d.m_Name!r}"
    except Exception as e:
        st["fail"] += 1
        if st["err"] is None:
            st["err"] = f"{type(e).__name__}: {e} ({d.m_Name!r})"
    if all(stats[w]["ok"] + stats[w]["fail"] + stats[w]["mismatch"] >= 30 for w in WANTED if w in stats) and len(stats) >= len(WANTED):
        break
print(f"parsed {n} objects in {time.time() - t0:.1f}s")
for w in WANTED:
    st = stats.get(w)
    if not st:
        print(f"{w}: (no objects)")
        continue
    print(f"{w}: ok={st['ok']} pad={st.get('pad', 0)} mismatch={st['mismatch']} fail={st['fail']} err={st['err']}")
    if st["sample"]:
        name, parsed = st["sample"]
        s = repr(parsed)
        print(f"     e.g. {name!r}: {s[:600]}")
