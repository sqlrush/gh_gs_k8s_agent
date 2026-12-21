"""「维度表 + 发现」形状的技能输出(health / memanalyze / wdr 共用)→ 台账条目的通用流程。

每个维度:一句话概况一条(技能原话)、表格按各技能的 TableSpec 逐格转、表后附注一条(有的话)、
明细截断说明一条(维度带 cut 时,v1.7.1 rc6)、发现逐条转。
技能各自只给四样:
- spec_of(dim) → TableSpec(没登记的维度用 fallback_spec);
- scope_of(dim) → 这个维度的时间口径;
- row_scope_of(dim) → 行自带时刻时按行给口径(可为 None);
- source_of(finding) → 发现的来源(子技能带来的发现写明来源)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional

from .base import (RowScope, Scope, TableSpec, cut_item, finding_item, footer_item, headline_item, is_blank, is_rollup,
                   rows_of, table_items)

FALLBACK_ROW_LIMIT = 10


def fallback_spec(dim: Mapping[str, Any], limit: int = FALLBACK_ROW_LIMIT) -> TableSpec:
    """没登记的维度:两列表按「指标 / 值」转;其余以第一列为对象、其余列为指标,取前 limit 行。"""
    headers = [str(h) for h in dim.get("headers") or []]
    if len(headers) == 2:
        return TableSpec(kv=True)
    return TableSpec(keys=tuple(headers[:1]), limit=limit)


@dataclass(frozen=True)
class DimsRules:
    source: str
    specs: Mapping[str, TableSpec]
    scope_of: Callable[[Mapping[str, Any]], Scope]
    row_scope_of: Callable[[Mapping[str, Any]], Optional[RowScope]] = lambda dim: None
    source_of: Optional[Callable[[Mapping[str, Any]], str]] = None

    def spec_of(self, dim: Mapping[str, Any]) -> TableSpec:
        return self.specs.get(str(dim.get("dimension") or "")) or fallback_spec(dim)


def _dim_items(dim: Mapping[str, Any], rules: DimsRules) -> List[Dict[str, Any]]:
    scope = rules.scope_of(dim)
    head, foot = headline_item(dim, scope, rules.source), footer_item(dim, scope, rules.source)
    table = table_items(dim, rules.spec_of(dim), scope, rules.source, rules.row_scope_of(dim))
    cut = cut_item(dim, scope, rules.source)
    return ([head] if head else []) + table + ([foot] if foot else []) + ([cut] if cut else [])


def _candidates(dim: Mapping[str, Any], rules: DimsRules) -> List[str]:
    """发现里可能点到的对象:同一维度表对象列的值(表尾「其余 N 个…」合计行不是对象,不算)。"""
    spec = rules.spec_of(dim)
    keys = spec.keys or ((spec.kv_object,) if spec.kv_object else ())
    return [str(r.get(k)) for r in rows_of(dim) if not is_rollup(r, keys) for k in keys if not is_blank(r.get(k))]


def _finding_items(payload: Mapping[str, Any], rules: DimsRules) -> List[Dict[str, Any]]:
    dims = {str(d.get("dimension") or ""): d for d in payload.get("dims") or [] if isinstance(d, Mapping)}
    out = []
    for f in payload.get("findings") or []:
        if not isinstance(f, Mapping):
            continue
        dim = dims.get(str(f.get("dimension") or ""), {"dimension": str(f.get("dimension") or "")})
        source = rules.source_of(f) if rules.source_of else rules.source
        out.append(finding_item(f, rules.scope_of(dim), source, _candidates(dim, rules)))
    return out


def convert(payload: Mapping[str, Any], rules: DimsRules) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for dim in payload.get("dims") or []:
        if isinstance(dim, Mapping):
            out += _dim_items(dim, rules)
    return out + _finding_items(payload, rules)
