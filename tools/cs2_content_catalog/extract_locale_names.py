"""Extract name tables from the game's Locale.cok for the offline exporter.

Usage: python extract_locale_names.py --game-dir "<game>" [--out <catalog dir>] [--locale zh-HANS]
Writes locale_<id>.json (name-related entries only) for every language in
Locale.cok plus source.json (game_dir) so the importer can find the game later.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "dev" / "CSLModernMapRenderer"))

from csmodernmap.cs2_offline.locale import FALLBACK_LOCALE, detect_language, locale_ids_in_cok, write_name_tables  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game-dir", default=os.environ.get("CS2_GAME_DIR"), help="Cities: Skylines II installation directory")
    parser.add_argument("--out", default=None, help="output directory (default: <user data>/cs2-catalog)")
    parser.add_argument("--locale", default=None, help="only report/extract this locale (default: launcher language + all)")
    parser.add_argument("--mods", default=None, help="Paradox Mods cache directory (default: auto; 'none' to skip)")
    args = parser.parse_args(argv)
    if not args.game_dir or not (Path(args.game_dir) / "Cities2_Data" / "Content" / "Game" / "Locale.cok").is_file():
        parser.error("Locale.cok not found; pass --game-dir")
    out = Path(args.out) if args.out else None
    if out is None:
        from csmodernmap._paths import user_data_dir
        out = user_data_dir() / "cs2-catalog"
    ids = write_name_tables(args.game_dir, out, mods_dir=None if (args.mods or "").lower() == "none" else args.mods)
    language = args.locale or detect_language()
    print(f"launcher language: {language} (fallback {FALLBACK_LOCALE})")
    print(f"wrote {len(ids)} name tables to {out}: {', '.join(ids)}")
    from csmodernmap.cs2_offline.locale import default_mods_dir
    print(f"mod/content packages: {default_mods_dir() if (args.mods or '').lower() != 'none' else 'skipped'}")
    if language not in ids:
        print(f"warning: {language} is not in Locale.cok; the importer will fall back to {FALLBACK_LOCALE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
