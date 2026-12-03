"""Extract the UnityGUID -> Unity object mapping (UnityObjectsMap) from resources.assets.
This is what Odin 'UnityGUID:' references in .cok prefabs resolve against at runtime."""
import os
import sys
import UnityPy

from unity_mb import MetaModel, UnityMBReader, Arr, Str, PPtr, Prim, Struct, Skip

DATA = os.path.join(os.environ.get("CS2_GAME_DIR") or r"D:\User App\Steam\steamapps\common\Cities Skylines II", "Cities2_Data")
env = UnityPy.load(DATA + r"\resources.assets")
genv = UnityPy.load(DATA + r"\globalgamemanagers.assets")
scripts = {}
for o in genv.objects:
    if o.type.name == "MonoScript":
        d = o.read(check_read=False)
        ns = getattr(d, "m_Namespace", "") or ""
        scripts[o.path_id] = f"{ns}.{d.m_ClassName}" if ns else str(d.m_ClassName)
# reverse: find script path ids of interest
want = {pid: name for pid, name in scripts.items() if "AssetDatabaseResources" in name or "UnityObjectsMap" in name}
print("scripts of interest:", want)
model = MetaModel()
for o in env.objects:
    if o.type.name != "MonoBehaviour":
        continue
    d = o.read(check_read=False)
    key = scripts.get(d.m_Script.m_PathID)
    if key not in want.values():
        continue
    raw = o.get_raw_data()
    print("=== object", o.path_id, key, repr(d.m_Name), "len", len(raw))
    print("    hex head:", raw[:160].hex(" "))
    try:
        r = UnityMBReader(raw, model)
        parsed = r.read_mono_behaviour(key)
        print("    parsed OK, consumed", r.pos, "of", len(raw))
        def summ(v, depth=0):
            if isinstance(v, list):
                return f"list[{len(v)}]" + (" e.g. " + repr(v[:3])[:200] if v else "")
            return repr(v)[:200]
        for k, v in parsed.items():
            print(f"      {k}: {summ(v)}")
    except Exception as e:
        print("    parse failed:", repr(e)[:200])
