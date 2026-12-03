"""Game-generated names: locale tables, RandomLocalizationIndex lookup and domain wiring."""
from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from csmodernmap.cs2_offline import read_metadata
from csmodernmap.cs2_offline import locale as L
from csmodernmap.cs2_offline.document import ImportOptions, build_document, validate_document

ROOT = Path(__file__).resolve().parents[2]


def _str(text: str) -> bytes:
    data = text.encode("utf-8")
    length = len(data)
    out = bytearray()
    while True:
        byte = length & 0x7F
        length >>= 7
        out.append(byte | (0x80 if length else 0))
        if not length:
            return bytes(out) + data


def _loc(entries: dict[str, str], counts: dict[str, int], locale_id: str = "zh-HANS") -> bytes:
    out = bytearray(struct.pack("<H", 1))
    for text in ("ChineseSimplified", locale_id, "简体中文"):
        out += _str(text)
    out += struct.pack("<i", len(entries))
    for key, value in entries.items():
        out += _str(key) + _str(value)
    out += struct.pack("<i", len(counts))
    for key, value in counts.items():
        out += _str(key) + struct.pack("<i", value)
    return bytes(out)


def test_parse_loc_reads_entries_and_index_counts():
    data = _loc({"Assets.STREET_NAME:191": "北门街", "Assets.ADDRESS_NAME_FORMAT": "{NUMBER} {ROAD}",
                 "Assets.OTHER": "x"}, {"Assets.STREET_NAME": 210})
    tables = L.parse_loc(data)
    assert tables.locale_id == "zh-HANS"
    assert tables.entries["Assets.STREET_NAME:191"] == "北门街"
    assert tables.index_counts == {"Assets.STREET_NAME": 210}
    assert L.name_entries(tables) == {"Assets.STREET_NAME:191": "北门街", "Assets.ADDRESS_NAME_FORMAT": "{NUMBER} {ROAD}"}
    assert tables.get("missing", "d") == "d" and tables.get(None) is None


def test_detect_language_from_env_settings_and_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv(L.LOCALE_ENV, raising=False)
    assert L.detect_language(tmp_path) == L.FALLBACK_LOCALE
    settings = tmp_path / L.LAUNCHER_SETTINGS
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"system": {"language": "zh-HANS"}}), encoding="utf-8")
    assert L.detect_language(tmp_path) == "zh-HANS"
    monkeypatch.setenv(L.LOCALE_ENV, "ja-JP")
    assert L.detect_language(tmp_path) == "ja-JP"


def test_locale_store_loads_caches_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.delenv(L.GAME_DIR_ENV, raising=False)
    game = tmp_path / "game"
    (game / L.LOCALE_COK).parent.mkdir(parents=True)
    with zipfile.ZipFile(game / L.LOCALE_COK, "w") as archive:
        archive.writestr("zh-HANS.loc", _loc({"Assets.STREET_NAME:0": "和睦街", "Assets.X": "y"}, {"Assets.STREET_NAME": 210}))
        archive.writestr("en-US.loc", _loc({"Assets.STREET_NAME:0": "Amity Street"}, {}, "en-US"))
    assert L.locale_ids_in_cok(game / L.LOCALE_COK) == ["en-US", "zh-HANS"]
    user_data = tmp_path / "userdata"
    store = L.LocaleStore(user_data)
    monkeypatch.setattr(L, "game_dir_candidates", lambda catalog_dir=None: [game])
    pair = store.load_with_fallback("zh-HANS")
    assert pair is not None and pair[0].entries == {"Assets.STREET_NAME:0": "和睦街"}    # 只保留名称条目
    assert pair[1].entries == {"Assets.STREET_NAME:0": "Amity Street"}
    assert (user_data / "cs2-catalog" / "locale_zh-HANS.json").is_file()
    # 缓存存在后不再需要游戏目录
    monkeypatch.setattr(L, "game_dir_candidates", lambda catalog_dir=None: [])
    again = L.LocaleStore(user_data).load("zh-HANS")
    assert again is not None and again.entries["Assets.STREET_NAME:0"] == "和睦街"
    assert L.LocaleStore(user_data).load("ko-KR") is None
    assert L.LocaleStore(user_data).load_with_fallback("ko-KR") is None


