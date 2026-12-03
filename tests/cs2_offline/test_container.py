"""Container, string decoding and filter inverse-transform tests."""
from __future__ import annotations

import struct

import numpy as np
import pytest

from csmodernmap.cs2_offline import CorruptSaveData, CokPackage, read_metadata, read_preview
from csmodernmap.cs2_offline.binary import Reader, unfilter, unfilter_reference


def _filter(data: bytes, stride: int) -> bytes:
    """Forward transform as derived from PipelinePlugin: byte-plane transpose then delta."""
    count = len(data) // stride
    matrix = np.frombuffer(data[: count * stride], dtype=np.uint8).reshape(count, stride).T.copy()
    flat = matrix.tobytes()
    out = bytearray(flat)
    for i in range(len(out) - 1, 0, -1):
        out[i] = (out[i] - out[i - 1]) & 0xFF
    return bytes(out) + data[count * stride:]


@pytest.mark.parametrize("stride", [1, 2, 4, 8, 12, 13, 16, 24, 28, 48, 65])
@pytest.mark.parametrize("count", [1, 2, 3, 7, 16, 40])
def test_unfilter_round_trips_forward_filter(stride, count):
    rng = np.random.default_rng(stride * 100 + count)
    data = bytes(rng.integers(0, 256, size=stride * count, dtype=np.uint8))
    assert unfilter(_filter(data, stride), stride) == data


def test_unfilter_matches_int64_reference_on_real_block():
    rng = np.random.default_rng(42)
    data = bytes(rng.integers(0, 256, size=12 * 5000, dtype=np.uint8))
    filtered = _filter(data, 12)
    assert unfilter(filtered, 12) == unfilter_reference(filtered, 12) == data


def test_unfilter_keeps_trailing_partial_element():
    data = bytes(range(10))
    assert unfilter(_filter(data, 4), 4) == data


def test_unfilter_rejects_non_positive_stride():
    with pytest.raises(ValueError):
        unfilter(b"", 0)


def test_reader_string_uses_utf16_length():
    # "北京丽泽soho" has 8 UTF-16 code units but 16 UTF-8 bytes.
    payload = struct.pack("<i", 8) + "北京丽泽soho".encode("utf-8") + b"\xff"
    reader = Reader(payload)
    assert reader.string() == "北京丽泽soho"
    assert reader.remaining == 1


def test_reader_string_ascii_fast_path_matches():
    payload = struct.pack("<i", 5) + b"Water" + b"\x00"
    reader = Reader(payload)
    assert reader.string() == "Water"
    assert reader.remaining == 1


def test_reader_string_surrogate_pair_counts_two_units():
    text = "\U0001F600A"  # emoji (surrogate pair) + ASCII => 3 UTF-16 units
    payload = struct.pack("<i", 3) + text.encode("utf-8")
    assert Reader(payload).string() == text


def test_reader_rejects_negative_or_truncated():
    with pytest.raises(CorruptSaveData):
        Reader(struct.pack("<i", -1)).string()
    with pytest.raises(CorruptSaveData):
        Reader(b"\x01\x00\x00\x00").string()


def test_container_entries_and_content_ids(save_path):
    with CokPackage(save_path) as package:
        assert sorted(package.kinds) == ["SaveGameData", "SaveGameMetadata", "Texture"]
        assert package.content_id("SaveGameData") == "381d5cde86d53b9fb7ac844312feb8cf"
        assert package.content_id("Texture") == "da892119877ce830d04c67484440d84a"
        entry = package.entry("SaveGameMetadata")
        assert entry is not None and entry.stem == "昭平 3"
        assert package.entry("Missing") is None


def test_container_metadata_json(save_path):
    with CokPackage(save_path) as package:
        metadata = read_metadata(package)
    assert metadata["cityName"] == "昭平"
    assert metadata["mapName"] == "Luzern"
    assert metadata["population"] == 114648
    assert metadata["preview"] == "da892119877ce830d04c67484440d84a"
    assert metadata["saveGameData"] == "381d5cde86d53b9fb7ac844312feb8cf"
    assert len(metadata["contentPrerequisites"]) == 94
    assert metadata["theme"] == "European"


def test_container_preview_decodes_to_rgba(save_path):
    with CokPackage(save_path) as package:
        preview = read_preview(package)
    assert (preview.width, preview.height) == (680, 383)
    assert len(preview.rgba) == 680 * 383 * 4
    # Alpha channel of the first pixels is opaque.
    assert preview.rgba[3::4][:16] == b"\xff" * 16


def test_texture_header_rejects_mismatched_lengths():
    from csmodernmap.cs2_offline.container import decode_payload

    header = bytearray(b"\x05\x00" + struct.pack("<HH", 2, 2) + b"\x00" * 7 + b"\x10" + struct.pack("<I", 999))
    with pytest.raises(CorruptSaveData):
        decode_payload(bytes(header) + b"\x28\xb5\x2f\xfd" + b"\x00" * 8, "Texture")


def test_decode_payload_passes_through_plain_data():
    from csmodernmap.cs2_offline.container import decode_payload

    assert decode_payload(b"plain text") == b"plain text"
