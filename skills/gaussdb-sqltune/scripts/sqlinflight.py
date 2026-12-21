"""此刻还没结束的那一次执行(1.6.2):已运行多久、是平时的几倍、走的计划和历史记下的一不一样。

**为什么要单列。** Current Stats(dbe_perf.statement)、Trend(WDR 快照相减)、Plan Changes(statement_history)
都只算**已经结束**的执行。一条报表语句平时一天跑一次,此刻这一次已经跑了平时的十几倍还没结束,上面三节照样写
「是之前的 1.0 倍」「计划没变过」—— 读报告的人会得出「这条语句没变慢」。sqltune 按 sql_id 找到正在执行的会话
(取运行态计划时已经找过)时,这里把两件事接起来:
  - 已运行时长 = 数据库此刻 − query_start(common/runclock.py,与 explain --pid 同一套;不用本机时钟),
    与已结束执行的单次平均比,写明「还没结束,不在上面的统计里」;
  - 运行态计划与最近一次记下的历史计划按节点结构比(只比节点:连接方式、各表的访问路径与索引,
    不比估算数字),写明相同还是不同,不同时把两边的节点并列出来。
  - (v1.7.3 rc8)相同、而拿来比的那份正是最近一次计划变化之后的计划时,写明变化所在小时与变化前的节点:
    此刻这一次只是仍走变化后的计划,不能据此说「慢不在计划形状上」,要和变化前的那份比。

**不新增任何调用。** query_start 是取运行态计划时找活跃会话(explain.active_pid)一并取回的(tuneruntime.py);
数据库此刻只按登录建档时记下的库钟点偏移推算,档案里没有偏移时不去查库,只说「已运行多久算不出」;
历史计划用 Plan Changes 已经取到的。任何一步取不到都只少说一句,不影响调优主流程。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass, replace
from typing import Optional, Tuple

from common import runclock

SLOW_RATIO = 2.0      # 已运行时长到了已结束执行单次平均的这么多倍,点明「这一次已经明显比平时慢」
NODES_MAX = 8         # 计划不同时每边最多列这么多个节点
# 已运行不到这么多秒不单独说:库此刻只到整秒,精度就是秒级,毫秒级的语句跑了「1 秒」会算成平时的几百倍;
# 执行频繁的语句随时都有一次刚开始的,说了是噪声
MIN_RUNNING_S = 10


@dataclass(frozen=True)
class Inflight:
    pid: int
    query_start: str = ""
    running_s: Optional[int] = None
    avg_ms: float = 0.0              # 已结束执行的单次平均(Current Stats);取不到为 0
    plan_hour: str = ""              # 拿来比的那份历史计划记于哪一小时;没比时空串
    same_plan: Optional[bool] = None
    before_nodes: Tuple[str, ...] = ()
    now_nodes: Tuple[str, ...] = ()
    foreign: bool = False            # 运行态计划扫的表与这条语句对不上(取计划时会话已在执行下一条):不比
    # 拿来比的那份就是最近一次计划变化之后的计划时(v1.7.3 rc8):变化所在小时、变化前那份记于哪一小时、变化前的节点。
    # 此刻这一次与它相同只说明还走变化后的计划,不能据此说慢不在计划形状上 —— 要和变化前的比
    changed_hour: str = ""
    prior_hour: str = ""
    prior_nodes: Tuple[str, ...] = ()

    @property
    def ratio(self) -> Optional[float]:
        if self.running_s is None or self.avg_ms <= 0:
            return None
        return self.running_s * 1000.0 / self.avg_ms


def _ms(x: float) -> str:
    return "%.1f ms" % x if x < 1000 else "%.2f s" % (x / 1000.0)


def nodes(plan: str) -> Tuple[str, ...]:
    """计划的节点行(根节点与 `->` 行),去掉括号里的估算 / 实际值。带冒号的行不算节点:根节点之前的是报头
    (statement_history 的计划首行是「Datanode Name: …」),之后的是 Filter / Index Cond 这类说明。"""
    out = []
    for line in (plan or "").splitlines():
        if not line.strip() or (out and "->" not in line):
            continue
        text = line
        while True:
            stripped = re.sub(r"\([^()]*\)", "", text)
            if stripped == text:
                break
            text = stripped
        text = " ".join(text.replace("->", " ").split())
        if text and ":" not in text:
            out.append(text)
    return tuple(out)


_ON_TABLE = re.compile(r"\bon\s+(?:[\w$]+\.)?([\w$]+)")


def tables(seq: Tuple[str, ...]) -> frozenset:
    """节点里扫的表(`… on <表> [别名]`)。"""
    return frozenset(m.group(1).lower() for s in seq for m in _ON_TABLE.finditer(s))


def _key(seq: Tuple[str, ...]) -> Tuple[str, ...]:
    return tuple(re.sub(r"\d+", "", s) for s in seq)


def _latest_plan(trend) -> Tuple[str, str]:
    """(最近一次记下执行的小时, 那时的计划)。sqltune.exec_history 只在计划指纹变的那一小时给计划全文,
    所以计划取最后一份全文;最近一小时的指纹与它不同(那小时没记计划)时按全文那一小时标。"""
    history = tuple(getattr(trend, "history", ()) or ())
    with_plan = [h for h in history if (h.plan or "").strip()]
    if not with_plan:
        return "", ""
    last = with_plan[-1]
    hour = history[-1].hour if history[-1].plan_sig == last.plan_sig else last.hour
    return hour, last.plan


def latest_plan(trend) -> Tuple[str, str]:
    """(最近一次记下执行的小时, 那时的计划);bindcontrast 在取不到运行态计划时拿它对照。"""
    return _latest_plan(trend)


def build(trend, pid: int, query_start: str, now_text: str, runtime_plan: str) -> Inflight:
    stats = getattr(trend, "stats", None)
    inf = Inflight(pid=pid, query_start=str(query_start or "").strip()[:19],
                   running_s=runclock.elapsed_seconds(query_start, now_text),
                   avg_ms=float(getattr(stats, "avg_ms", 0.0) or 0.0))
    hour, before = _latest_plan(trend)
    now_nodes = nodes(runtime_plan)
    if not hour or not now_nodes:
        return inf
    before_nodes = nodes(before)
    inf = replace(inf, plan_hour=hour, before_nodes=before_nodes, now_nodes=now_nodes)
    # gs_get_explain 看的是会话「此刻」在跑的语句:按 sql_id 找到会话之后它可能已经换成同一事务里的下一条。
    # 扫的表都不一样就不是同一条语句,拿来比只会得出「换了计划」的假线索
    before_t, now_t = tables(before_nodes), tables(now_nodes)
    if before_t and now_t and before_t != now_t:
        return replace(inf, foreign=True)
    return _after_change(replace(inf, same_plan=_key(before_nodes) == _key(now_nodes)), trend)


def _after_change(inf: Inflight, trend) -> Inflight:
    """此刻与拿来比的那份相同、那份又是最近一次计划变化之后的计划时,记下变化所在小时与变化前的节点;否则原样。"""
    changes = tuple(getattr(trend, "changes", ()) or ())
    if not inf.same_plan or not changes or _key(nodes(changes[-1].after_plan)) != _key(inf.before_nodes):
        return inf
    last = changes[-1]
    return replace(inf, changed_hour=last.hour, prior_hour=last.before_hour, prior_nodes=nodes(last.before_plan))


def attach(tr, instance=None):
    """按 sql_id 找到了正在执行的会话(runtime_plan_pid)时,把这一次的情况挂到 trend 上;否则原样返回。不调用数据库。"""
    pid, trend = getattr(tr, "runtime_plan_pid", 0), getattr(tr, "trend", None)
    if not pid or trend is None or not hasattr(trend, "history"):
        return tr
    qs = getattr(tr, "runtime_query_start", "") or ""
    now = runclock.profile_now(instance) if qs else ""
    return replace(tr, trend=replace(trend, inflight=build(trend, pid, qs, now, getattr(tr, "runtime_plan", ""))))


def _running_text(inf: Inflight) -> str:
    if not inf.query_start:
        return "此刻正在执行这条语句(开始时刻没取到,已运行多久算不出)"
    if inf.running_s is None:
        return "从 %s 开始执行这条语句(数据库此刻时间没取到或与开始时刻对不上,已运行多久算不出)" % inf.query_start
    text = "从 %s 开始执行这条语句,到数据库此刻已运行 %s(约 %d 秒)" % (
        inf.query_start, runclock.span_text(inf.running_s), inf.running_s)
    if inf.ratio is None:
        return text + ",已结束执行的平均耗时没取到,比不了"
    return text + ",是已结束执行单次平均 %s 的 %.1f 倍" % (_ms(inf.avg_ms), inf.ratio)


def _too_early(inf: Inflight) -> bool:
    """说明不了快慢的不单独说:已运行不到 MIN_RUNNING_S 秒(秒级精度量不了短语句),或还没跑到已结束执行的
    平均耗时;算不出已运行多久时,平时不到 MIN_RUNNING_S 秒就能跑完的语句也不说(只是恰好碰上一次在跑)。"""
    if inf.running_s is None:
        return 0 < inf.avg_ms < MIN_RUNNING_S * 1000.0
    return inf.running_s < MIN_RUNNING_S or (inf.ratio is not None and inf.ratio < 1.0)


def trend_line(inf: Optional[Inflight]) -> str:
    """## Trend 里的一条;还没跑到平均耗时的不说。"""
    if inf is None or _too_early(inf):
        return ""
    line = "- **此刻还有一次执行没结束**:会话 pid=%d %s。它还没结束,**不在上面的平均耗时、倍数与逐日表里**" % (
        inf.pid, _running_text(inf))
    if inf.ratio is not None and inf.ratio >= SLOW_RATIO:
        line += ";这一次已经明显比平时慢,不能只凭上面按已结束执行算的倍数说这条语句没变慢"
    return line + "。\n"


