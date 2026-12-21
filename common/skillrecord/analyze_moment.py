"""统计收集时刻与计划变化的关系(v1.7.3 rc8):sqltune 记账(skillrecord/sqltune.py)与写台账(ledgerfacts)两处共用,
首诊给计划候选起标题(triage/candidates._plan_title)也认这里的句头。

统计收集(自动或手工 ANALYZE)后缓存计划失效、下一次执行重新生成计划;估算处在刀锋上时连接方式会翻面。
pg_stat_user_tables 只留每张表最近一次收集的时刻,语句历史按小时记计划指纹(sqltune.exec_history),
所以只能按小时说:收集时刻落在计划变化的那一小时内,或在变化前的计划最后记下的那一小时之后、变化后的计划
首次记下的那一小时之前。都不是时不说关系;先后(同一小时内谁先谁后)取不到,写明。纯函数,只用标准库。
"""
from __future__ import annotations

import datetime as dt
from typing import Any, List, Mapping, Optional, Sequence, Tuple

# sqltune 计划证据(ledgerfacts.with_facts)里这几句的开头;首诊按它们给计划候选起标题
CHANGE_HEAD = "计划变化(实测,语句历史里实际执行的计划):"
ANALYZE_HEAD = "统计收集时刻(实测,pg_stat_user_tables 只留每张表最近一次):"
SKEW_HEAD = "通用计划估算(按列统计算):"
# 带绑定参数占位的计划(运行态 / 语句历史)与现做 EXPLAIN(占位符换成取值)连接方式不同(gaussdb-sqltune bindcontrast.py)
CONTRAST_HEAD = "通用计划与现做 EXPLAIN(实测对照):"
FIELDS = (("last_autoanalyze", "最近一次自动 ANALYZE"), ("last_analyze", "最近一次手工 ANALYZE"))
NEVER = "never"
IN_CHANGE_HOUR = "（落在这条语句计划变化的那一小时 %s 内，变化前的计划记于 %s；小时粒度，先后取不到）"
BETWEEN_PLANS = "（在变化前的计划最后记下的 %s 那一小时之后、变化后的计划首次记下的 %s 那一小时之前）"
_HOUR, _MOMENT = ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d %H:%M:%S", 19)      # (格式, 取前几个字符)


def _parsed(text: Any, fmt: Tuple[str, int]) -> Optional[dt.datetime]:
    try:
        return dt.datetime.strptime(str(text or "").strip()[:fmt[1]], fmt[0])
    except ValueError:
        return None


def _field(row: Any, key: str) -> str:
    return str((row.get(key) if isinstance(row, Mapping) else getattr(row, key, "")) or "")


def old_until(history: Sequence[Any], hour: str, before: str) -> str:
    """变化前的计划(同一计划指纹)在语句历史里最后记下的那一小时(v1.7.3 rc9);对不上指纹时用 before。
    语句历史只在指纹变了的那一小时带计划正文(变化前那份计划记于 before),之后同一指纹的小时不带正文;按 before 比,
    旧计划还在跑的那几天里的收集会被说成在两份计划之间。"""
    rows = [(_field(r, "hour")[:16], _field(r, "plan_sig")) for r in history or ()]
    sig = next((s for h, s in rows if h == before and s), "")
    return max([h for h, s in rows if sig and s == sig and before <= h < hour], default=before)


def spans(changes: Sequence[Any], history: Sequence[Any] = ()) -> List[Tuple[str, str]]:
    """计划变化(JSON 里的字典,或 sqltrend.PlanChange)→ [(变化所在小时, 变化前的计划最后记下的小时)],原序。
    语句历史(history,JSON 字典或 sqltrend.HistHour)不给时,变化前按那份计划记下的小时算。"""
    out: List[Tuple[str, str]] = []
    for ch in changes or ():
        hour, before = _field(ch, "hour"), _field(ch, "before_hour")
        out.append((hour, old_until(history, hour, before)))
    return out


def relation(moment: str, changes: Sequence[Tuple[str, str]]) -> str:
    """收集时刻与计划变化的关系(最近一次变化先比);都对不上时空串。"""
    when = _parsed(moment, _MOMENT)
    for hour, before in reversed(list(changes)):
        start, prior = _parsed(hour, _HOUR), _parsed(before, _HOUR)
        if when is None or start is None:
            continue
        if start <= when < start + dt.timedelta(hours=1):
            return IN_CHANGE_HOUR % (hour, before)
        if prior is not None and prior + dt.timedelta(hours=1) <= when < start:
            return BETWEEN_PLANS % (before, hour)
    return ""


def collected(value: Any) -> str:
    """收集时刻原文;没有或从未收集过('never')时空串。"""
    text = str(value or "").strip()
    return "" if text == NEVER else text
