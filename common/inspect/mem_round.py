"""动态内存挤占时补跑一次内存分析(gaussdb-memanalyze snapshot),把「哪个内存上下文占了多少」记进台账。

**为什么要有。** 首诊在动态内存使用率过了告警档、又有仍在执行的长语句占着大内存时记 triage.running_mem(会话占了
多少、占动态内存的几成),但说不出内存落在哪个上下文(HashBatchContext 这类执行器内存,还是缓存、还是泄漏)。
内存分析技能能给,回放世界和白名单里也都有,可较弱的模型从不去跑 —— 写作里就只有「占了 14 GB」,说不清是哈希连接
在用、语句结束就释放,也给不出「不是内存泄漏」的依据。所以台账里有 running_mem、还没有内存分析的实测时,程序直接
补跑一次(与 record -- gaussdb-memanalyze snapshot 同一条命令、同一套转换),条目追加进台账:
  · start 建账时(首诊刚记下 running_mem),时间够就跑;
  · check 时还没有(start 没跑成、或台账是后来才有 running_mem 的)就再补一次;
做不成(时间不够、找不到脚本、输出不对)说清原因、不静默,记进「查不了的部分」(名字 memanalyze)。
写作素材里「排除内存泄漏的依据」把内存上下文排最前(leak_basis),正文就能写出「HashBatchContext 约 14 GB」。
"""
from __future__ import annotations

import functools
import pathlib
import subprocess
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from ..evidence import skillrec

SKILL = "gaussdb-memanalyze"
ARGS = ("snapshot",)
SOURCE = skillrec.SOURCE_PREFIX + SKILL            # 内存分析记进台账的条目 source 以它开头
PRESSURE_SOURCE = "triage.running_mem"            # 首诊:过了告警档的内存挤占
ROUND_NAME = "内存分析"
UNCHECKED_NAME = "memanalyze"
MARGIN_S = 2.0
WHY = "动态内存过告警档：补跑内存分析，看内存落在哪个上下文"


class MemRoundError(RuntimeError):
    """内存分析没做成(时间不够、找不到脚本、技能出错、输出转不成台账条目)。"""


def command() -> skillrec.Command:
    return skillrec.Command(SKILL, ARGS)


def _measured(item: Any) -> bool:
    return getattr(item, "kind", "") == "measured" and bool(getattr(item, "confirmed", False))


def wanted(ledger: Any) -> bool:
    """台账里有过了告警档的内存挤占(running_mem),还没有内存分析的实测。"""
    items = list(getattr(ledger, "items", ()) or ())
    pressed = any(_measured(it) and getattr(it, "source", "") == PRESSURE_SOURCE for it in items)
    analysed = any(str(getattr(it, "source", "") or "").startswith(SOURCE) for it in items)
    return pressed and not analysed


def collect(skills_dir: str, handle: str, budget_s: float, env: Optional[Mapping[str, str]] = None,
            run: Callable = subprocess.run) -> Tuple[Mapping[str, Any], ...]:
    """跑一次 memanalyze snapshot → 台账条目(字典,还没编号);做不成抛 MemRoundError。"""
    timeout = min(skillrec.MAX_TIMEOUT_S, float(budget_s) - MARGIN_S)
    if timeout < skillrec.MIN_TIMEOUT_S:
        raise MemRoundError("时间不够（剩 %.0f 秒），没有跑" % max(0.0, float(budget_s)))
    argv = skillrec.build_argv(command(), pathlib.Path(skills_dir or "."), handle)
    if not skills_dir or not pathlib.Path(argv[1]).is_file():
        raise MemRoundError("找不到内存分析脚本（%s）" % (argv[1] if skills_dir else "技能目录未知"))
    runner = functools.partial(run, env=dict(env)) if env is not None else run
    try:
        payload = skillrec.run_skill(argv, timeout, runner)
        from .. import skillrecord
        return tuple(skillrecord.convert(SKILL, payload))
    except (skillrec.RecordRunError, ValueError) as exc:
        raise MemRoundError(str(exc)) from exc


def apply(ledger: Any, rows: Sequence[Mapping[str, Any]]) -> Tuple[Any, Tuple[str, ...]]:
    """条目追加进台账(与 record 同一套)→ (新台账, 新增编号)。"""
    if not rows:
        return ledger, ()
    rec = skillrec.record(ledger, command(), list(rows), lambda _skill, payload: [dict(r) for r in payload])
    return rec.ledger, tuple(it.id for it in rec.added)


def supplement(ledger: Any, skills_dir: str, handle: str, budget_s: float,
               env: Optional[Mapping[str, str]] = None) -> Tuple[Any, Tuple[str, ...], str]:
    """要补就补:→ (新台账, 新增编号, 没做成的说明)。不需要补时原样返回、说明为空。"""
    if not wanted(ledger):
        return ledger, (), ""
    try:
        rows = collect(skills_dir, handle, budget_s, env=env)
    except MemRoundError as exc:
        return ledger, (), "%s：%s" % (ROUND_NAME, exc)
    updated, ids = apply(ledger, rows)
    return updated, ids, ""


def context_lines(ledger: Any, limit: int = 3, chars: int = 140) -> Tuple[str, ...]:
    """回执用:内存分析里上下文、会话、算子这几层的发现(带编号,截短)。"""
    picked = [it for it in ledger.items if str(it.source).startswith(SOURCE) and _measured(it)
              and "发现 " in str(it.summary or "")][:limit]
    return tuple("[%s] %s" % (it.id, _clip(it.summary, chars)) for it in picked)


def _clip(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


__all__ = ["MemRoundError", "ROUND_NAME", "SKILL", "SOURCE", "UNCHECKED_NAME", "WHY", "apply", "collect",
           "context_lines", "supplement", "wanted"]
