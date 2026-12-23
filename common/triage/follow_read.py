"""首诊补查的有界后续。只按本次实际记录选择同一会话里的下一条只读技能。"""
from __future__ import annotations

import re
import time
from typing import Sequence, Tuple

from ..evidence import skillrec
from ..evidence.ledger import EvidenceItem
from ..skillrecord import udfcond
from . import nextrec

_PLAN, _PROC = "gaussdb-sqltune", "gaussdb-procinfo"
_QUALIFIED = r"[a-z_][a-z0-9_]{0,62}\.[a-z_][a-z0-9_]{0,62}"
_JOB = re.compile(r"（用户=[^，（）=\r\n]+，应用=JobWorker，状态=active，SQL=call\s+("
                  + _QUALIFIED + r")\s*\(", re.I | re.ASCII)
_LIMITED = re.compile(r"不要|不得|禁止|不许|不用|无需|不再|仅看|只看|仅查|只查|只需|只用|别查|勿查|别调|勿调")


def _dominant_job(jobs):
    """同一快照多个活动作业，仅在占用至少相差四倍时跟进最大者。"""
    amounts = {}
    for name, value in jobs:
        m = re.fullmatch(r"([0-9]{1,12}(?:\.[0-9]{1,8})?)\s*([KMGT]?B)", str(value).strip(), re.I)
        if not m or float(m[1]) <= 0:
            return set()
        size = float(m[1]) * 1024 ** ("B", "KB", "MB", "GB", "TB").index(m[2].upper())
        amounts[name] = max(amounts.get(name, 0), size)
    first, second = sorted(amounts, key=amounts.get, reverse=True)[:2]
    return {first} if amounts[first] >= 4 * amounts[second] else set()


def choose(added: Sequence[EvidenceItem], items: Sequence[EvidenceItem],
           available: Sequence[str]) -> Tuple[str, ...]:
    """只接受可核实的纯数字 SQL ID 或唯一的、限定模式的过程名。"""
    measured = [it for it in added if it.confirmed and it.kind == "measured"]
    if _PLAN in available:
        sid = nextrec.hot_sql_id(measured, items)
        if sid:
            return _PLAN, sid
    if _PROC not in available:
        return ()
    names = set()
    jobs = []
    for it in measured:
        src = nextrec.record_source(it)
        if (src == "record:" + _PLAN and it.category == udfcond.CATEGORY and
                it.metric == udfcond.VOLATILITY_METRIC and it.objects):
            names.add(it.objects[0])
        elif (src == "record:" + nextrec.MEMANALYZE and it.category == "L3 会话" and it.metric == "已用"):
            hit = _JOB.search(it.summary) if it.summary.count("SQL=") == 1 else None
            if hit:
                jobs.append((hit[1], it.value))
    if not names and len({name for name, _ in jobs}) > 1:
        names = _dominant_job(jobs)
    else:
        names.update(name for name, _ in jobs)
    if len(names) != 1:
        return ()
    name = names.pop()
    if not re.fullmatch(_QUALIFIED, name) or name.startswith(("pg_", "information_schema.")):
        return ()
    if any(nextrec.record_source(it) == "record:" + _PROC and name in it.objects for it in items):
        return ()
    return _PROC, name


def collect(argv, *, enabled: bool, ledger, budget_s: float, timeout_cap, enrich, **context) -> int:
    """记录子命令逐次走原校验和加锁写入，补查失败保留前一条已提交的读数。"""
    words = tuple(argv[1:] if argv[:1] and argv[0] == "--" else argv)
    active = (enabled and bool(context.get("session")) and not ledger.is_inspect and not ledger.compound_leads
              and not _LIMITED.search(ledger.query_text or "")
              and (words == (nextrec.MEMANALYZE, "snapshot") or
                   (len(words) == 5 and words[0] == nextrec.TOPSQL and words[1::2] == ("--from", "--to"))))
    if not active:
        return skillrec.cli(argv, ledger=ledger, budget_s=budget_s, timeout_cap=timeout_cap,
                            enrich=enrich, **context)
    budget_s = min(budget_s, 70.0)  # 复用本轮截止时间，给外层工具留出回传时间
    started = time.monotonic()
    stop = started + budget_s
    batch = []

    def watch(current, added):
        batch[:] = added
        return enrich(current, added)

    for step in range(3):
        now = time.monotonic()
        left = min(budget_s, stop - now)
        cap = timeout_cap if timeout_cap is None else max(0.0, timeout_cap - (now - started))
        if step:
            if left < 20 or not words or (cap is not None and cap < 5):
                break
            print("按上一步实测补查 %s %s，沿用当前会话和取证截止时间。" % words)
        batch.clear()
        code = skillrec.cli(words, ledger=ledger, budget_s=left, timeout_cap=cap,
                            enrich=watch, **context)
        if not step and code:
            return code
        if code:
            print("后续补查未完成，保留已取得的实测，不能把未返回的字段当成已核实。")
            break
        if not batch or step == 2 or words[0] == _PROC:
            break
        words = choose(batch, ledger.items, nextrec.available_skills())
        context["dims"] = []
    return 0