def _nodes_text(seq: Tuple[str, ...]) -> str:
    shown = " / ".join(seq[:NODES_MAX])
    return "`%s`%s" % (shown, " 等 %d 个节点" % len(seq) if len(seq) > NODES_MAX else "")


def plan_line(inf: Optional[Inflight]) -> str:
    """## Plan Changes 里的一条:运行态计划与最近一次记下的计划比节点结构;没比成时空串。"""
    if inf is not None and inf.foreign:
        return ("- **pid=%d 取到的运行态计划扫的是 %s,和 %s 记下的这条语句的计划(扫 %s)对不上**:"
                "取计划时那个会话多半已经在执行下一条语句,## Runtime Plan 那份不能当成这条语句的计划,"
                "也不拿它比计划变没变。\n" % (inf.pid, "、".join(sorted(tables(inf.now_nodes))), inf.plan_hour,
                                         "、".join(sorted(tables(inf.before_nodes)))))
    if inf is None or inf.same_plan is None:
        return ""
    head = "- **此刻在跑的这一次(pid=%d,运行态计划)与 %s 记下的计划" % (inf.pid, inf.plan_hour)
    if inf.same_plan and inf.changed_hour:
        return head + ("节点结构相同**(连接方式与各表的访问路径一致):这份就是 %s 计划变化之后的计划,变化前(%s)记下的是 %s。"
                       "此刻这一次仍走变化后的计划,要和变化前的计划比,不能据此说慢不在计划形状上。\n"
                       % (inf.changed_hour, inf.prior_hour, _nodes_text(inf.prior_nodes)))
    if inf.same_plan:
        slow = not _too_early(inf) and inf.ratio is not None and inf.ratio >= SLOW_RATIO
        return head + "节点结构相同**(连接方式与各表的访问路径一致)%s。\n" % (
            ";这一次慢不在计划形状上,看数据量与等待" if slow else "")
    return (head + "节点结构不同**:%s 记下的是 %s;此刻是 %s(全文见 ## Runtime Plan)。"
            "上面按已结束执行比出的计划变化不含此刻这一次;接着查它为什么换了计划:统计信息(Statistics Freshness)、"
            "索引增删、参数。\n" % (inf.plan_hour, _nodes_text(inf.before_nodes), _nodes_text(inf.now_nodes)))


