"""锁链的根是一个很短的事务、后面排着一长队执行同一条语句的会话:高频短事务在同一行上排队(v1.7.3)。

**为什么要有。** 一张小表的一行被高频「先锁后改」(取号、计数、余额这类)时,任一时刻锁链上都有一个根会话和一长队
等待者。锁链只是那一瞬间的快照:根会话的事务只持续几百毫秒,做完就放锁,下一个顶上来成为新的根。原先首诊照常
写成「根会话持锁阻塞后续请求」,处置是请应用核对根会话进度、在事务收尾时释放锁 —— 模型就答成「某个会话长时间
持锁」、建议结束根会话。结束它没有用:下一个会话马上顶上,排队照旧。

**判据(都来自同一次锁链读数)。** 根会话状态 active,当前事务不超过 MAX_XACT_S 秒;挡住至少 MIN_WAITERS 个会话;
并且下面两条至少一条成立:
  · 等待方语句最长已运行的秒数超过根会话当前事务的时长 —— 等待者开始等的时候,现在的根还没开始事务,锁在等待期间
    已经换过手;
  · 采到语句的等待方里,一半以上与根会话在执行同一条语句 —— 同一条语句在同一个对象上排队。
成立时候选改写成「高频短事务排队」,处置改成先降低打到这一行的并发(找出调用方、暂停或降并发批量作业),
不请应用核对根会话、不给结束根会话的后备;根治是消除单行串行加锁。
"""
from __future__ import annotations

import re
from typing import Any, Optional

from . import autonomous

MAX_XACT_S = 2.0          # 根会话当前事务不超过这么久才算「短事务」
MIN_WAITERS = 5           # 挡住至少这么多个会话才算「排队」(两三个会话互等归 lock_dup / 轮流互等)
SAME_STATEMENT_SHARE = 0.5

TITLE = "同一对象上的高频短事务排队（持锁事务很短、持锁者在轮换，不是单一会话长时间持锁）"
TITLE_AUTONOMOUS = ("自治事务会话在同一对象上高频排队（持锁事务很短、持锁者在轮换，不是单一会话长时间持锁；"
                    "调用方在调用里等自治事务返回、占着连接）")
DONT_KILL = ("不要把结束根会话当止血：根会话的事务很短、持锁者在轮换，结束一个，下一个排队的会话马上成为新的根，"
             "排队照旧；批量结束会话还会让调用方重试，排得更长。")
RELIEF_VERIFY = "复查锁链：等待会话数回落到个位数，同一语句的单次耗时回到正常水平，应用连接池的空闲连接回升。"
RELIEF_RISK = "暂停或降并发会推迟批量作业的进度，需作业负责人确认；恢复时逐步加并发，并复查锁链。" + DONT_KILL
FIX_TEXT = ("请应用负责人消除这一行上的串行加锁：计数、取号类的「先锁一行再改」改用序列（nextval，可带 CACHE）"
            "或号段（一次取一段在应用内分发）；必须逐行加锁的，把热点分散到不同行、不同数据页（如调低表的 fillfactor）；"
            "批量作业不与在线请求走同一条加锁路径；应用连接池设置获取连接超时。")
FIX_TEXT_AUTONOMOUS = FIX_TEXT + "过程里的自治事务（PRAGMA AUTONOMOUS_TRANSACTION）每次调用另开一个会话，热点路径上评估去掉它。"
FIX_VERIFY = "改造后在相同并发下压测：锁链上不再出现成队的同一语句，单次耗时稳定在毫秒级。"
FIX_RISK = "改取号方式会改变号码的连续性（序列缓存、号段都可能跳号），需业务确认；改表存储参数需重整表，放维护窗口。"
_XACT = re.compile(r"事务已持续\s*([0-9.]+)\s*(?:s|秒)")
_WAIT = re.compile(r"等待方语句最长已运行\s*([0-9.]+)\s*(?:s|秒)")
_HOLDER = "，持锁方语句 "
_SPACE = re.compile(r"\s+")


