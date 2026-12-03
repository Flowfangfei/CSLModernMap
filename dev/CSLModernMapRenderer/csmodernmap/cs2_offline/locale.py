"""游戏本地化名称表（``Locale.cok``）的读取、筛选与缓存。

``.loc``（``LocalizationCompiler::WriteLocale``）：``u16 version; str systemLanguage; str
localeId; str localizedName; i32 n; {str id; str value}×n; i32 m; {str group; i32 count}×m``，
字符串为 7-bit 长度前缀 + UTF-8。``Locale.cok`` 是未压缩的 ZIP，内含 12 种语言的 ``<locale>.loc``。

导入器只需要名称相关的条目（街道/区域/城市/品牌/线路名与地址格式串），首次使用时从
``Locale.cok`` 筛选并缓存为 ``cs2-catalog/locale_<locale>.json``；界面语言取自启动器的
``launcher-settings.json``（``system.language``），找不到时回退 ``en-US``。
"""
from __future__ import annotations

import json
import os
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

LOCALE_ENV = "CSLMM_CS2_LOCALE"          # 界面语言（如 zh-HANS）；缺省读启动器设置
GAME_DIR_ENV = "CS2_GAME_DIR"
MODS_DIR_ENV = "CS2_PDX_MODS"            # Paradox 模组缓存目录；缺省用启动器的 .cache/Mods/pdx_mods
CACHE_VERSION = 2                           # 名称表缓存格式版本；旧版本（不含模组条目）视为过期
MODS_DIR = Path("AppData") / "LocalLow" / "Colossal Order" / "Cities Skylines II" / ".cache" / "Mods" / "pdx_mods"
FALLBACK_LOCALE = "en-US"
LOCALE_COK = Path("Cities2_Data") / "Content" / "Game" / "Locale.cok"
LAUNCHER_SETTINGS = Path("AppData") / "LocalLow" / "Colossal Order" / "Cities Skylines II" / "launcher-settings.json"
DEFAULT_GAME_DIRS = (
    r"C:\Program Files (x86)\Steam\steamapps\common\Cities Skylines II",
    r"D:\Steam\steamapps\common\Cities Skylines II",
    r"D:\User App\Steam\steamapps\common\Cities Skylines II",
)


