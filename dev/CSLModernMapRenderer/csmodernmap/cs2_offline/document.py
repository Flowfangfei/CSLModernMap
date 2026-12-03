"""组装 CMM 文档：合并各数据域的输出，补齐元数据并校验。

复刻 ``codemod/CS2/Systems/MapExportUISystem.Document.cs`` 的文档结构。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ..cmm.file_format import check_cmm
from ..cmm.model import MapDocument
from . import CS2OfflineError, CorruptSaveData
from .issues import DomainResult, IssueCollector
from .names import CustomNames
from .prefabs import PrefabCatalog
from .savegame import SaveGameData

EXPORTER_NAME = "cs2-offline-import"
SCHEMA_VERSION = "cmm1.1"

#: 域的执行顺序；节点/网络按此顺序追加，派生目录按键合并。
# 上游 CS2 导出器的 forests / procedural_objects 恒为空，因此没有对应域。
DOMAIN_ORDER: tuple[str, ...] = (
    "terrain", "network", "buildings", "areas", "transit", "traffic",
)

_DOMAIN_MODULES: dict[str, str] = {
    "terrain": "terrain",
    "network": "network",
    "buildings": "buildings",
    "areas": "areas",
    "transit": "transit",
    "traffic": "traffic",
}

LIST_KEYS_MERGED = ("nodes", "networks", "stops", "transit_lines", "routes", "buildings",
                    "districts", "forests", "procedural_objects")
DERIVED_LIST_KEYS = ("stations", "pois", "facility_groups", "labels", "water_bodies")


@dataclass
class ImportOptions:
    domains: tuple[str, ...] = DOMAIN_ORDER
    include_outside_terrain: bool = True
    source_name: str | None = None
    #: 内容包 Prefab 目录（``tools/cs2_content_catalog`` 生成的 minimal_catalog.json）；
    #: ``None`` 时按环境变量 ``CSLMM_CS2_CATALOG`` 与用户数据目录自动查找，``False`` 关闭。
    catalog_path: str | Path | None = None
    #: 界面语言（如 ``zh-HANS``），用于游戏生成名称的名称表；``None`` 读启动器设置，``False`` 关闭。
    locale: str | None | False = None
    extra: dict = field(default_factory=dict)


@dataclass
class ImportReport:
    city_json: dict[str, Any]
    issues: IssueCollector
    counters: dict[str, Any]
    domain_results: dict[str, DomainResult]

    @property
    def error_count(self) -> int:
        return sum(1 for item in self.issues._items if item.severity == "error")

    @property
    def warning_count(self) -> int:
        return sum(1 for item in self.issues._items if item.severity == "warn")

    def summary(self) -> dict[str, Any]:
        return {
            "errors": self.error_count,
            "warnings": self.warning_count,
            "counters": self.counters,
        }


def _load_builder(domain: str) -> Callable[..., DomainResult] | None:
    module_name = _DOMAIN_MODULES.get(domain)
    if module_name is None:
        raise ValueError(f"unknown domain {domain!r}")
    qualified = f"csmodernmap.cs2_offline.domains.{module_name}"
    try:
        module = __import__(qualified, fromlist=["build"])
    except ModuleNotFoundError as error:
        if error.name == qualified:
            return None
        raise
    builder = getattr(module, "build", None)
    if builder is None:
        return None
    return builder


def empty_traffic_snapshot(city_name: str, captured_at: str) -> dict[str, Any]:
    """离线无法取得运行时拥堵快照时的结构兼容空快照。"""
    return {
        "schema_version": "1.2",
        "city_name": city_name,
        "timestamp": captured_at,
        "simulation_paused": True,
        "segments": [],
        "lights": [],
        "stats": {
            "source": "cs2-offline-unavailable",
            "segments": 0, "valid_segments": 0, "lanes": 0, "valid_lanes": 0, "lights": 0,
        },
    }


def map_tile_grid() -> dict[str, Any]:
    return {"columns": 23, "rows": 23, "tile_size_m": 14336.0 / 23.0,
            "origin": [-7168, -7168], "source": "standard"}


def build_document(save: SaveGameData, metadata: dict[str, Any], *,
                   catalog: PrefabCatalog | None = None, names: CustomNames | None = None,
                   options: ImportOptions | None = None) -> ImportReport:
    """运行各域并组装 ``cmm1.1`` 的 ``city.json`` 字典。"""
    options = options or ImportOptions()
    catalog = catalog or PrefabCatalog(save)
    names = names or CustomNames(save)
    city_name = options.source_name or str(metadata.get("cityName") or "")
    exported_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    captured_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    issues = IssueCollector()
    counters: dict[str, Any] = {}
    payload: dict[str, Any] = {}
    derived: dict[str, Any] = {key: [] for key in DERIVED_LIST_KEYS}
    derived["params"] = {}
    extensions_cs2: dict[str, Any] = {}
    results: dict[str, DomainResult] = {}
    shared_state: dict[str, Any] = {}
    # 网络域与交通域共用同一份车道索引（各建一次约需 2 秒）；首次使用时才构建。
    if "network" in options.domains and "traffic" in options.domains:
        shared_state["lane_index"] = _LazyLaneIndex(save)
    mesh_source, catalog_info = _prepare_mesh_source(save, catalog, options)
    if catalog_info is not None:
        extensions_cs2["content_catalog"] = catalog_info
    generated_names, names_info = _prepare_generated_names(save, options)
    if names_info is not None:
        extensions_cs2["generated_names"] = names_info
    elif options.locale is not False:
        issues.warn("NAME_TABLES_UNAVAILABLE",
                    "未找到游戏的本地化名称表（Locale.cok），无法恢复游戏生成的街道、线路与门牌名；"
                    "可用 tools/cs2_content_catalog/extract_locale_names.py 生成后重试")

    for domain in options.domains:
        builder = _load_builder(domain)
        if builder is None:
            issues.warn("DOMAIN_UNAVAILABLE", f"数据域 {domain} 尚未实现，已跳过")
            continue
        result = builder(save, catalog, names, {
            "city_name": city_name,
            "include_outside_terrain": options.include_outside_terrain,
            **options.extra,
            **({"network_state": shared_state["network_state"]} if "network_state" in shared_state else {}),
            # 已导出的建筑列表供区域域对齐设施分组的成员与多部件 id。
            **({"buildings": payload["buildings"]} if "buildings" in payload else {}),
            # 网络与节点的导出结果、保存时刻供交通域生成拥堵快照。
            **({"network_payload": shared_state["network_payload"]} if "network_payload" in shared_state else {}),
            **({"node_payload": shared_state["node_payload"]} if "node_payload" in shared_state else {}),
            "simulation_date": metadata.get("simulationDate"),
            "captured_at": captured_at,
            **({"mesh_source": mesh_source} if mesh_source is not None else {}),
            **({"generated_names": generated_names} if generated_names is not None else {}),
            **({"lane_index": shared_state["lane_index"]} if "lane_index" in shared_state else {}),
        })
        results[domain] = result
        result.merge_into(issues)
        for key, value in result.counters.items():
            counters[key] = value
        for key, value in result.extensions.items():
            if key == "derived_networks" and key in extensions_cs2:
                # 轨道叠加层（网络域）与路线路径（交通域）共用同一张派生表。
                extensions_cs2[key] = {**extensions_cs2[key], **value}
            else:
                extensions_cs2[key] = value
        if domain == "network":
            shared_state["network_payload"] = result.payload.get("networks", [])
            shared_state["node_payload"] = result.payload.get("nodes", [])
        for key, value in result.payload.items():
            if key.startswith("_"):
                # 以下划线开头的键是域间共享状态（如网络域导出的 id 集合），不进入文档。
                shared_state[key[1:]] = value
            elif key in LIST_KEYS_MERGED:
                payload.setdefault(key, []).extend(value or [])
            elif key == "derived":
                for derived_key, derived_value in (value or {}).items():
                    if derived_key in DERIVED_LIST_KEYS:
                        derived.setdefault(derived_key, []).extend(derived_value or [])
                    else:
                        derived[derived_key] = derived_value
            else:
                if key in payload and payload[key] != value:
                    raise CS2OfflineError(f"数据域 {domain} 与其它域都设置了 {key}")
                payload[key] = value

    sea_level = float(payload.get("sea_level", 0.0) or 0.0)
    # 上游的 nodes/networks 计数是含派生节点（交通域追加的路径段）在内的最终总数。
    counters["nodes"] = len(payload.get("nodes", []))
    counters["networks"] = len(payload.get("networks", []))
    if catalog_info is not None:
        catalog_info["hits"] = mesh_source.hits
        counters["buildings_from_content_meshes"] = mesh_source.hits
    traffic = payload.get("traffic")
    if traffic is None:
        traffic = empty_traffic_snapshot(city_name, captured_at)
        issues.warn("TRAFFIC_SNAPSHOT_UNAVAILABLE",
                    "离线导入无法取得运行时交通拥堵快照，交通图层为空")
    issues.warn("SATELLITE_UNAVAILABLE",
                "离线导入无法取得游戏内卫星截图，地图不含卫星图层")
    game_version = getattr(save, "game_version", None)
    if game_version is None:
        issues.warn("SAVE_VERSION_UNVERIFIED",
                    f"存档格式版本 {save.version} 尚未验证：已按已知布局解析，如发现数据异常请反馈")
    else:
        issues.info("SAVE_VERSION", f"存档由《城市：天际线 II》{game_version} 保存，该版本已验证")

    city_json: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "metadata": {
            "origin": {"game": "cs2", "exporter": EXPORTER_NAME, "source_name": city_name},
            "exported_at": exported_at,
            "counters": counters,
            "anonymized": False,
            "crs": "world-meters-y-up; rows=north",
            "source_path": "",
        },
        "sea_level": sea_level,
        "terrain": payload.get("terrain") or {},
        "nodes": payload.get("nodes", []),
        "networks": payload.get("networks", []),
        "buildings": payload.get("buildings", []),
        "districts": payload.get("districts", []),
        "stops": payload.get("stops", []),
        "transit_lines": payload.get("transit_lines", []),
        "routes": payload.get("routes", []),
        "derived": derived,
        "forests": payload.get("forests", []),
        "procedural_objects": payload.get("procedural_objects", []),
        "traffic": traffic,
        "issues": issues.to_list(),
        "extensions": {
            "map_tile_grid": map_tile_grid(),
            "cs2": {
                "game_version": game_version,
                "world": str(metadata.get("mapName") or ""),
                "save_game_version": {
                    "version_version": save.version_version,
                    "version": save.version,
                    "version_extra": save.version_extra,
                },
                "importer": EXPORTER_NAME,
                "domains": [name for name in results],
                **extensions_cs2,
            },
        },
    }
    check_cmm(city_json)
    return ImportReport(city_json, issues, counters, results)


class _LazyLaneIndex:
    """按需构建的 :class:`~csmodernmap.cs2_offline.lanes.LaneIndex` 代理。"""

    def __init__(self, save: SaveGameData) -> None:
        self._save = save
        self._index = None

    def __getattr__(self, name: str):
        if self._index is None:
            from .lanes import LaneIndex
            self._index = LaneIndex(self._save)
        return getattr(self._index, name)


def _prepare_generated_names(save: SaveGameData, options: ImportOptions):
    """有名称表时构造游戏生成名称的生成器；返回 ``(生成器或 None, 摘要或 None)``。"""
    if options.locale is False:
        return None, None
    from .._paths import user_data_dir
    from .generated_names import NamesGenerator
    from .locale import LocaleStore

    try:
        user_data = user_data_dir()
    except Exception:  # noqa: BLE001
        user_data = None
    store = LocaleStore(user_data)
    pair = store.load_with_fallback(options.locale if isinstance(options.locale, str) else None)
    if pair is None:
        return None, None
    def as_tables(table):
        return {"localeId": table.locale_id, "entries": table.entries, "index_counts": table.index_counts}

    generator = NamesGenerator(save, as_tables(pair[0]), as_tables(pair[1]))
    streets = [record for record in generator.street_records().values() if record["name"]]
    info = {
        "locale": pair[0].locale_id,
        "fallback_locale": pair[1].locale_id,
        "streets": len(streets),
        "streets_custom": sum(1 for record in streets if record["custom"]),
        "streets_generated": sum(1 for record in streets if not record["custom"]),
        "districts": sum(1 for record in generator.district_records().values() if record["name"]),
        "lines": sum(1 for record in generator.line_records().values() if record["name"]),
        "stops": sum(1 for record in generator.stop_records().values() if record["name"]),
        "building_addresses": sum(1 for record in generator.building_records().values() if record["name"]),
        "rule": "NameSystem.GetId + RandomLocalizationIndex; BuildingUtils.GetAddress (approx.)",
    }
    return generator, info


def _prepare_mesh_source(save: SaveGameData, catalog: PrefabCatalog, options: ImportOptions):
    """按需加载内容包目录并构造建筑域的网格数据源；没有目录时返回 ``(None, None)``。"""
    if options.catalog_path is False:
        return None, None
    from .._paths import user_data_dir
    from .content import ContentCatalog, ContentMeshSource, load_subset
    from .domains.buildings import SubMeshInfo

    try:
        user_data = user_data_dir()
    except Exception:  # noqa: BLE001 - 无用户数据目录时退化为内存裁剪
        user_data = None
    full = ContentCatalog.discover(options.catalog_path, user_data_dir=user_data)
    if full is None:
        return None, None
    subset = load_subset(save, full, user_data_dir=user_data)
    source = ContentMeshSource(subset, catalog, SubMeshInfo)
    info = {
        "source": "content-catalog",
        "path": subset.source or full.source,
        "game_version": save.game_version,
        "entries": len(subset),
        "hits": source.hits,
    }
    return source, info


def validate_document(city_json: dict[str, Any]) -> tuple[MapDocument, list[str]]:
    """用渲染器的模型校验文档，返回文档与 error 级问题列表。"""
    document = MapDocument.from_dict(city_json)
    found = document.validate()
    errors = [f"{issue.code}: {issue.message}" for issue in found if issue.severity == "error"]
    return document, errors


def write_document(city_json: dict[str, Any], path: str | Path, *,
                   allow_errors: bool = False) -> tuple[MapDocument, list[str]]:
    """校验并写出 ``.cmm``（ZIP）、``.cmm.gz``（gzip JSON）或 ``.json``。"""
    path = Path(path)
    document, errors = validate_document(city_json)
    if errors and not allow_errors:
        raise CS2OfflineError("文档校验失败：" + "; ".join(errors[:10]))
    suffix = path.suffix.casefold()
    name = path.name.casefold()
    if name.endswith(".cmm.gz"):
        import gzip

        text = document.to_json(indent=None)
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write(text)
    elif suffix in (".cmm", ".json"):
        from ..cmm.model import dump_json

        dump_json(document, path, indent=None)
    else:
        raise CS2OfflineError(f"不支持的输出扩展名: {path.name}（请用 .cmm、.cmm.gz 或 .json）")
    return document, errors