def ledger_sentence(trend) -> str:
    """台账计划证据摘要后面接的一句;没有在途执行时空串。"""
    inf = getattr(trend, "inflight", None)
    if inf is None or (_too_early(inf) and inf.same_plan is not False):
        return ""
    text = "在途执行(实测,未结束,不在 Current Stats / Trend 的统计里):会话 pid=%d %s" % (inf.pid, _running_text(inf))
    if inf.foreign:
        text += ";取到的运行态计划扫的表与这条语句对不上(会话多半已在执行下一条),未比较"
    if inf.same_plan is not None:
        text += ";运行态计划与 %s 记下的计划节点结构%s" % (inf.plan_hour, "相同" if inf.same_plan else "不同(记下的是 %s,此刻是 %s)" % (
            " / ".join(inf.before_nodes[:NODES_MAX]), " / ".join(inf.now_nodes[:NODES_MAX])))
        if inf.same_plan and inf.changed_hour:
            text += "(那份是 %s 计划变化之后的计划,变化前 %s 记下的是 %s)" % (
                inf.changed_hour, inf.prior_hour, " / ".join(inf.prior_nodes[:NODES_MAX]))
    return text


def foreign(tr) -> bool:
    """取到的运行态计划是不是别的语句的(tunemd / ledgerfacts 据此不把它当成这条语句的计划)。"""
    return bool(getattr(getattr(getattr(tr, "trend", None), "inflight", None), "foreign", False))


__all__ = ["Inflight", "SLOW_RATIO", "attach", "build", "foreign", "latest_plan", "ledger_sentence", "nodes", "plan_line",
           "tables", "trend_line"]
