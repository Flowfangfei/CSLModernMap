"""问题采集：与上游 ``CmmIssueCollector`` 对应，写入 CMM 的 ``issues`` 数组。"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Issue:
    severity: str
    code: str
    message: str
    refs: tuple[dict[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {"severity": self.severity, "code": self.code,
                                     "message": self.message}
        if self.refs:
            result["refs"] = [dict(ref) for ref in self.refs]
        return result


class IssueCollector:
    """去重后按出现顺序保存问题；``error`` 表示输出不可信。"""

    def __init__(self) -> None:
        self._items: list[Issue] = []
        self._keys: set[tuple] = set()

    def add(self, severity: str, code: str, message: str, *refs: tuple[str, int]) -> None:
        if severity not in {"info", "warn", "error"}:
            raise ValueError(f"unknown issue severity {severity!r}")
        normalized = tuple({"kind": kind, "id": int(object_id)} for kind, object_id in refs)
        key = (severity, code, message, tuple((r["kind"], r["id"]) for r in normalized))
        if key in self._keys:
            return
        self._keys.add(key)
        self._items.append(Issue(severity, code, message, normalized))

    def warn(self, code: str, message: str, *refs: tuple[str, int]) -> None:
        self.add("warn", code, message, *refs)

    def error(self, code: str, message: str, *refs: tuple[str, int]) -> None:
        self.add("error", code, message, *refs)

    def info(self, code: str, message: str, *refs: tuple[str, int]) -> None:
        self.add("info", code, message, *refs)

    def count(self, code: str | None = None) -> int:
        if code is None:
            return len(self._items)
        return sum(1 for item in self._items if item.code == code)

    @property
    def first(self) -> str:
        return self._items[0].message if self._items else ""

    def to_list(self) -> list[dict[str, object]]:
        return [item.to_dict() for item in self._items]

    def extend(self, other: "IssueCollector") -> None:
        for item in other._items:
            self.add(item.severity, item.code, item.message,
                     *((str(ref["kind"]), int(ref["id"])) for ref in item.refs))


@dataclass
class DomainResult:
    """域映射函数的统一返回值：CMM 片段 + 计数 + 问题。

    ``payload`` 存放该域负责的 CMM JSON 片段（例如 ``{"nodes": [...], "networks": [...]}``），
    由 ``document`` 组装时按键合并；``extensions`` 并入 ``extensions.cs2``。
    """

    name: str
    payload: dict = field(default_factory=dict)
    counters: dict[str, int | float | str | dict] = field(default_factory=dict)
    issues: IssueCollector = field(default_factory=IssueCollector)
    extensions: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def merge_into(self, issues: IssueCollector) -> None:
        issues.extend(self.issues)
