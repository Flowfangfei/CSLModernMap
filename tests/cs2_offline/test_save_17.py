"""Regression on a save written by Cities: Skylines II 1.7.0f1 (昭平 4).

The 1.7.0f1 save carries a different format version (more format tags and
component types than 1.6.4f1); this test pins that every domain still
decodes and the assembled document validates.
"""
from __future__ import annotations

import pytest

from csmodernmap.cs2_offline import CokPackage, SaveGameData, read_metadata
from csmodernmap.cs2_offline.document import ImportOptions, build_document, validate_document
from csmodernmap.cs2_offline.savegame import KNOWN_SAVE_VERSIONS, save_version_label


def test_known_save_versions():
    assert save_version_label(315325645906790854) == "1.6.4f1"
    assert save_version_label(319758876791574021) == "1.7.0f1"
    assert save_version_label(1) is None
    assert set(KNOWN_SAVE_VERSIONS.values()) == {"1.6.4f1", "1.7.0f1"}


@pytest.fixture(scope="module")
def document_17(save_17_path):
    with CokPackage(save_17_path) as package:
        metadata = read_metadata(package)
        save = SaveGameData(package.entry("SaveGameData").data, cache_sections=4096)
    return save, build_document(save, metadata, options=ImportOptions(include_outside_terrain=False))


def test_1_7_save_is_recognised(document_17):
    save, report = document_17
    assert save.game_version == "1.7.0f1"
    assert len(save.tags) == 64 and len(save.component_types) == 831
    assert report.city_json["extensions"]["cs2"]["game_version"] == "1.7.0f1"
    codes = {(item.severity, item.code) for item in report.issues._items}
    assert ("info", "SAVE_VERSION") in codes
    assert ("warn", "SAVE_VERSION_UNVERIFIED") not in codes


def test_1_7_domains_decode_and_validate(document_17):
    _, report = document_17
    counts = report.city_json["metadata"]["counters"]
    assert counts["nodes"] == 15358 and counts["buildings"] == 3756
    assert (counts["districts"], counts["park_zones"]) == (2, 2963)
    assert (counts["stops"], counts["transit_lines"], counts["routes"]) == (94, 14, 14)
    metro = [line for line in report.city_json["transit_lines"] if line["kind"] == "METRO"]
    assert len(metro) == 1 and metro[0]["name"] == "地铁1号线"
    metro_stops = [stop for stop in report.city_json["stops"] if stop["kind"] == "METRO"]
    assert len(metro_stops) == 40 and all(stop["name"]["text"] for stop in metro_stops)
    assert (counts["traffic_segments"], counts["traffic_lanes"], counts["traffic_lights"]) == (3420, 7101, 98)
    assert counts["traffic_valid_segments"] == 3173
    roads = [n for n in report.city_json["networks"] if n["kind"] == "ROAD"]
    assert all(n["car_access"]["source"] == "cs2-native-lanes-v1" for n in roads)
    oneway = next(n for n in roads if n["name"] == "Highway Oneway - 2 lanes")
    assert oneway["car_access"]["backward"] == "forbidden" and oneway["car_speed"]["forward"] > 0
    document, errors = validate_document(report.city_json)
    assert errors == []
