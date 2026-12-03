"""命令行：把《城市：天际线 II》存档（.cok）转换为 CSLModernMap 地图（.cmm/.cmm.gz）。

用法::

    python -m csmodernmap.cs2_offline.cli <存档.cok> [-o 输出.cmm.gz] [--report report.json]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import CokPackage, CS2OfflineError, SaveGameData, read_metadata
from .document import DOMAIN_ORDER, ImportOptions, build_document, write_document


def _add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("save", help="存档 .cok 路径（只读）")
    parser.add_argument("-o", "--output", default=None,
                        help="输出路径：.cmm（ZIP）、.cmm.gz（gzip JSON）或 .json；默认与存档同名 .cmm.gz")
    parser.add_argument("--domains", default=None,
                        help="逗号分隔的数据域列表，默认全部：" + ",".join(DOMAIN_ORDER))
    parser.add_argument("--report", default=None, help="把导入摘要写成 JSON")
    parser.add_argument("--allow-errors", action="store_true",
                        help="文档校验出现 error 级问题时仍然写出")
    parser.add_argument("--no-outside-terrain", action="store_true",
                        help="不包含可玩区之外的地形")
    parser.add_argument("--catalog", default=None, metavar="PATH",
                        help="内容包 Prefab 目录 minimal_catalog.json（tools/cs2_content_catalog 生成）；"
                             "缺省按环境变量 CSLMM_CS2_CATALOG 与用户数据目录查找，none 关闭")
    parser.add_argument("--locale", default=None, metavar="LANG",
                        help="游戏界面语言（如 zh-HANS），用于恢复游戏生成的名称；缺省读启动器设置，none 关闭")


def convert(save_path: str | Path, output: str | Path | None = None, *,
            domains: tuple[str, ...] | None = None, report_path: str | Path | None = None,
            allow_errors: bool = False, include_outside_terrain: bool = True,
            catalog_path: str | Path | None = None, locale: str | None = None) -> dict:
    source = Path(save_path)
    if output is None:
        output = source.with_suffix(".cmm.gz")
    started = time.perf_counter()
    with CokPackage(source) as package:
        metadata = read_metadata(package)
        raw = package.entry("SaveGameData")
        if raw is None:
            raise CS2OfflineError(f"存档缺少 SaveGameData 条目: {source}")
        save = SaveGameData(raw.data, cache_sections=4096)
    options = ImportOptions(
        domains=tuple(domains) if domains else DOMAIN_ORDER,
        include_outside_terrain=include_outside_terrain,
        catalog_path=False if (catalog_path is not None and str(catalog_path).lower() == "none") else catalog_path,
        locale=False if (locale is not None and str(locale).lower() == "none") else locale,
    )
    report = build_document(save, metadata, options=options)
    document, errors = write_document(report.city_json, output, allow_errors=allow_errors)
    elapsed = time.perf_counter() - started
    summary = {
        "source": str(source),
        "output": str(output),
        "city_name": report.city_json["metadata"]["origin"]["source_name"],
        "map_name": metadata.get("mapName"),
        "elapsed_seconds": round(elapsed, 2),
        "domains": list(report.domain_results),
        "content_catalog": report.city_json["extensions"]["cs2"].get("content_catalog"),
        "generated_names": report.city_json["extensions"]["cs2"].get("generated_names"),
        "counters": report.counters,
        "errors": errors,
        "warnings": [item.message for item in report.issues._items if item.severity == "warn"],
        "counts": {
            "nodes": len(document.nodes), "networks": len(document.networks),
            "buildings": len(document.buildings), "districts": len(document.districts),
            "stops": len(document.stops), "transit_lines": len(document.transit_lines),
            "routes": len(document.routes),
        },
    }
    if report_path:
        Path(report_path).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cs2_offline", description=__doc__.splitlines()[0])
    _add_arguments(parser)
    args = parser.parse_args(argv)
    domains = tuple(item.strip() for item in args.domains.split(",") if item.strip()) if args.domains else None
    try:
        summary = convert(args.save, args.output, domains=domains, report_path=args.report,
                          allow_errors=args.allow_errors,
                          include_outside_terrain=not args.no_outside_terrain,
                          catalog_path=args.catalog, locale=args.locale)
    except CS2OfflineError as error:
        print(f"导入失败: {error}", file=sys.stderr)
        return 2
    counts = summary["counts"]
    print(f"{summary['city_name']}: 节点 {counts['nodes']} 网络 {counts['networks']} "
          f"建筑 {counts['buildings']} 区划 {counts['districts']} 站点 {counts['stops']} "
          f"线路 {counts['transit_lines']} 路线 {counts['routes']} → {summary['output']} "
          f"({summary['elapsed_seconds']}s, 错误 {len(summary['errors'])}, 警告 {len(summary['warnings'])})")
    return 0 if not summary["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