def test_write_name_tables(tmp_path):
    game = tmp_path / "game"
    (game / L.LOCALE_COK).parent.mkdir(parents=True)
    with zipfile.ZipFile(game / L.LOCALE_COK, "w") as archive:
        archive.writestr("en-US.loc", _loc({"Assets.NAME[Foo]": "Foo", "Assets.UI": "x"}, {}, "en-US"))
    out = tmp_path / "catalog"
    assert L.write_name_tables(game, out) == ["en-US"]
    data = json.loads((out / "locale_en-US.json").read_text(encoding="utf-8"))
    assert data["entries"] == {"Assets.NAME[Foo]": "Foo"} and data["version"] == L.CACHE_VERSION
    assert json.loads((out / "source.json").read_text(encoding="utf-8")) == {"game_dir": str(game)}
    assert L._real_game_dir_candidates(out)[:1] == [game]   # source.json 记录的游戏目录优先


# -- 与导出器的集成 ------------------------------------------------------------------

ENTRIES = {
    "Assets.ROUTE_NAME[Passenger Train Line]": "火车路线 {NUMBER}", "Assets.ROUTE_NAME[Subway Line]": "地铁 {NUMBER}",
    "Assets.ADDRESS_NAME_FORMAT": "{NUMBER} {ROAD}", "Assets.NAMED_ADDRESS_NAME_FORMAT": "{NAME}，{NUMBER} {ROAD}",
}
ENGLISH = {
    "Assets.ROUTE_NAME[Passenger Train Line]": "Train Route {NUMBER}", "Assets.ROUTE_NAME[Subway Line]": "Metro {NUMBER}",
    "Assets.ADDRESS_NAME_FORMAT": "{NUMBER} {ROAD}", "Assets.NAMED_ADDRESS_NAME_FORMAT": "{NAME}, {NUMBER} {ROAD}",
}


