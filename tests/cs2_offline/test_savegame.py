"""SaveGameData framing, tables, block decoding and entity mapping tests."""
from __future__ import annotations

import numpy as np
import pytest

from csmodernmap.cs2_offline import CorruptSaveData, SaveGameData, UnsupportedSaveFormat
from csmodernmap.cs2_offline import savegame as savegame_module
from csmodernmap.cs2_offline.savegame import BUFFER_FORMAT_NAMES, FLAG_EMPTY, FILTER_STRIDES

NODE = np.dtype([("pos", "<f4", 3), ("rot", "<f4", 4)])
EDGE = np.dtype([("start", "<i4"), ("end", "<i4")])
CURVE = np.dtype([("pts", "<f4", (4, 3))])

PLAYABLE_HALF = 7168.0
# Map tiles outside the unlocked area also carry networks; world half-size is 28672.
WORLD_TOLERANCE = 256.0


def test_header_matches_research_findings(save_game):
    assert save_game.buffer_format == 2
    assert BUFFER_FORMAT_NAMES[save_game.buffer_format] == "CompressedZStd"
    assert save_game.version_version == 1
    assert len(save_game.tags) == 43


def test_section_index_matches_tables(save_game):
    assert save_game.section_count == 2017
    assert len(save_game.component_types) == 772
    assert len(save_game.system_types) == 72
    assert len(save_game.archetypes) == 1942
    assert save_game.entity_count == 1066478
    assert save_game.section_count == 3 + len(save_game.archetypes) + len(save_game.system_types)


def test_entity_table_is_contiguous(save_game):
    start = 0
    for archetype in save_game.archetypes:
        assert archetype.entity_start == start
        start += archetype.entity_count
    assert start == save_game.entity_count


def test_archetype_of_uses_bisect_on_starts(save_game):
    for archetype in save_game.archetypes[:50]:
        if archetype.entity_count == 0:
            continue
        assert save_game.archetype_of(archetype.entity_start) == archetype.index
        assert save_game.archetype_of(archetype.entity_end - 1) == archetype.index
        assert save_game.row_of(archetype.entity_end - 1) == archetype.entity_count - 1
    with pytest.raises(ValueError):
        save_game.archetype_of(save_game.entity_count)


def test_all_archetype_sections_close_their_block_chain(save_game):
    undecoded = {}
    for archetype in save_game.archetypes:
        blocks = save_game.archetype_blocks(archetype.index)
        for name, block in blocks.items():
            if not block.decoded:
                undecoded[name] = undecoded.get(name, 0) + 1
    # Variable-length components are expected to stay raw; framing must still be exact.
    assert "Game.Net.Node" not in undecoded
    assert "Game.Net.Edge" not in undecoded
    assert "Game.Net.Curve" not in undecoded


def test_enableable_empty_type_has_mask_only_block(save_game):
    locked = save_game.component("Game.Prefabs.Locked")
    assert locked.flags == FLAG_EMPTY + 16
    for archetype in save_game.archetypes:
        if locked.index in archetype.serializers and archetype.entity_count:
            block = save_game.archetype_blocks(archetype.index)["Game.Prefabs.Locked"]
            assert block.enabled is not None and block.record_size == 0
            assert len(block.enabled) == archetype.entity_count
            break
    else:  # pragma: no cover
        pytest.skip("no archetype with Game.Prefabs.Locked")


def test_unknown_filter_stride_is_flagged_not_fatal(save_game, monkeypatch):
    archetype = save_game.archetypes_with("Game.Net.Edge", "Game.Net.Curve")[0]
    monkeypatch.setattr(savegame_module, "FILTER_STRIDES", {"Game.Net.Node": 28})
    block = save_game.archetype_blocks(archetype)["Game.Net.Curve"]
    assert not block.decoded and "滤波步长" in block.reason
    # Other blocks in the same archetype still decode, so the framing is unaffected.
    assert save_game.archetype_blocks(archetype)["Game.Net.Edge"].decoded
    with pytest.raises(CorruptSaveData):
        block.require()
    monkeypatch.undo()
    assert save_game.archetype_blocks(archetype)["Game.Net.Curve"].decoded


def test_nodes_decode_within_playable_area(save_game):
    archetypes = save_game.archetypes_with("Game.Net.Node")
    positions = np.concatenate([
        save_game.archetype_blocks(a)["Game.Net.Node"].require().records(NODE)["pos"] for a in archetypes])
    assert len(positions) == 13512
    assert np.abs(positions[:, [0, 2]]).max() <= PLAYABLE_HALF + WORLD_TOLERANCE
    assert 0 < positions[:, 1].min() < positions[:, 1].max() < 1000


