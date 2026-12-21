"""带绑定参数占位的计划与现做 EXPLAIN 连接方式不同时的说明(v1.7.3 rc8)。

**为什么要有。** 带 $n 的语句,sqltune 现做 EXPLAIN 前先把占位符换成取值(Placeholder Substitution):优化器按这个值
估行,相当于定制计划(custom plan)。应用以预编译方式执行时,在跑的那一次可能走缓存的通用计划(generic plan),规划时
不看绑定值 —— 计划条件里留着 `$1` 这类占位就是读数。两份的连接方式不同(哈希连接 / 嵌套循环)是这两种规划之差:
现做的估算计划不是在跑的计划,拿它说「计划没问题」「统计已经恢复」都不对;该比的是通用计划在实际绑定的值上估了多少行。

只在读数里确实如此时写:现做的 EXPLAIN 代入过取值;对照的那份(此刻的运行态计划,取不到时用语句历史里最近记下的那份)
条件里确有 $n;两份的连接方式确实不同。运行态计划条件里没有 $n(按取值规划的)时不写 —— 那是取值或统计不同,不归这里。
纯函数,不调用数据库;报告(tunemd)与台账计划证据(ledgerfacts)共用这里的判定与说法。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Optional, Tuple

import sqlinflight
from common.skillrecord import analyze_moment

BINDS_SHOWN = 3
_BIND = re.compile(r"(?<![\w$])\$\d+(?!\d)")
_NEST = re.compile(r"\bNest(?:ed)? Loop\b", re.I)
_JOIN = re.compile(r"\b(Hash|Merge)\b.*\bJoin\b", re.I)


@dataclass(frozen=True)
class Contrast:
    label: str                       # 对照的那份:「此刻的运行态计划(pid=N)」或「X 记下的计划(语句历史)」
    binds: Tuple[str, ...]           # 那份条件里的绑定参数占位
    other: Tuple[str, ...]           # 那份的连接方式(自上而下)
    fresh: Tuple[str, ...]           # 现做的估算计划的连接方式


def joins(plan: str) -> Tuple[str, ...]:
    """计划里的连接方式,自上而下;半连接、外连接这类按连接算法归成 Nested Loop / Hash Join / Merge Join。"""
    out = []
    for node in sqlinflight.nodes(plan):
        if _NEST.search(node):
            out.append("Nested Loop")
        elif _JOIN.search(node):
            out.append(_JOIN.search(node).group(1).capitalize() + " Join")
    return tuple(out)


def _binds(plan: str) -> Tuple[str, ...]:
    found = sorted(set(_BIND.findall(plan or "")), key=lambda t: int(t[1:]))
    return tuple(found[:BINDS_SHOWN])


def _other(tr) -> Tuple[str, str]:
    """(说法, 计划全文):此刻的运行态计划(是这条语句的才用),取不到时语句历史里最近记下的那份。"""
    plan = (getattr(tr, "runtime_plan", "") or "").strip()
    if plan and not sqlinflight.foreign(tr):
        return "此刻的运行态计划(pid=%d)" % (getattr(tr, "runtime_plan_pid", 0) or 0), plan
    if plan:
        return "", ""
    hour, recorded = sqlinflight.latest_plan(getattr(tr, "trend", None))
    return ("%s 记下的计划(语句历史)" % hour, recorded) if hour else ("", "")


def contrast(tr) -> Optional[Contrast]:
    """读数齐了才返回;任何一样不满足(没代入取值、对照的那份没有 $n、连接方式相同或取不到)都是 None。"""
    if not getattr(getattr(tr, "substitution", None), "placeholders", 0):
        return None
    label, plan = _other(tr)
    binds, other = _binds(plan), joins(plan)
    fresh = joins(getattr(getattr(tr, "evidence", None), "plan", "") or "")
    if not (label and binds and other and fresh) or other == fresh:
        return None
    return Contrast(label=label, binds=binds, other=other, fresh=fresh)


def _facts(c: Contrast, who: str) -> str:
    return ("%s的条件里是绑定参数占位 %s(规划时没代入取值,即缓存的通用计划),连接方式 %s;"
            "现做的估算计划把占位符换成了取值后按值规划,连接方式 %s" % (
                who, "、".join(c.binds), " / ".join(c.other), " / ".join(c.fresh)))


def ledger_sentence(tr) -> str:
    """台账计划证据摘要后面接的一句;读数不齐时空串。"""
    c = contrast(tr)
    if c is None:
        return ""
    return (analyze_moment.CONTRAST_HEAD + _facts(c, c.label)
            + "。两者不同是通用计划与按取值规划之差,现做的估算计划不是应用执行时走的计划")


def markdown(tr) -> str:
    """报告里紧跟 Runtime Plan 的一段;读数不齐时空串。"""
    c = contrast(tr)
    if c is None:
        return ""
    return ("\n> **%s与上面的估算计划连接方式不同,是通用计划与按取值规划之差**:%s。"
            "上面的估算计划不是应用执行时走的计划,不能拿它说计划没问题或统计已经恢复;要看的是通用计划在实际绑定的值上"
            "估了多少行(通用计划遇上倾斜列的检查、执行历史里各次计划的估算与实际行数)。\n" % (c.label, _facts(c, "它")))


__all__ = ["BINDS_SHOWN", "Contrast", "contrast", "joins", "ledger_sentence", "markdown"]
