"""Lookup helper for the offline prefab catalog (catalog/minimal_catalog.json).

The savegame's PrefabSystem section lists PrefabIDs in m_Prefabs order: (m_Type, m_Name, m_Hash). m_Type is the C#
class *short* name (e.g. "RoadPrefab", "BuildingPrefab", "NetLanePrefab"), m_Name is UnityEngine.Object.name.
The catalog is keyed by "<m_Type>/<m_Name>" so a save reference maps 1:1 (names are unique per type in practice).

CLI:
  python lookup_prefab.py RoadPrefab "Small Road"
  python lookup_prefab.py --name "Car Drive Lane 3"            # search by name only (any type)
  python lookup_prefab.py --coverage prefab_ids.json           # [{"type":..,"name":..}, ...] -> coverage report
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT = os.path.join(HERE, "catalog", "minimal_catalog.json")

_catalog = None


def load(path: str = DEFAULT) -> dict:
    global _catalog
    if _catalog is None or path != DEFAULT:
        with open(path, "r", encoding="utf-8") as fh:
            _catalog = json.load(fh)
    return _catalog


def lookup(prefab_type: str, name: str, cat: dict | None = None):
    cat = cat or load()
    return cat.get(f"{prefab_type}/{name}")


def lookup_by_name(name: str, cat: dict | None = None) -> list[tuple[str, dict]]:
    cat = cat or load()
    suf = "/" + name
    return [(k, v) for k, v in cat.items() if k.endswith(suf)]


def coverage(prefab_ids: list[dict], cat: dict | None = None) -> dict:
    """prefab_ids: [{"type": "...", "name": "..."}, ...] as decoded from the savegame. Returns hit/miss stats."""
    cat = cat or load()
    hits, misses = [], []
    for pid in prefab_ids:
        rec = lookup(pid.get("type", ""), pid.get("name", ""), cat)
        (hits if rec is not None else misses).append((pid.get("type"), pid.get("name")))
    by_type_miss: dict[str, int] = {}
    for t, _ in misses:
        by_type_miss[t] = by_type_miss.get(t, 0) + 1
    return {"total": len(prefab_ids), "hits": len(hits), "misses": len(misses), "miss_by_type": by_type_miss,
            "miss_examples": misses[:40]}


def main(argv):
    if not argv:
        print(__doc__)
        return
    cat = load()
    if argv[0] == "--coverage":
        ids = json.load(open(argv[1], encoding="utf-8"))
        print(json.dumps(coverage(ids, cat), ensure_ascii=False, indent=2))
        return
    if argv[0] == "--name":
        for k, v in lookup_by_name(argv[1], cat):
            print(k)
            print(json.dumps(v, ensure_ascii=False, indent=2)[:3000])
        return
    rec = lookup(argv[0], argv[1], cat)
    print(json.dumps(rec, ensure_ascii=False, indent=2) if rec is not None else "NOT FOUND")


if __name__ == "__main__":
    main(sys.argv[1:])