def test_curves_use_stride_12_not_record_width(save_game):
    archetype = next(a for a in save_game.archetypes_with("Game.Net.Edge", "Game.Net.Curve")
                     if save_game.archetypes[a].entity_count >= 5)
    block = save_game.archetype_blocks(archetype)["Game.Net.Curve"].require()
    assert block.record_size == 48
    assert FILTER_STRIDES["Game.Net.Curve"] == 12
    points = block.records(CURVE)["pts"]
    # Bezier control points of a single road segment are close to each other.
    spans = np.ptp(points.reshape(-1, 4, 3)[:, :, [0, 2]], axis=1)
    assert spans.max() < 2000


def test_edges_reference_node_archetypes(save_game):
    node_index = save_game.component_index("Game.Net.Node")
    total = 0
    for archetype in save_game.archetypes_with("Game.Net.Edge", "Game.Net.Curve"):
        blocks = save_game.archetype_blocks(archetype)
        edges = blocks["Game.Net.Edge"].require().records(EDGE)
        curves = blocks["Game.Net.Curve"].require().records(CURVE)
        assert len(edges) == len(curves)
        total += len(edges)
        for start, end in edges:
            for index in (int(start), int(end)):
                target = save_game.archetypes[save_game.archetype_of(index)]
                assert node_index in target.serializers
    assert total == 12577


def test_prefab_names_resolve_through_prefab_data(save_game):
    entries = save_game.prefab_entries()
    assert len(entries) == 7670
    prefab_data = save_game.component_index("Game.Prefabs.PrefabData")
    names = set()
    for archetype in save_game.archetypes_with("Game.Net.Edge", "Game.Prefabs.PrefabRef"):
        blocks = save_game.archetype_blocks(archetype)
        refs = blocks["Game.Prefabs.PrefabRef"].require().records("<i4")
        for ref in set(refs.tolist()):
            target = save_game.archetypes[save_game.archetype_of(int(ref))]
            assert prefab_data in target.serializers
            row = int(ref) - target.entity_start
            prefab_id = int(save_game.archetype_blocks(target.index)["Game.Prefabs.PrefabData"].records("<i4")[row])
            names.add(entries[prefab_id].name)
    assert {"Large Road", "Medium Road", "Small Road", "Twoway Train Track"} <= names


def test_prefab_entry_names_decode_chinese(save_game):
    names = save_game.prefab_names()
    assert any("北京" in name for name in names.values())


def test_system_segments_are_addressable_by_name(save_game):
    segment = save_game.system_segment("Game.Prefabs.PrefabSystem")
    assert segment.data[:4] == len(segment.data[4:]).to_bytes(4, "little")
    with pytest.raises(KeyError):
        save_game.system_segment("Game.DoesNotExist")


def test_buffer_block_decodes_areas_nodes(save_game):
    archetype = next(a for a in save_game.archetypes_with("Game.Areas.Node")
                     if save_game.archetypes[a].entity_count >= 2)
    block = save_game.archetype_blocks(archetype)["Game.Areas.Node"].require()
    assert block.element_size == 16
    assert len(block.lengths) == save_game.archetypes[archetype].entity_count
    assert sum(block.lengths) * 16 == len(block.data)


def test_corrupt_and_unsupported_inputs_raise():
    # bufferFormat = 0 (Raw) is recognised but not supported yet.
    with pytest.raises(UnsupportedSaveFormat):
        SaveGameData(b"\x00" * 64)
    # Declared metadata block longer than the buffer.
    truncated = b"\x40\x00\x00\x00" + b"\x01" + b"\x02" + b"\x00" * 8 + b"\x02\x2a\x00"
    with pytest.raises(CorruptSaveData):
        SaveGameData(truncated)
    # Unknown buffer format.
    with pytest.raises(UnsupportedSaveFormat):
        SaveGameData(b"\x0e\x00\x00\x00" + b"\x01" + b"\x00" * 12 + b"\x07\x00\x00")


def test_component_record_width_mismatch_is_reported(save_game):
    archetype = save_game.archetypes_with("Game.Net.Edge")[0]
    block = save_game.archetype_blocks(archetype)["Game.Net.Edge"].require()
    with pytest.raises(ValueError):
        block.records("<i4")
