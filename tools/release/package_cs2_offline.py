"""Package the offline CS2 save exporter (Python sources + command-line entry) as a zip.

用法：
    python tools/release/package_cs2_offline.py [--output artifacts]

产物：``CS2OfflineExporter-<version>-py3.zip`` 与 ``SHA256SUMS.txt``。包内是渲染器引擎的
Python 源码子集（``main.py``、``csmodernmap`` 包、i18n 资源）、依赖清单与许可文件，
解压后 ``pip install -r requirements.txt`` 即可用 ``python main.py import-cok`` 转换存档。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[2]
RENDERER = ROOT / "dev/CSLModernMapRenderer"

README = """CS2OfflineExporter — 《城市：天际线 II》存档离线导出器
==========================================================

不启动游戏，把存档（.cok）转换成 CSLModernMap 查看器可打开的 .cmm / .cmm.gz。

要求：Windows / macOS / Linux，Python 3.12 或更新版本。

安装：
    pip install -r requirements.txt

使用：
    python main.py import-cok "存档路径\\城市.cok" -o "城市.cmm.gz" --report 导入摘要.json

说明：
- 存档只读，不会被修改；--no-outside-terrain 只保留可玩区地形（默认含地图外区域）。
- 生成的 .cmm / .cmm.gz 用 CSLModernMap 查看器打开并出图（本 fork 的 Releases 提供渲染器包）。
  本包只负责转换，不包含渲染所需的字体与前端资源。
- 可恢复地形与水域、道路/轨道/步道、建筑与功能分类、功能区、公共交通、自定义名称；
  交通拥堵快照、卫星图与游戏自动生成的名称不可恢复，会以警告列出。
- 目前在游戏版本 1.6.4f1 的存档上验证；其它版本若布局变化会明确报错。
- 许可：GPL-3.0-only（见 LICENSE、LICENSING.md、THIRD_PARTY_NOTICES.md）。
- 上游项目：https://github.com/Liuiuera/CSLModernMap

CS2OfflineExporter — offline Cities: Skylines II save exporter
==============================================================

Converts .cok save games into viewer-ready .cmm / .cmm.gz maps without launching the game.

Requirements: Python 3.12+ (Windows, macOS or Linux). Install with `pip install -r requirements.txt`,
then run `python main.py import-cok "save.cok" -o "city.cmm.gz"`. Open the result in the CSLModernMap
viewer to render maps; this package only converts and bundles no rendering resources.
Saves are read-only. Traffic snapshots, satellite imagery and game-generated names are not recoverable.
Verified with save format 1.6.4f1. License: GPL-3.0-only.
"""

REQUIRED = (
    "main.py", "requirements.txt", "csmodernmap/__init__.py", "csmodernmap/cs2_offline/__init__.py",
    "csmodernmap/cs2_offline/cli.py", "csmodernmap/cs2_offline/importer.py",
    "resources/i18n/languages.json",
)


def collect() -> list[tuple[Path, str]]:
    files: list[tuple[Path, str]] = []
    files.append((RENDERER / "main.py", "main.py"))
    files.append((RENDERER / "requirements.txt", "requirements.txt"))
    for path in sorted((RENDERER / "csmodernmap").rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix in {".py", ".yaml", ".yml", ".json"}:
            files.append((path, path.relative_to(RENDERER).as_posix()))
    for path in sorted((RENDERER / "resources/i18n").rglob("*")):
        if path.is_file():
            files.append((path, path.relative_to(RENDERER).as_posix()))
    for path in sorted((RENDERER / "styles").rglob("*")):
        if path.is_file():
            files.append((path, path.relative_to(RENDERER).as_posix()))
    for name in ("LICENSE", "LICENSING.md", "THIRD_PARTY_NOTICES.md"):
        files.append((ROOT / name, name))
    return files


def package(output: Path) -> Path:
    version = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+[A-Za-z]?(?:[-+][A-Za-z0-9.-]+)?", version):
        raise ValueError("Invalid version.json version")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"CS2OfflineExporter-{version}-py3.zip"
    if archive.exists():
        raise FileExistsError(archive)
    files = collect()
    names = {name for _, name in files}
    missing = [name for name in REQUIRED if name not in names]
    if missing:
        raise ValueError("Exporter files are missing: " + ", ".join(missing))
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path, name in files:
            bundle.write(path, Path("CS2OfflineExporter") / name)
        bundle.writestr("CS2OfflineExporter/README.txt", README)
        bundle.writestr("CS2OfflineExporter/BUILD-INFO.json", json.dumps(
            {"product": "CS2OfflineExporter", "version": version, "commit": commit,
             "python": "3.12+", "upstream": "https://github.com/Liuiuera/CSLModernMap"}, indent=2) + "\n")
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    (output / "SHA256SUMS.txt").write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    print(archive)
    return archive


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts/cs2-offline")
    args = parser.parse_args()
    package(args.output.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