def _read_7bit(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _read_str(data: bytes, pos: int) -> tuple[str, int]:
    length, pos = _read_7bit(data, pos)
    return data[pos:pos + length].decode("utf-8"), pos + length


@dataclass
class LocaleTables:
    locale_id: str
    entries: dict[str, str] = field(default_factory=dict)
    index_counts: dict[str, int] = field(default_factory=dict)

    def get(self, key: str | None, default: str | None = None) -> str | None:
        if not key:
            return default
        return self.entries.get(key, default)


def parse_loc(data: bytes) -> LocaleTables:
    pos = 2                                   # u16 version
    _system_language, pos = _read_str(data, pos)
    locale_id, pos = _read_str(data, pos)
    _localized_name, pos = _read_str(data, pos)
    count = int.from_bytes(data[pos:pos + 4], "little")
    pos += 4
    entries: dict[str, str] = {}
    for _ in range(count):
        key, pos = _read_str(data, pos)
        value, pos = _read_str(data, pos)
        entries[key] = value
    group_count = int.from_bytes(data[pos:pos + 4], "little")
    pos += 4
    index_counts: dict[str, int] = {}
    for _ in range(group_count):
        key, pos = _read_str(data, pos)
        index_counts[key] = int.from_bytes(data[pos:pos + 4], "little")
        pos += 4
    return LocaleTables(locale_id, entries, index_counts)


def read_locale_cok(path: str | Path, locale: str) -> LocaleTables:
    with zipfile.ZipFile(path) as archive:
        return parse_loc(archive.read(f"{locale}.loc"))


def locale_ids_in_cok(path: str | Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        return sorted(name[:-4] for name in archive.namelist() if name.endswith(".loc"))


def is_name_entry(key: str) -> bool:
    """名称相关的条目：街道/区域/城市/品牌/线路名与地址格式串（``Assets.*NAME*``）。"""
    return key.startswith("Assets.") and "NAME" in key


def name_entries(tables: LocaleTables) -> dict[str, str]:
    return {key: value for key, value in tables.entries.items() if is_name_entry(key)}


def detect_language(user_home: str | Path | None = None) -> str:
    """界面语言：环境变量 → 启动器设置 → ``en-US``。"""
    explicit = os.environ.get(LOCALE_ENV)
    if explicit:
        return explicit
    home = Path(user_home) if user_home else Path.home()
    try:
        settings = json.loads((home / LAUNCHER_SETTINGS).read_text(encoding="utf-8"))
        language = settings.get("system", {}).get("language")
        if language:
            return str(language)
    except (OSError, ValueError, AttributeError):
        pass
    return FALLBACK_LOCALE


def game_dir_candidates(catalog_dir: str | Path | None = None) -> list[Path]:
    candidates: list[Path] = []
    if os.environ.get(GAME_DIR_ENV):
        candidates.append(Path(os.environ[GAME_DIR_ENV]))
    if catalog_dir is not None:
        try:
            source = json.loads((Path(catalog_dir) / "source.json").read_text(encoding="utf-8"))
            if source.get("game_dir"):
                candidates.append(Path(source["game_dir"]))
        except (OSError, ValueError, AttributeError):
            pass
    candidates.extend(Path(path) for path in DEFAULT_GAME_DIRS)
    result: list[Path] = []
    for candidate in candidates:
        if (candidate / LOCALE_COK).is_file() and candidate not in result:
            result.append(candidate)
    return result


def default_mods_dir() -> Path:
    if os.environ.get(MODS_DIR_ENV):
        return Path(os.environ[MODS_DIR_ENV])
    return Path.home() / MODS_DIR


def read_mod_name_entries(mods_dir: str | Path, locale: str) -> dict[str, str]:
    """读取模组/内容包 ``.cok`` 里 ``*_<locale>.loc`` 的名称条目（官方 DLC 与模组的名称都在这里）。

    多个包定义同一 key 时后读的覆盖先读的（按文件名排序，保证结果稳定）。
    """
    mods_dir = Path(mods_dir)
    entries: dict[str, str] = {}
    if not mods_dir.is_dir():
        return entries
    for package in sorted(mods_dir.rglob("*.cok")):
        try:
            with zipfile.ZipFile(package) as archive:
                for name in sorted(archive.namelist()):
                    if not name.lower().endswith(f"_{locale.lower()}.loc"):
                        continue
                    try:
                        tables = parse_loc(archive.read(name))
                    except (ValueError, UnicodeDecodeError, IndexError, zipfile.BadZipFile):
                        continue
                    entries.update(name_entries(tables))
        except (OSError, zipfile.BadZipFile):
            continue
    return entries


def merged_name_entries(game_dir: Path | None, mods_dir: Path | None, locale: str) -> tuple[dict[str, str], dict[str, int]]:
    """官方 ``Locale.cok`` + 内容包/模组 ``.loc`` 的名称条目（后者覆盖前者）。"""
    entries: dict[str, str] = {}
    index_counts: dict[str, int] = {}
    if game_dir is not None:
        full = read_locale_cok(game_dir / LOCALE_COK, locale)
        entries.update(name_entries(full))
        index_counts.update(full.index_counts)
    if mods_dir is not None:
        entries.update(read_mod_name_entries(mods_dir, locale))
    return entries, index_counts


class LocaleStore:
    """按语言加载名称表：缓存文件 → ``Locale.cok``（筛选后写缓存）。"""

    def __init__(self, user_data_dir: str | Path | None, *, catalog_dir: str | Path | None = None,
                 mods_dir: str | Path | None | bool = True) -> None:
        self.user_data_dir = Path(user_data_dir) if user_data_dir is not None else None
        self.catalog_dir = Path(catalog_dir) if catalog_dir is not None else None
        #: 模组/内容包缓存目录；``True`` 用默认位置，``False``/``None`` 不读。
        self.mods_dir = default_mods_dir() if mods_dir is True else (Path(mods_dir) if mods_dir else None)
        self._cache: dict[str, LocaleTables | None] = {}

    def _cache_path(self, locale: str) -> Path | None:
        if self.user_data_dir is None:
            return None
        return self.user_data_dir / "cs2-catalog" / f"locale_{locale}.json"

    def available_locales(self) -> list[str]:
        for game_dir in game_dir_candidates(self.catalog_dir):
            try:
                return locale_ids_in_cok(game_dir / LOCALE_COK)
            except (OSError, zipfile.BadZipFile, KeyError):
                continue
        return []

    def load(self, locale: str) -> LocaleTables | None:
        """返回只含名称条目的表；游戏目录与缓存都没有时为 ``None``。"""
        if locale in self._cache:
            return self._cache[locale]
        tables: LocaleTables | None = None
        path = self._cache_path(locale)
        if path is not None and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("version") != CACHE_VERSION:
                    tables = None
                else:
                    tables = LocaleTables(data["locale"], data["entries"], data.get("index_counts", {}))
            except (OSError, ValueError, KeyError):
                tables = None
        if tables is None:
            for game_dir in game_dir_candidates(self.catalog_dir):
                try:
                    entries, index_counts = merged_name_entries(game_dir, self.mods_dir, locale)
                except (OSError, zipfile.BadZipFile, KeyError):
                    continue
                tables = LocaleTables(locale, entries, index_counts)
                if path is not None:
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(json.dumps({"version": CACHE_VERSION, "locale": locale,
                                                    "entries": tables.entries, "index_counts": tables.index_counts},
                                                   ensure_ascii=False), encoding="utf-8")
                    except OSError:
                        pass
                break
        self._cache[locale] = tables
        return tables

    def load_with_fallback(self, locale: str | None = None) -> tuple[LocaleTables, LocaleTables] | None:
        """``(界面语言表, en-US 备用表)``；界面语言就是 en-US 时两个表相同。"""
        locale = locale or detect_language()
        primary = self.load(locale)
        if primary is None:
            return None
        if locale == FALLBACK_LOCALE:
            return primary, primary
        fallback = self.load(FALLBACK_LOCALE) or primary
        return primary, fallback


def write_name_tables(game_dir: str | Path, out_dir: str | Path, *, mods_dir: str | Path | None = None) -> list[str]:
    """把各语言的名称条目（官方 ``Locale.cok`` + 模组/内容包 ``.loc``）写入 ``locale_<id>.json``。"""
    game_dir = Path(game_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    mods = default_mods_dir() if mods_dir is None else (Path(mods_dir) if mods_dir else None)
    for locale in locale_ids_in_cok(game_dir / LOCALE_COK):
        entries, index_counts = merged_name_entries(game_dir, mods, locale)
        (out_dir / f"locale_{locale}.json").write_text(json.dumps(
            {"version": CACHE_VERSION, "locale": locale, "entries": entries, "index_counts": index_counts},
            ensure_ascii=False), encoding="utf-8")
        written.append(locale)
    (out_dir / "source.json").write_text(json.dumps({"game_dir": str(game_dir)}, ensure_ascii=False), encoding="utf-8")
    return written
