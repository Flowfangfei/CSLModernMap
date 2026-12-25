"""内容包 Prefab 目录（离线导出器的可选增强数据源）。

存档只带被引用 prefab 的组件数据，子网格（足迹与高度的真实边界）、UI 分组等在
游戏读档时由内容包重建，不随存档保存。``tools/cs2_content_catalog/extract_prefabs.py``
可离线解析 ``resources.assets`` 与各 ``.cok`` 内容包，生成以 ``"<类型>/<名称>"`` 为键的
``minimal_catalog.json``；本模块在导入时读取它：

- :class:`ContentCatalog`：完整目录的只读访问；:meth:`ContentCatalog.subset_for_save`
  按存档的 PrefabSystem 名称表裁剪出子集并缓存（完整目录约 80 MB，子集只有几 MB）；
- :class:`ContentMeshSource`：把目录里的网格（位置/旋转/包围盒）映射为建筑域的
  ``SubMeshInfo``，使足迹来自真实网格边界（``cs2:mesh-bounds``）而不是地块矩形。

目录不存在时所有功能回退到纯存档推导。``m_RequireState`` 非零的条件变体网格与
占位网格（``m_IsPlaceholder``）不参与足迹与高度，与上游 ``ReadBuildingStructure`` /
``TryMeasureBuildingMesh`` 的参与判定一致。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Callable

from .savegame import SaveGameData

CATALOG_ENV = "CSLMM_CS2_CATALOG"
CATALOG_FILE = "minimal_catalog.json"
CATALOG_DIRNAME = Path("cs2-catalog")

SUB_MESH_HAS_TRANSFORM = 0x200000


class ContentCatalogError(Exception):
    """目录文件无法读取或格式不符。"""


@dataclass(frozen=True)
class CatalogMesh:
    mesh: str
    position: tuple[float, float, float]
    rotation: tuple[float, float, float, float]     # x, y, z, w
    bounds_min: tuple[float, float, float] | None
    bounds_max: tuple[float, float, float] | None
    require_state: int
    is_placeholder: bool

    @property
    def usable(self) -> bool:
        """参与足迹/高度：非占位、非条件变体、有有限包围盒。"""
        return (not self.is_placeholder and self.require_state == 0
                and self.bounds_min is not None and self.bounds_max is not None
                and self.bounds_max[0] > self.bounds_min[0] and self.bounds_max[2] > self.bounds_min[2]
                and self.bounds_max[1] >= self.bounds_min[1])


class ContentCatalog:
    """``minimal_catalog.json`` 的只读视图。"""

    def __init__(self, entries: dict[str, Any], source: str | None = None) -> None:
        self._entries = entries
        self.source = source
        self.schema_version = 1

    @classmethod
    def load(cls, path: str | Path) -> "ContentCatalog":
        path = Path(path)
        try:
            with path.open("rb") as stream:
                data = json.load(stream)
        except (OSError, ValueError) as error:
            raise ContentCatalogError(f"无法读取内容目录 {path}: {error}") from error
        if not isinstance(data, dict):
            raise ContentCatalogError(f"内容目录格式不符（应为对象）: {path}")
        return cls(data, str(path))

    @classmethod
    def discover(cls, explicit: str | Path | None = None, *,
                 user_data_dir: str | Path | None = None) -> "ContentCatalog | None":
        """按顺序查找目录：显式路径 → 环境变量 → 用户数据目录 ``cs2-catalog/``。"""
        candidates: list[Path] = []
        if explicit:
            candidates.append(Path(explicit))
        if os.environ.get(CATALOG_ENV):
            candidates.append(Path(os.environ[CATALOG_ENV]))
        if user_data_dir is not None:
            candidates.append(Path(user_data_dir) / CATALOG_DIRNAME / CATALOG_FILE)
        for candidate in candidates:
            if candidate.is_file():
                return cls.load(candidate)
        return None

    def __len__(self) -> int:
        return len(self._entries)

    def __contains__(self, key: str) -> bool:
        return key in self._entries

    def get(self, type_name: str, name: str) -> dict[str, Any] | None:
        entry = self._entries.get(f"{type_name}/{name}")
        if entry is None and name:
            # 名称中含 "/" 时键会多一段：退化为前缀匹配唯一项。
            prefix = f"{type_name}/{name}/"
            matches = [value for key, value in self._entries.items() if key.startswith(prefix)]
            if len(matches) == 1:
                return matches[0]
        return entry

    def meshes(self, type_name: str, name: str) -> list[CatalogMesh] | None:
        """prefab 的网格列表；目录中没有该 prefab 或没有网格信息时为 ``None``。"""
        entry = self.get(type_name, name)
        if not isinstance(entry, dict) or "meshes" not in entry:
            return None
        result: list[CatalogMesh] = []
        for item in entry.get("meshes") or []:
            if not isinstance(item, dict):
                continue
            position = item.get("position") or {}
            rotation = item.get("rotation") or {}
            if isinstance(rotation.get("value"), dict):    # Unity quaternion 序列化为 {value:{x,y,z,w}}
                rotation = rotation["value"]
            bounds = item.get("bounds") if isinstance(item.get("bounds"), dict) else None
            bmin = bounds.get("min") if bounds else None
            bmax = bounds.get("max") if bounds else None
            try:
                mesh = CatalogMesh(
                    mesh=str(item.get("mesh") or ""),
                    position=(float(position.get("x", 0.0)), float(position.get("y", 0.0)), float(position.get("z", 0.0))),
                    rotation=(float(rotation.get("x", 0.0)), float(rotation.get("y", 0.0)),
                              float(rotation.get("z", 0.0)), float(rotation.get("w", 1.0))),
                    bounds_min=(float(bmin["x"]), float(bmin["y"]), float(bmin["z"])) if bmin else None,
                    bounds_max=(float(bmax["x"]), float(bmax["y"]), float(bmax["z"])) if bmax else None,
                    require_state=int(item.get("require_state") or 0),
                    is_placeholder=bool(item.get("is_placeholder")),
                )
            except (TypeError, ValueError, KeyError):
                continue
            result.append(mesh)
        return result

    # -- 子集缓存 ------------------------------------------------------------

    @staticmethod
    def save_key(save: SaveGameData) -> str:
        digest = hashlib.sha1()
        for entry in save.prefab_entries():
            digest.update(f"{entry.type_name}/{entry.name}\n".encode("utf-8"))
        return f"{save.game_version or 'unknown'}-{digest.hexdigest()[:12]}"

    def subset_for_save(self, save: SaveGameData) -> dict[str, Any]:
        """只保留存档 PrefabSystem 名称表引用到的条目（含网格信息）。"""
        subset: dict[str, Any] = {}
        for entry in save.prefab_entries():
            key = f"{entry.type_name}/{entry.name}"
            value = self._entries.get(key)
            if value is None:
                value = self.get(entry.type_name, entry.name)
            if value is not None:
                subset[key] = value
        return subset

    @classmethod
    def from_subset(cls, subset: dict[str, Any], source: str | None = None) -> "ContentCatalog":
        return cls(subset, source)


def load_subset(save: SaveGameData, full: ContentCatalog, *,
                user_data_dir: str | Path | None = None) -> ContentCatalog:
    """读取（或生成并缓存）某份存档对应的目录子集。

    子集缓存在用户数据目录 ``cs2-catalog/subset-<key>.json``；没有用户数据目录时
    直接在内存中裁剪。
    """
    if user_data_dir is None:
        return ContentCatalog.from_subset(full.subset_for_save(save), full.source)
    folder = Path(user_data_dir) / CATALOG_DIRNAME
    path = folder / f"subset-{full.save_key(save)}.json"
    if path.is_file():
        try:
            with path.open("rb") as stream:
                data = json.load(stream)
            if isinstance(data, dict) and data.get("entries"):
                return cls_from_subset(data["entries"], str(path))
        except (OSError, ValueError):
            pass
    entries = full.subset_for_save(save)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as stream:
            json.dump({"entries": entries, "source": full.source}, stream, ensure_ascii=False)
    except OSError:
        pass
    return ContentCatalog.from_subset(entries, full.source)


def cls_from_subset(entries: dict[str, Any], source: str) -> ContentCatalog:
    return ContentCatalog(entries, source)


class ContentMeshSource:
    """把内容目录的网格映射为建筑域的 ``SubMeshInfo``。"""

    def __init__(self, catalog: "ContentCatalog", prefabs, sub_mesh_info: Callable[..., Any]) -> None:
        self._catalog = catalog
        self._prefabs = prefabs
        self._sub_mesh_info = sub_mesh_info
        self._cache: dict[int, list[Any] | None] = {}
        self.hits = 0
        self.misses = 0

    def sub_meshes(self, prefab_id: int | None):
        if prefab_id is None or int(prefab_id) < 0:
            return None
        cached = self._cache.get(prefab_id, _MISSING)
        if cached is not _MISSING:
            return cached
        entity = self._prefabs.entity_of(int(prefab_id))
        # 存档可能引用目录里已不存在的 prefab（例如被移除的资产）：按“无子网格”处理。
        info = self._prefabs.info_of(entity) if entity is not None else None
        meshes = self._catalog.meshes(info.type_name, info.name) if info is not None else None
        result: list[Any] | None
        if meshes is None:
            result = None
            self.misses += 1
        else:
            result = [self._sub_mesh_info(
                position=mesh.position, rotation=mesh.rotation, flags=SUB_MESH_HAS_TRANSFORM,
                locale_flags=0, bounds_min=mesh.bounds_min, bounds_max=mesh.bounds_max,
                state=0, default_layers=0, available_types=0x1) for mesh in meshes if mesh.usable]
            if not result:
                result = None
            else:
                self.hits += 1
        self._cache[prefab_id] = result
        return result


_MISSING = object()


def mesh_source_for(catalog: ContentCatalog | None, prefabs, sub_mesh_info: Callable[..., Any]):
    """有目录时返回 :class:`ContentMeshSource`，否则 ``None``（建筑域回退到纯存档推导）。"""
    if catalog is None:
        return None
    return ContentMeshSource(catalog, prefabs, sub_mesh_info)