def _norm(sql: Any) -> str:
    return _SPACE.sub(" ", str(sql or "")).strip().rstrip(";").strip().lower()


def _num(pattern, text: str) -> Optional[float]:
    m = pattern.search(text)
    try:
        return float(m.group(1)) if m else None
    except ValueError:
        return None


def _head(item: Any) -> str:
    return str(getattr(item, "summary", "") or "").partition(_HOLDER)[0]


def holder_statement(item: Any) -> str:
    summary = str(getattr(item, "summary", "") or "")
    return summary.partition(_HOLDER)[2].strip() if _HOLDER in summary else ""


def xact_age(item: Any) -> Optional[float]:
    return _num(_XACT, _head(item))


def max_wait(item: Any) -> Optional[float]:
    return _num(_WAIT, _head(item))


def _waiters(item: Any) -> int:
    value = getattr(item, "value", None)
    return int(value) if isinstance(value, (int, float)) else 0


def same_statement_share(item: Any) -> float:
    holder = _norm(holder_statement(item))
    queries = [_norm(s.get("query")) for s in (getattr(item, "waiter_statements", ()) or ())
               if isinstance(s, dict) and _norm(s.get("query"))]
    if not holder or not queries:
        return 0.0
    return sum(q == holder for q in queries) / len(queries)


def rotating(item: Any) -> bool:
    """锁链根是高频短事务排队里的那一个(判据见模块说明)。"""
    if getattr(item, "source", "") != "triage.lock_chain" or getattr(item, "metric", "") != "root_waiters":
        return False
    if "state=active" not in _head(item) or _waiters(item) < MIN_WAITERS:
        return False
    age = xact_age(item)
    if age is None or age > MAX_XACT_S:
        return False
    waited = max_wait(item)
    return (waited is not None and waited > age) or same_statement_share(item) >= SAME_STATEMENT_SHARE


def autonomous_queue(item: Any) -> bool:
    """根会话或等待方是自治事务会话(应用名 autonomoustransaction)。"""
    objects = [str(o).lower() for o in (getattr(item, "objects", ()) or ())]
    return autonomous.APP in objects[1:2] or ("等待方 " + autonomous.APP) in _head(item).lower()


def title(item: Any) -> str:
    return TITLE_AUTONOMOUS if autonomous_queue(item) else TITLE


def basis(item: Any) -> str:
    age, waited = xact_age(item), max_wait(item)
    share = same_statement_share(item)
    parts = ["根会话当前事务只持续 %.1f 秒，却挡住 %d 个会话" % (age or 0.0, _waiters(item))]
    if waited is not None and age is not None and waited > age:
        parts.append("等待方语句最长已运行 %.1f 秒，比根会话的事务还长，锁在等待期间已经换过手" % waited)
    if share >= SAME_STATEMENT_SHARE:
        parts.append("采到语句的等待方里 %.0f%% 与根会话执行同一条语句" % (share * 100))
    return "，".join(parts) + "：是高频短事务在同一对象上排队，不是单一会话长时间持锁。"


def relief_text(owner: str, auto: bool) -> str:
    who = ("找出在调用里等自治事务返回的调用方（同账号、正在执行过程调用、没有等待事件的会话，按应用汇总）"
           if auto else "找出执行这条语句的应用和作业")
    # 「不要结束根会话」放在风险说明里(RELIEF_RISK):写进处置正文会被证据门当成一项结束会话的操作
    return ("请%s%s，先暂停或降低其中批量作业的并发（或挪到低峰），让这一行上的排队消下去、在线请求恢复；"
            "必要时由 DBA 取消批量作业正在排队的调用。" % (owner, who))


def next_step(auto: bool) -> str:
    """写作的下一步:持锁语句来自过程或自治事务时取过程定义。"""
    return autonomous.NEXT_STEP if auto else (
        "持锁语句若出自存储过程，用 gaussdb-procinfo 取过程定义（procinfo.py <schema.过程名>），核对加锁的表、行和事务边界。")
