"""Transit domain: lines, stops, routes and STOP_LINE path segments."""
from __future__ import annotations

from collections import Counter

import pytest

from csmodernmap.cmm.model import MapDocument, Route, Stop, TransitLine
from csmodernmap.cs2_offline.domains import transit
from csmodernmap.cs2_offline.names import CustomNames
from csmodernmap.cs2_offline.prefabs import PrefabCatalog

TRANSPORT_TYPES = {0: "BUS", 1: "TRAIN", 3: "TRAM", 4: "SHIP", 6: "HELICOPTER", 7: "AIRPLANE",
                   8: "METRO", 11: "FERRY"}


@pytest.fixture(scope="module")
def network_payload(save_game):
    """站点锚定在道路节点上，因此交通域需要与网络域联合验证。"""
    from csmodernmap.cs2_offline.domains import network

    result = network.build(save_game, PrefabCatalog(save_game), CustomNames(save_game), {"city_name": "昭平"})
    return result.payload


@pytest.fixture(scope="module")
def transit_result(save_game, network_payload):
    return transit.build(save_game, PrefabCatalog(save_game), CustomNames(save_game),
                         {"city_name": "昭平", "network_state": network_payload["_network_state"]})


def test_transport_type_mapping_follows_upstream():
    assert {t: transit.map_stop_kind(t) for t in TRANSPORT_TYPES} == TRANSPORT_TYPES
    assert transit.map_stop_kind(99) == "OTHER"
    assert transit.map_line_type_keyword(8) == "Metro"


def test_fixture_counts_and_kinds(transit_result):
    payload = transit_result.payload
    assert transit_result.counters == {"stops": 74, "transit_lines": 14, "routes": 14}
    lines = Counter(line["kind"] for line in payload["transit_lines"])
    assert lines == {"TRAIN": 7, "SHIP": 6, "METRO": 1}
    stops = Counter(stop["kind"] for stop in payload["stops"])
    assert stops["TRAIN"] == 22 and stops["METRO"] == 20 and stops["SHIP"] == 8
    networks = Counter(net["kind"] for net in payload["networks"])
    assert networks == {"STOP_LINE": 3507}
    assert all(net["path_segment_ids"] == [] for net in payload["networks"])


def test_line_colors_are_valid_rgba(transit_result):
    for line in transit_result.payload["transit_lines"]:
        record = TransitLine.from_dict(line)
        assert len(record.user_color) == 4 and all(0 <= v <= 255 for v in record.user_color)
        assert record.kind.value in {"TRAIN", "SHIP", "METRO"}


def test_routes_reference_existing_objects_and_validate(transit_result, network_payload):
    payload = transit_result.payload
    stop_ids = {stop["id"] for stop in payload["stops"]}
    line_ids = {line["id"] for line in payload["transit_lines"]}
    for route in payload["routes"]:
        record = Route.from_dict(route)
        assert record.line_id in line_ids
        assert set(record.stop_ids) <= stop_ids
        assert record.direction.value in {"outbound", "inbound", "loop"}
        for leg in record.legs or []:
            assert 0 <= leg.from_stop_index < len(record.stop_ids)
            assert 0 <= leg.to_stop_index < len(record.stop_ids)
    for segment in payload["networks"]:
        assert segment["transit_for"] is not None and len(segment["geometry"]["points"]) >= 2
    document = MapDocument.from_dict({
        "schema_version": "cmm1.1",
        "metadata": {"origin": {"game": "cs2", "exporter": "t", "source_name": "t"}},
        "sea_level": 0, "terrain": {}, "buildings": [], "districts": [],
        "nodes": network_payload["nodes"] + payload["nodes"],
        "networks": network_payload["networks"] + payload["networks"],
        "stops": payload["stops"], "transit_lines": payload["transit_lines"],
        "routes": payload["routes"], "derived": {},
    })
    errors = [issue for issue in document.validate() if issue.severity == "error"]
    assert errors == []


def test_stops_load_through_model(transit_result):
    for stop in transit_result.payload["stops"]:
        record = Stop.from_dict(stop)
        assert record.name_kind in {"station", "template", "unknown"}
        assert record.position.x == round(record.position.x, 3)
    ship = [stop for stop in transit_result.payload["stops"] if stop["kind"] == "SHIP"]
    assert ship and all("Ship" in stop["source_raw"] for stop in ship)


def test_options_ignore_unrelated_keys(save_game):
    options = transit._as_options({"city_name": "x", "include_outside_terrain": True,
                                   "network_state": None, "next_node_id": -5})
    assert options.next_node_id == -5 and options.node_ids is None
