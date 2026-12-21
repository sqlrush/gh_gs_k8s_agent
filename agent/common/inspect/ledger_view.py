"""台账的条目一览(inspect.py detail --section evidence / ledger;diagnose.py detail --section ledger 同一份列法):
台账里全部条目,分页、可按编号 / 来源筛。

**为什么要有。** detail 原来转交诊断脚本,只读首诊明细包,只看得到首诊那几条;巡检台账里还有健康检查、平台探查、
record 补采、程序合成的归因与估算 —— 回执写着「另有 N 条，见台账」,模型却看不到,只好去 cat 台账 JSON 或读源码。
这里直接读台账:
  · 默认按页列出(每页 PAGE_SIZE 条,每条摘要截到 LINE_CHARS 字),开头给各类来源的条数与翻页 / 筛选写法;
  · --ids E20,E25-E30 只看这几条,摘要给全(每条最多 FULL_CHARS 字);
  · --source health|platform|record|triage 只看一类来源(健康检查 / 管控平台 / 其他 record 补采 / 首诊与编排);
  · --page N 翻页。
不读首诊明细包、不连库,只读调用方给的台账;不是巡检台账时交回诊断脚本照旧处理。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence, Tuple

PAGE_SIZE = 20
LINE_CHARS = 160
FULL_CHARS = 1500
GROUPS: Dict[str, str] = {"health": "健康检查", "platform": "管控平台", "record": "record 补采", "triage": "首诊与编排"}
EVIDENCE = "evidence"
LEDGER = "ledger"          # 诊断的 detail 也有这个区块(1.7.2 rc7,common/triage/detail.py):巡检台账同样在这里回答
_RANGE = re.compile(r"^E(\d+)(?:-E?(\d+))?$", re.I)


class ViewError(ValueError):
    """参数写错(页码、编号、来源)。"""


def group_of(item: Any) -> str:
    source = str(getattr(item, "source", "") or "")
    if source.startswith("record:gaussdb-health"):
        return "health"
    if source.startswith("api:"):
        return "platform"
    if source.startswith("record:"):
        return "record"
    return "triage"


def wanted(section: str) -> bool:
    """detail 的这个区块由本模块回答(证据区块与台账区块;其余区块照旧交诊断脚本)。"""
    return (section or EVIDENCE) in (EVIDENCE, LEDGER)


def parse_ids(text: str) -> Tuple[str, ...]:
    """「E20,E25-E30」→ 编号元组;写错抛 ViewError。"""
    out: List[str] = []
    for part in (p.strip() for p in str(text or "").split(",")):
        if not part:
            continue
        m = _RANGE.match(part)
        if not m:
            raise ViewError("编号写成 E20,E25-E30 这样，收到 %r" % part)
        lo, hi = int(m.group(1)), int(m.group(2) or m.group(1))
        if hi < lo or hi - lo > 200:
            raise ViewError("编号范围不对：%r" % part)
        out += ["E%d" % n for n in range(lo, hi + 1)]
    return tuple(dict.fromkeys(out))


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _line(item: Any, limit: int) -> str:
    return "- [%s]（%s，%s）%s" % (item.id, GROUPS[group_of(item)], item.source, _clip(item.summary, limit))


def _counts(items: Sequence[Any]) -> str:
    counts = {g: 0 for g in GROUPS}
    for it in items:
        counts[group_of(it)] += 1
    return "、".join("%s %d 条（--source %s）" % (GROUPS[g], n, g) for g, n in counts.items() if n)


def render(ledger: Any, *, page: int = 1, ids: Sequence[str] = (), source: str = "") -> str:
    """台账条目一览(markdown)。"""
    items = list(getattr(ledger, "items", ()) or ())
    if source and source not in GROUPS:
        raise ViewError("--source 只认 %s，收到 %r" % ("、".join(GROUPS), source))
    if ids:
        wanted_ids = set(ids)
        picked = [it for it in items if it.id in wanted_ids]
        missing = [i for i in ids if i not in {it.id for it in picked}]
        lines = ["## 台账条目（按编号，共 %d 条）" % len(picked)] + [_line(it, FULL_CHARS) for it in picked]
        return "\n".join(lines + (["- 台账里没有：%s" % "、".join(missing)] if missing else [])) + "\n"
    rows = [it for it in items if not source or group_of(it) == source]
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    if page < 1 or page > pages:
        raise ViewError("页码超出范围：共 %d 页，收到第 %d 页" % (pages, page))
    shown = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    head = ["## 台账条目（%s共 %d 条，第 %d/%d 页，每页 %d 条）" % (
                ("%s，" % GROUPS[source]) if source else "", len(rows), page, pages, PAGE_SIZE),
            "- 各类来源：%s" % (_counts(items) or "台账是空的"),
            "- 翻页加 --page N；看某几条的完整摘要加 --ids E20,E25-E30；只看一类来源加 --source <类>"]
    return "\n".join(head + [""] + [_line(it, LINE_CHARS) for it in shown]) + "\n"


def from_argv(ledger: Any, page: str, ids: str, source: str) -> str:
    """命令行参数(字符串)→ 一览;参数写错抛 ViewError。"""
    try:
        number = int(page) if page else 1
    except ValueError as exc:
        raise ViewError("--page 要写数字，收到 %r" % page) from exc
    return render(ledger, page=number, ids=parse_ids(ids), source=(source or "").strip().lower())


__all__ = ["EVIDENCE", "GROUPS", "LEDGER", "PAGE_SIZE", "ViewError", "from_argv", "group_of", "parse_ids", "render", "wanted"]
