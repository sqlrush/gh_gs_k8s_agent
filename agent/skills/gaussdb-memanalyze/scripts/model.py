"""memanalyze evidence types (no I/O).

Severity is script-assigned and deterministic — the LLM may read it, not change
it. Ordering matters: higher int = worse. Mirrors skills/health/scripts/model.py
so the two skills' reports read the same way.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

# Finding 与 Severity 统一在 common/finding.py —— 本文件曾存一份完全相同的
# 定义，health / wdr / memanalyze 三家各一份。汇总层要跨进程解析这个形状，
# 三份定义迟早分叉，而分叉的表现是**少一条风险**，不是报错。
from common.finding import Finding, Severity, worst  # noqa: F401

# Dimension names (also the ## section titles in the report).
DIM_INSTANCE = "L1 实例内存"
DIM_CONTEXT = "L2 内存上下文"
DIM_SESSION = "L3 会话"
DIM_SQL = "L4 SQL"
DIM_OPERATOR = "L5 算子"
DIM_CONFIG = "L6 配置面"

LAYER_OF_DIM = MappingProxyType({
    DIM_INSTANCE: "L1", DIM_CONTEXT: "L2", DIM_SESSION: "L3",
    DIM_SQL: "L4", DIM_OPERATOR: "L5", DIM_CONFIG: "L6",
})


@dataclass
class DimResult:
    """One layer's output. Collectors never raise: on failure they return
    degraded(dim, reason) with available=False."""
    dimension: str
    available: bool = True
    note: str = ""
    headline: str = ""
    headers: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    # 这一层实际取自哪里(2026-12-01 v1.5.5):L4 / L5 会换来源(WLM → SQL 执行历史 / 按会话的内存上下文 /
    # 排序与哈希连接统计),「能力与视图探测」照这里写来源,不再拿探测到的 WLM 视图名冒充。JSON 只在有值时多一个键。
    source: str = ""

    def to_dict(self) -> dict:
        d = {"dimension": self.dimension, "available": self.available,
             "headline": self.headline}
        if self.source:
            d["source"] = self.source
        if self.note:
            d["note"] = self.note
        if self.headers:
            d["headers"] = self.headers
        if self.rows:
            d["rows"] = self.rows
        if self.findings:
            d["findings"] = [f.to_dict() for f in self.findings]
        return d


def degraded(dim: str, reason: str) -> DimResult:
    """A layer we could not collect. Never fatal — the report shows it as
    unavailable *with the reason*, which is the whole point: a blind layer must
    explain itself rather than render an empty table that reads like 'all good'."""
    return DimResult(dimension=dim, available=False, note=reason,
                     headline="不可用：" + reason)


def dim_severity(d: DimResult) -> Severity:
    return worst([f.severity for f in d.findings])


@dataclass(frozen=True)
class ViewInfo:
    """One catalog view we probed for: does it exist, and what columns does it
    actually have? Both vary across openGauss / GaussDB versions."""
    name: str = ""
    columns: tuple = ()
    available: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "columns", tuple(self.columns))

    def to_dict(self) -> dict:
        return {"name": self.name, "columns": list(self.columns),
                "available": self.available, "reason": self.reason}


@dataclass(frozen=True)
class Catalog:
    """The views this instance actually offers, one entry per probe slot."""
    views: Mapping[str, ViewInfo] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "views", MappingProxyType(dict(self.views)))

    def get(self, slot: str) -> ViewInfo:
        return self.views.get(slot, ViewInfo(reason="该层视图未探测到（无可用候选视图）"))

    def has(self, slot: str) -> bool:
        return self.get(slot).available

    def reason(self, slot: str) -> str:
        return self.get(slot).reason

    def to_dict(self) -> dict:
        return {slot: vi.to_dict() for slot, vi in self.views.items()}


@dataclass(frozen=True)
class Capability:
    """Which layers can actually produce data, and — when they cannot — why."""
    gucs: Mapping[str, str] = field(default_factory=dict)
    sql_available: bool = False
    operator_available: bool = False
    history_available: bool = False
    context_available: bool = False
    reasons: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "gucs", MappingProxyType(dict(self.gucs)))
        object.__setattr__(self, "reasons", MappingProxyType(dict(self.reasons)))

    def to_dict(self) -> dict:
        return {"gucs": dict(self.gucs),
                "sql_available": self.sql_available,
                "operator_available": self.operator_available,
                "history_available": self.history_available,
                "context_available": self.context_available,
                "reasons": dict(self.reasons)}


@dataclass
class MemEvidence:
    conn: str = ""
    target: str = ""
    mode: str = "snapshot"          # snapshot | history | watch
    capability: Capability = field(default_factory=Capability)
    catalog: Catalog = field(default_factory=Catalog)
    dims: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    overall: Severity = Severity.OK
    # history 按时段回看时的所问时段与对照段(数据库所在时区);不按时段时为空,JSON 里不出现这个键
    window: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.overall = worst([f.severity for f in self.findings])

    def to_dict(self) -> dict:
        out = {"conn": self.conn, "target": self.target, "mode": self.mode,
               "capability": self.capability.to_dict(),
               "catalog": self.catalog.to_dict(),
               "dims": [d.to_dict() for d in self.dims],
               "findings": [f.to_dict() for f in self.findings],
               "notes": list(self.notes),
               "overall": int(self.overall)}
        if self.window:
            out["window"] = dict(self.window)
        return out
