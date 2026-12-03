"""Hardware tier detection and the CI tier override."""
from __future__ import annotations

import pytest

from csmodernmap import system_info


@pytest.mark.parametrize("value, expected", [
    ("high", "高"), ("HIGH", "高"), ("高", "高"),
    ("mid", "中"), ("medium", "中"), ("中", "中"),
    ("low", "低"), (" 低 ", "低"),
])
def test_forced_tier_accepts_aliases(monkeypatch, value, expected):
    monkeypatch.setenv(system_info.TIER_ENV, value)
    assert system_info.forced_tier() == expected
    tier = system_info.detect_tier()
    assert tier["tier"] == expected
    assert tier["recommend"] == system_info.TIER_RECOMMEND[expected]


def test_unknown_or_missing_override_falls_back_to_hardware(monkeypatch):
    monkeypatch.setenv(system_info.TIER_ENV, "ultra")
    assert system_info.forced_tier() is None
    assert system_info.detect_tier()["tier"] in {"低", "中", "高"}
    monkeypatch.delenv(system_info.TIER_ENV, raising=False)
    assert system_info.forced_tier() is None


def test_automatic_antialias_follows_tier(monkeypatch):
    monkeypatch.setenv(system_info.TIER_ENV, "low")
    assert system_info.automatic_antialias() is False
    monkeypatch.setenv(system_info.TIER_ENV, "high")
    assert system_info.automatic_antialias() is True


def test_recommendations_cover_both_keys():
    for recommend in system_info.TIER_RECOMMEND.values():
        assert set(recommend) == {"aa", "memfriendly"}
