"""应用边界桥接：让渲染器像打开地图文件一样打开 CS2 存档（.cok）。

转换结果按存档内容哈希缓存在用户数据目录，重复打开同一存档不会重复解析。
"""
from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import Callable

from . import CS2OfflineError, CokPackage, SaveGameData, read_metadata
from .document import DOMAIN_ORDER, ImportOptions, build_document, write_document

Progress = Callable[[float, str], None]

CACHE_DIRNAME = Path("cache") / "cs2-imports"


def _progress(progress: Progress | None, fraction: float, message: str) -> None:
    if progress is not None:
        try:
            progress(fraction, message)
        except Exception:  # noqa: BLE001 - 进度回调不能中断导入
            pass


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def cache_path_for(path: Path, digest: str, cache_dir: Path | None = None) -> Path:
    if cache_dir is None:
        from .._paths import user_data_dir

        cache_dir = user_data_dir() / CACHE_DIRNAME
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{path.stem}.{digest[:16]}.cmm.gz"


def import_cok(path: str | Path, *, progress: Progress | None = None,
               cache_dir: Path | None = None, use_cache: bool = True,
               options: ImportOptions | None = None) -> Path:
    """把存档转换为 CMM 并返回可交给渲染器加载的 ``.cmm.gz`` 路径。"""
    source = Path(path)
    if not source.is_file():
        raise CS2OfflineError(f"存档不存在: {source}")
    _progress(progress, 0.02, "计算存档指纹")
    digest = file_digest(source)
    target = cache_path_for(source, digest, cache_dir)
    if use_cache and target.is_file():
        _progress(progress, 1.0, "使用已缓存的离线导入结果")
        return target
    _progress(progress, 0.08, "读取存档容器")
    with CokPackage(source) as package:
        metadata = read_metadata(package)
        entry = package.entry("SaveGameData")
        if entry is None:
            raise CS2OfflineError(f"存档缺少 SaveGameData 条目: {source}")
        save = SaveGameData(entry.data, cache_sections=4096)
    _progress(progress, 0.25, "解析城市数据")
    report = build_document(save, metadata, options=options or ImportOptions())
    _progress(progress, 0.85, "校验并写出地图")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.stem + ".", suffix=".cmm.gz",
                                     delete=False) as temporary:
        temp_path = Path(temporary.name)
    temp_path.unlink(missing_ok=True)
    try:
        document, errors = write_document(report.city_json, temp_path, allow_errors=True)
        if errors:
            raise CS2OfflineError("离线导入的地图未通过校验：" + "; ".join(errors[:5]))
        shutil.move(str(temp_path), str(target))
    finally:
        temp_path.unlink(missing_ok=True)
    _progress(progress, 1.0, "离线导入完成")
    return target