@pytest.fixture
def synthetic_locale(save_game, tmp_path_factory, monkeypatch):
    """合成名称表：只含线路格式串与从存档里实际取出的两个街道 key（一条 Street、一条 Highway）。"""
    from csmodernmap.cs2_offline.generated_names import NamesGenerator

    empty = {"localeId": "zh-HANS", "entries": {}, "index_counts": {}}
    probe = NamesGenerator(save_game, empty, empty).street_records()
    street = next(r for r in probe.values() if r["named"] and r["prefab"] == "Street")
    highway = next(r for r in probe.values() if r["named"] and r["prefab"] == "Highway")
    entries = dict(ENTRIES)
    english = dict(ENGLISH)
    entries[street["name_id"]], entries[highway["name_id"]] = "测试街", "测试公路"
    english[street["name_id"]], english[highway["name_id"]] = "Test Street", "Test Highway"
    user_data = tmp_path_factory.mktemp("userdata") / "UserData"
    for locale, table in (("zh-HANS", entries), ("en-US", english)):
        folder = user_data / "cs2-catalog"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"locale_{locale}.json").write_text(
            json.dumps({"version": L.CACHE_VERSION, "locale": locale, "entries": table, "index_counts": {}}, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("CSLMM_USER_DATA_DIR", str(user_data))
    monkeypatch.setenv("CSLMM_CS2_LOCALE", "zh-HANS")
    return {"street": "测试街", "highway": "测试公路", "street_en": "Test Street", "street_id": street["name_id"]}


@pytest.fixture(scope="module")
def metadata_16(save_game):
    with __import__("csmodernmap.cs2_offline", fromlist=["CokPackage"]).CokPackage(
            ROOT / "tests" / "fixtures" / "saves" / "昭平 3.cok") as package:
        return read_metadata(package)


def test_domains_use_generated_names(save_game, metadata_16, synthetic_locale):
    names = synthetic_locale
    report = build_document(save_game, metadata_16, options=ImportOptions(include_outside_terrain=False))
    info = report.city_json["extensions"]["cs2"]["generated_names"]
    assert info["locale"] == "zh-HANS" and info["fallback_locale"] == "en-US"
    # 合成表只含 2 个街道 key：命中的聚合体有名称，其余保持无名（不泄漏 key）
    assert info["streets"] == info["streets_custom"] + info["streets_generated"] and info["streets_custom"] == 2
    assert 4 <= info["streets"] < 539 and info["lines"] == 8          # 7 条客运火车线 + 自定义地铁线
    roads = [n for n in report.city_json["networks"] if n["kind"] == "ROAD"]
    named = [n for n in roads if n["display_name"]]
    assert report.city_json["metadata"]["counters"]["road_segments_named"] == len(named) > 0
    streets = [n for n in named if n["display_name"] == names["street"]]
    assert streets and all(n["game_name"] == names["street_en"] for n in streets)
    assert any(n["display_name"] == names["highway"] for n in named)
    assert any(n["display_name"] == "入城大道" for n in named)                # 自定义名优先
    assert not any(n["display_name"].startswith("Assets.") for n in roads)   # 缺表项时不泄漏 key
    lines = report.city_json["transit_lines"]
    assert any(line["name"] == "火车路线 1" for line in lines)
    assert any(line["name"] == "地铁 1" for line in lines)                    # 地铁线按模板生成
    assert not any(line["name"].startswith("Assets.") for line in lines)
    assert all(not d["name"]["text"].startswith("Assets.") for d in report.city_json["districts"])
    buildings = [b for b in report.city_json["buildings"] if "display_name" in b]   # 结构部件没有名称
    assert all(not b["display_name"]["text"].startswith("Assets.") for b in buildings)
    addressed = [b for b in buildings if b["display_name"]["source"] == "game"]
    assert all(b["display_name"]["text"] for b in addressed)
    document, errors = validate_document(report.city_json)
    assert errors == []


def test_names_can_be_disabled(save_game, metadata_16, synthetic_locale):
    report = build_document(save_game, metadata_16,
                            options=ImportOptions(include_outside_terrain=False, domains=("network",), locale=False))
    assert "generated_names" not in report.city_json["extensions"]["cs2"]
    assert all(not n["display_name"] for n in report.city_json["networks"])
    assert report.city_json["metadata"]["counters"].get("road_segments_named", 0) == 0


def test_real_locale_matches_the_game(save_game, metadata_16, monkeypatch):
    """本机安装了游戏时才运行：对照真实 Locale.cok（zh-HANS）核对街道/线路名。"""
    game_dir = next((path for path in L._real_game_dir_candidates(None)), None)
    if game_dir is None:
        pytest.skip("Cities: Skylines II Locale.cok not available")
    monkeypatch.setenv("CS2_PDX_MODS", str(Path.home() / L.MODS_DIR))      # 官方 DLC/模组包的名称条目
    import os
    import tempfile

    user_data = Path(tempfile.mkdtemp()) / "UserData"
    os.environ["CSLMM_USER_DATA_DIR"] = str(user_data)
    monkeypatch.setattr(L, "game_dir_candidates", lambda catalog_dir=None: [game_dir])
    store = L.LocaleStore(user_data)
    pair = store.load_with_fallback("zh-HANS")
    assert pair is not None and len(pair[0].entries) > 5000
    assert pair[0].entries["Assets.STREET_NAME:191"] == "北门街"
    assert pair[0].entries["Assets.ROUTE_NAME[Passenger Train Line]"] == "客运火车路线 {NUMBER}"
    assert pair[0].entries["Assets.STREET_NAME:0"] == "和睦街"
    # 建筑分类名：Assets.NAME[<分类 prefab 名>] 的本地化条目（上游 ReadBuildingCategory）
    report = build_document(save_game, metadata_16, options=ImportOptions(include_outside_terrain=False, domains=("buildings",)))
    named = [b for b in report.city_json["buildings"] if "category_id" in b and b["category_name"]]
    assert len(named) > 3400 and all(b["category_locale"] == "zh-HANS" for b in named)   # 含模组/内容包的条目
    assert any(b["category_name"] and "Residential" in b["category_id"] for b in named)
