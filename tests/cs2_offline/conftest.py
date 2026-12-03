"""Shared fixtures for the offline CS2 importer tests.

Only the copied save under ``tests/fixtures/saves`` may be read. The file is
kept out of git; tests that need it skip when it is absent.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dev" / "CSLModernMapRenderer"))

FIXTURE_DIR = ROOT / "tests" / "fixtures" / "saves"
FIXTURE_PATH = FIXTURE_DIR / "昭平 3.cok"      # 游戏版本 1.6.4f1
FIXTURE_PATH_17 = FIXTURE_DIR / "昭平 4.cok"   # 游戏版本 1.7.0f1
FIXTURE_SHA256 = "071ebf5410a4f8c8a936b90110987d694f3f89a9b63982bf69c8f23080493646"
FIXTURE_17_SHA256 = "eaa6c8d54920a5f623dde17bab9bb346a6b7b55ef17acb8b230ec1877e727dd1"


def _fixture_available() -> bool:
    return FIXTURE_PATH.is_file()


@pytest.fixture(scope="session")
def save_path() -> Path:
    if not _fixture_available():
        pytest.skip(f"save fixture missing: {FIXTURE_PATH}")
    return FIXTURE_PATH


@pytest.fixture(scope="session")
def save_17_path() -> Path:
    """1.7.0f1 保存的存档（昭平 4）；缺失时跳过。"""
    if not FIXTURE_PATH_17.is_file():
        pytest.skip(f"save fixture missing: {FIXTURE_PATH_17}")
    return FIXTURE_PATH_17


@pytest.fixture(scope="session")
def save_game_data_bytes(save_path):
    from csmodernmap.cs2_offline import CokPackage

    with CokPackage(save_path) as package:
        return package.entry("SaveGameData").data


@pytest.fixture(scope="session")
def save_game(save_game_data_bytes):
    from csmodernmap.cs2_offline import SaveGameData

    return SaveGameData(save_game_data_bytes, cache_sections=4096)
