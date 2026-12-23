#!/usr/bin/env python3
"""lockwait — 锁堵塞分析：谁挡了谁、挡在什么锁上、挡了多久、根源是谁。

只读。生成的 恢复操作**只输出文本，不执行**。

Usage:
    lockwait.py -c <conn> [--limit 20] [--format json] [--timeout 30]
    lockwait.py -c <conn> --from 'YYYY-MM-DD HH:MM[:SS]' [--to …]   # 时段回看(histchain.py,只读 gs_asp)

**此刻模式只能在堵塞发生时抓。** openGauss 的 statement_history 只记 lock_wait_time 总量，不记当时是谁在阻塞。
事后追查「某段时间谁挡了谁」走 --from/--to:读**落表的**活跃会话采样(gs_asp,每个样本带 block_sessionid),
粒度约 asp_sample_interval × asp_flush_rate 秒、只能回看 asp_retention_days 天,见 histchain.py。

2026-12-01 v1.5.5 的两步:现场转来的厂商说明 —— 查询 ASP 的内存对象(dbe_perf.local_active_session 等)概率
触发死循环、内存耗尽、主备倒换,生产环境禁止查询。先删了同时读内存样本的 lockwait.asp_* 与 aspchain.py;
同日按说明里的建议改用落表的 gs_asp,恢复成只读 gs_asp 的 lockwait.hist_* 三条(新名字,还登记着旧版本的环境
不会被误调)。代价:最近还没落表的那段看不到,碰到时写明是哪一段并附限制说明(common/limits.py 的 asp_recent_gap)。

**本文件与 task-7-brief.md 的三处对照（详见 task-7-report.md）：**

1. lockwait.pairs 按 locktag 自连接会把与 waiter 请求模式并不冲突的
   holder 也配进来（无辜旁观者）。这里用 common.lockmodes.conflicts()
   过滤；矩阵不认识的模式不当成「不冲突」丢掉——那等于用一个猜测冒充判定，
   而现场可能正被这一对堵着。保留该行，渲染时明确标「互斥关系未知」。
2. waiter_wait_s / holder_xact_age_s 现在可能是 NULL。**协议把 NULL
   渲染成空串，不是 Python None**（common/grmp/serialize.py 的
   render_cell：value is None 时走 settings.null_text，默认就是空串；
   common/grmp/values.py 的 is_null() 正是为这件事存在的）。这里一律用
   is_null() 判断"未知"，不用 `is None`，也不用 `or 默认值`（后者会把
   真正的 0 也吞成"未知"）。未知时长不折成 0：那会让本该最先报出来的
   一行（被遗弃的预备/2PC 事务，持锁时间不可知）在严重度上显得无害，
   与 pairs.yaml 把它排到结果最前面的用意正好相反。
3. recovery.py 生成的函数已是两参数、会话感知的
   pg_cancel_session(pid, sessionid) / pg_terminate_session(pid, sessionid)。
   本文件调用 recovery.kill_for() 时继承这一点，不重新引入单参数形式。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import dbclock  # noqa: E402
from common import kbsection  # noqa: E402
from common.finding import Finding, Severity, findings_to_json  # noqa: E402
from common.grmp import stale  # noqa: E402
from common.grmp.values import as_float, as_int, is_null  # noqa: E402
from common.lockmodes import conflicts  # noqa: E402
import chain  # noqa: E402
import deadlocklog  # noqa: E402
import deadlockreport  # noqa: E402
from common import histchain  # noqa: E402
import histrender  # noqa: E402
import locktypes  # noqa: E402
import nowsummary  # noqa: E402
import recovery  # noqa: E402
import render  # noqa: E402

SKILL = "gaussdb-lockwait"
DIM = "Locks"

WAIT_WARN_S = 5.0
WAIT_CRIT_S = 60.0

PAIRS_SCRIPT = "lockwait.pairs"
# 计数用的取数上限(v1.6.1):lockwait.pairs 的 LIMIT 在 SQL 里生效,原先直接按 --limit(默认 20)取,
# 「排在等锁 DDL 后面的会话数」「N 个会话被阻塞」都是在截断后的 20 行上数的 —— 阻塞会话多于 20 个时会严重少算。
# 现在按这个上限取全(中间件结果集上限 10000 行),计数与判定在全量上做,阻塞明细仍按 --limit 截断并注明。
FETCH_CAP = 2000
CHAIN_SCRIPT = "lockwait.chain"

TS_FMT = "%Y-%m-%d %H:%M:%S"

# 此刻模式没发现时的一句话结论(2026-12-01 v1.5.5 降噪 N9):现场噪音报告 —— 空结果时 JSON 只有空 findings、
# 没有一句结论;健康检查报「长事务挡住 vacuum」而这里报无阻塞,被当成口径不一致。两者是不同现象,判定不改,
# 只在这里指一句长事务与空闲事务的去处。
NO_WAIT = "此刻没有锁等待与阻塞链（检查于 %s）。"
XACT_HINT = "长事务与空闲事务看健康检查的事务维。"


LOCAL_CLOCK = dbclock.LABEL_LOCAL      # 「本机时间」
DB_CLOCK = dbclock.LABEL_DB            # 「数据库时间」


def _instance(conn_name: str):
    """取数的那台:给了连接名就解析成 Connection(common/dbclock 按它找环境档案);没给 = 本次会话那台(None)。"""
    if not conn_name:
        return None
    try:
        return common.config.resolve(conn_name)
    except (common.ConfigError, OSError, ValueError):
        return None


def _clock(instance=None) -> tuple:
    """检查时刻与口径 (YYYY-MM-DD HH:MM:SS, 口径)(v1.6.2):按登录建档时测得的库钟点偏移(common/dbclock),
    口径「数据库时间」;没测到时退回本机时间,口径「本机时间」。容器与库常不在同一时区,原先一律取本机时间,
    模型拿「检查于」去对库里的会话、快照时刻会对错时段。单列一个函数,单测可以换掉。"""
    at, basis = dbclock.db_now(instance)
    return at.strftime(TS_FMT), basis


@dataclass(frozen=True)
class LockReport:
    pairs: list = field(default_factory=list)
    edges: list = field(default_factory=list)
    roots: dict = field(default_factory=dict)
    deadlocks: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    checked_at: str = ""          # 取数时刻 'YYYY-MM-DD HH:MM:SS'(2026-12-01 v1.5.5 N9)
    clock: str = ""               # checked_at 的口径:「数据库时间」或「本机时间」(v1.6.2,见 _clock)
    all_pairs: list = field(default_factory=list)   # 截断前的全部阻塞对(计数用);pairs 是按 --limit 截断后的明细
    capped: bool = False          # 原始行取满了 FETCH_CAP,计数可能偏少
    missing: tuple = ()

    @property
    def counted(self) -> list:
        """计数用的阻塞对:有全量就用全量(单测直接构造 LockReport 时没有,退回明细)。"""
        return self.all_pairs or self.pairs


def _mode_conflict(holder_mode, waiter_mode):
    """三态判定：True/False/None（None＝矩阵不认识这个模式，判不出）。"""
    try:
        return conflicts(holder_mode, waiter_mode)
    except KeyError:
        return None


def _filter_conflicting(pairs: list) -> list:
    """按 8 级锁矩阵过滤掉「无辜旁观者」holder。

    lockwait.pairs 在同一 locktag 上把 waiter 与**每一个**已授予的 holder
    配对，其中只有模式互斥的那些才是真正挡住 waiter 的会话；其余只是碰巧
    在同一把锁上、模式并不冲突的旁观者，不该出现在报告里（会被误当成
    「有 N 个会话阻塞」）。

    矩阵不认识的模式（conflicts() 抛 KeyError）不当「不冲突」处理——那是
    冒充一个我们根本没做出的判定，而现场可能正被这一对堵着。这种行的
    唯一正确处理是**保留**，交给渲染层明确标注「互斥关系未知」，让人自己
    判断，而不是让它悄悄从报告里消失。
    """
    kept = []
    for p in pairs:
        verdict = _mode_conflict(p.get("holder_mode"), p.get("waiter_mode"))
        if verdict is not False:   # True 或 None（未知）都保留
            kept.append(p)
    return kept


# DDL:改表结构、建删索引、清表、整表重写这类要拿表级强锁的语句(按语句开头认)
_DDL = re.compile(r"^\s*(ALTER\s+(TABLE|INDEX)|DROP\s+(TABLE|INDEX)|TRUNCATE|CREATE\s+(UNIQUE\s+)?INDEX|REINDEX|"
                  r"VACUUM\s+FULL|CLUSTER|LOCK\s+TABLE)\b", re.I)


def is_ddl(query) -> bool:
    return bool(_DDL.match(str(query or "")))


def _queued_behind(raw_pairs: list, kept: list) -> list:
    """锁队列:排在「正在等锁的请求」(多是 DDL)后面的业务会话(2026-11-05 补)。

    锁按先来后到排队:一个 AccessExclusive 请求(ALTER / TRUNCATE ……)在等时,后来的 AccessShare 请求即使与
    已持锁者并不冲突,也得排在它后面等。lockwait.pairs 只把等待者与**已授予**的持锁者配对,这些排队的业务会话
    与持锁者不冲突,被 _filter_conflicting 当旁观者滤掉 —— 报告里恰恰看不到被堵得最多的那一批业务会话。
    这里用同一批原始行补回来:同一把锁上,另有一个与它冲突、等得更久的等锁请求,它就排在那个请求后面;
    补回的一对以那个请求为「持有方」,标 queued_behind,渲染时写明「本身也在等锁」。
    """
    kept_waiters = {as_int(p.get("waiter_sessionid")) for p in kept}
    by_tag: dict = {}
    for p in raw_pairs:
        by_tag.setdefault(p.get("locktag"), {})[as_int(p.get("waiter_sessionid"))] = p
    out = []
    for rows in by_tag.values():
        for sid, w in rows.items():
            if sid in kept_waiters:
                continue
            ahead = [d for dsid, d in rows.items()
                     if dsid != sid and _mode_conflict(d.get("waiter_mode"), w.get("waiter_mode")) is not False
                     and (_wait_seconds(d) or 0.0) >= (_wait_seconds(w) or 0.0)]
            if not ahead:
                continue
            d = max(ahead, key=lambda r: _wait_seconds(r) or 0.0)
            out.append(dict(w, holder_pid=d.get("waiter_pid"), holder_sessionid=d.get("waiter_sessionid"),
                            holder_mode=d.get("waiter_mode"), holder_state="等锁中(排在它前面)",
                            holder_user=d.get("waiter_user"), holder_app=d.get("waiter_app"),
                            holder_xact_age_s="", holder_query=d.get("waiter_query"), queued_behind=True))
    return out


def _ddl_findings(pairs: list) -> list:
    """DDL 引起的锁等待:等锁的 DDL 堵住后面的业务,或执行中的 DDL 长时间持锁(站在应用 / 运维 DBA 角度给处置)。"""
    out = []
    queued = [p for p in pairs if p.get("queued_behind")]
    by_ddl: dict = {}
    for p in queued:
        if is_ddl(p.get("holder_query")):
            by_ddl.setdefault(as_int(p.get("holder_sessionid")), []).append(p)
    for sid, ps in by_ddl.items():
        d = ps[0]
        apps = sorted({str(p.get("waiter_app") or "").strip() for p in ps} - {""})
        wait = next((p.get("waiter_wait_s") for p in pairs
                     if as_int(p.get("waiter_sessionid")) == sid and not p.get("queued_behind")), "")
        out.append(Finding(
            DIM, "LOCK_QUEUE_BEHIND_DDL", Severity.WARN, "排在等锁 DDL 后面的会话数", str(len(ps)), ">0",
            "%s 上的 DDL(会话 %s%s,%s)自己在等锁,后面排着 %d 个业务会话%s —— 它们与已持锁者并不冲突,"
            "是被这条等锁的 DDL 挡在队列里。先请应用负责人或变更负责人核对这次请求，决定能否由原连接安全撤回并改到低峰执行。"
            "重新排期时可评估 DDL 所在连接的会话级 lockwait_timeout。%s考虑取消这条 DDL 的语句，再复查队列。"
            % (d.get("lock_object") or d.get("locktype"), sid,
               ("，应用 %s" % d.get("holder_app")) if d.get("holder_app") else "",
               ("等待方语句已运行 %s 秒" % wait) if not is_null(wait) and wait != "" else "等待时长未知",
               len(ps), ("(应用 %s)" % "、".join(apps[:5])) if apps else "", recovery.DBA_FALLBACK)))
    held = {}
    for p in pairs:
        if not p.get("queued_behind") and p.get("holder_state") == "active" and is_ddl(p.get("holder_query")):
            held.setdefault(as_int(p.get("holder_sessionid")), []).append(p)
    for sid, ps in held.items():
        p = ps[0]
        out.append(Finding(
            DIM, "LOCK_DDL_HOLDER", Severity.WARN, "执行中的 DDL 持锁挡住的会话数", str(len(ps)), ">0",
            "会话 %s%s 正在执行 DDL(%s),持有 %s 挡住 %d 个会话。先请应用负责人或变更负责人核对进度和事务影响，"
            "决定能否安全结束事务并改到低峰执行。%s考虑取消这条 DDL 的语句，再复查阻塞关系。"
            % (sid, ("（应用 %s）" % p.get("holder_app")) if p.get("holder_app") else "",
               render.truncate(p.get("holder_query") or "", 60), p.get("holder_mode"), len(ps), recovery.DBA_FALLBACK)))
    return out


def collect(runner, limit: int, instance=None) -> LockReport:
    # lockwait.pairs 的 LIMIT 在 SQL 里先于这里的冲突过滤与锁队列补回生效,所以按 FETCH_CAP 取全:
    # 计数(排在等锁 DDL 后面的会话数、被阻塞会话数)与判定都在全量上做,只有阻塞明细按 --limit 截断(v1.6.1)。
    checked_at, clock = _clock(instance)
    fetch = max(int(limit), FETCH_CAP)
    missing = []
    try:
        raw_pairs = runner.run(PAIRS_SCRIPT, {"limit": fetch})
    except stale.StaleScriptError as exc:
        missing.append(exc.finding.script)
        raw_pairs = []
    all_pairs = _filter_conflicting(raw_pairs)
    all_pairs = all_pairs + _queued_behind(raw_pairs, all_pairs)
    try:
        raw_edges = runner.run(CHAIN_SCRIPT, {})
    except stale.StaleScriptError as exc:
        if missing:
            raise
        missing.append(exc.finding.script)
        raw_edges = []
    edges = [(as_int(e["sessionid"]), as_int(e["block_sessionid"]))
             for e in raw_edges]
    roots = chain.roots(edges)
    deadlocks = chain.cycles(edges)
    findings = _judge(all_pairs, deadlocks) + _ddl_findings(all_pairs)
    return LockReport(pairs=all_pairs[:max(int(limit), 1)], edges=edges, roots=roots,
                      deadlocks=deadlocks, findings=findings, checked_at=checked_at, clock=clock,
                      all_pairs=all_pairs, capped=len(raw_pairs) >= fetch, missing=tuple(missing))


def _wait_seconds(p: dict):
    """取一对的等待秒数。未知（NULL，协议里是空串）原样返回 None，
    不折成 0——0 与「取不到」是两个不同的事实。"""
    raw = p.get("waiter_wait_s")
    return None if is_null(raw) else as_float(raw)


def _judge(pairs: list, deadlocks: list) -> list:
    """阈值判定 —— 确定性的，LLM 不得更改。"""
    out = []
    if deadlocks:
        out.append(Finding(
            DIM, "LOCK_DEADLOCK", Severity.CRITICAL, "死锁环数",
            str(len(deadlocks)), ">0",
            "环上的会话：" + "；".join(
                ", ".join(str(s) for s in ring) for ring in deadlocks)))
    if not pairs:
        return out

    waits = [_wait_seconds(p) for p in pairs]
    known = [w for w in waits if w is not None]
    unknown_count = len(waits) - len(known)
    longest_known = max(known) if known else None

    # 未知时长不当 0：0 意味着"确认过、几乎没等"，未知意味着"等了多久
    # 不知道，可能是被遗弃的预备/2PC 事务，锁可能一直挂着"。与
    # pairs.yaml 的 ORDER BY waiter_wait_s DESC NULLS FIRST 同一立场——
    # 未知在严重度上至少与已知最长值一样紧急，归到最高档，绝不能因为
    # "凑不出一个数字"就显得比已知的长等待更无害。
    if unknown_count or (longest_known is not None and longest_known >= WAIT_CRIT_S):
        code, sev = "LOCK_WAIT_LONG", Severity.CRITICAL
        thr = ">=%.0fs 或时长未知" % WAIT_CRIT_S
        if unknown_count:
            value = ("未知（%d/%d 条等待时长取不到，很可能是被遗弃的预备/2PC "
                     "事务持锁，持续时间不可知；已知最长 %s）"
                     % (unknown_count, len(pairs),
                        "%.1fs" % longest_known if longest_known is not None else "无"))
        else:
            value = "%.1fs" % longest_known
    elif longest_known is not None and longest_known >= WAIT_WARN_S:
        code, sev = "LOCK_WAIT", Severity.WARN
        thr = ">=%.0fs" % WAIT_WARN_S
        value = "%.1fs" % longest_known
    else:
        code, sev = "LOCK_BLOCKED", Severity.NOTICE
        thr = ">0"
        value = "%.1fs" % longest_known

    out.append(Finding(
        DIM, code, sev, "等待方最长语句运行时间", value, thr,
        "%d 个会话被阻塞；最久的一条等在 %s 上"
        % (len({as_int(p.get("waiter_sessionid")) for p in pairs}),
           pairs[0].get("lock_object") or pairs[0].get("locktype"))))

    for p in pairs:
        if str(p.get("holder_state") or "").startswith("idle in transaction"):
            age_raw = p.get("holder_xact_age_s")
            age_display = "未知" if is_null(age_raw) else age_raw
            out.append(Finding(
                DIM, "LOCK_ROOT_IDLE_XACT", Severity.WARN, "空闲事务持锁",
                "会话 %s" % p.get("holder_sessionid"), "不应长期持有",
                "状态 %s，事务已持续 %s 秒，仍持有 %s"
                % (p.get("holder_state"), age_display, p.get("holder_mode"))))
            break
    return out


def _wait_display(p: dict) -> str:
    """等待方语句已运行的秒数。它比持有方当前事务还长时,这一次锁等待最多只有持有方事务那么久(事务级的锁在事务里
    才拿到;会话级的咨询锁除外),在格子里注明上限 —— 否则读的人会把整条语句(如存储过程调用)已跑的时长当成锁等了多久。"""
    raw = p.get("waiter_wait_s")
    if is_null(raw):
        return "未知"
    held = p.get("holder_xact_age_s")
    if (not is_null(held) and str(p.get("locktype") or "") != "advisory"
            and _num(held) is not None and _num(raw) is not None and _num(raw) > _num(held)):
        return "%s（本次锁等待≤%s）" % (raw, held)
    return str(raw)


def _num(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def kb_section(findings) -> str:
    """「本行知识库参照」:按每条 finding 查本行知识库,走公共入口 common/kbsection(与 waitevent / vacuum 等同一个)。

    2026-12-01 v1.5.5(降噪 N3):原先这里直连 section_for,知识库未接入时也留「> 知识库未接入(原因)」一行;
    改走 kbsection 后未接入整节不出(返回空串),「未接入」由登录与部署自检说一次。永不抛、不影响主报告。
    只在 markdown 里查:health 用 --format json 拉本脚本,会对汇总后的发现统一检索。
    """
    return kbsection.markdown(findings)


def _hms(ts: str) -> str:
    """'YYYY-MM-DD HH:MM:SS' → 'HH:MM:SS';没记下检查时间时如实说。"""
    return ts[11:19] if len(ts or "") >= 19 else "时间未记录"


def _at(rep: LockReport) -> str:
    """「检查于」后面那一截:钟点 + 口径(数据库时间 / 本机时间);没记下时间时不加口径。
    这一截都写在一对括号里(「……（检查于 10:21:05，数据库时间）」),口径用逗号接,不再套一层括号。"""
    hms = _hms(rep.checked_at)
    return "%s，%s" % (hms, rep.clock) if rep.clock and len(rep.checked_at or "") >= 19 else hms


def empty_sentence(rep: LockReport) -> str:
    """没有阻塞对、也没有死锁环时的一句话结论(2026-12-01 v1.5.5 N9)。

    阻塞链视图里还有等待边、只是没配出成对明细时(两条查询之间状态变了),不说「没有阻塞链」——
    那与链数据矛盾;如实说有几条边、请稍后再查一次。"""
    at = _at(rep)
    if rep.missing:
        edges = "、".join("%s → %s" % e for e in rep.edges[:10])
        return ("锁等待未核实完整（检查于 %s），%s 不可用。" % (at, "、".join(rep.missing))
                + ("采到 %d 条等待边，等待方 → 持有方为 %s。" % (len(rep.edges), edges) if edges
                   else "不能排除阻塞。"))
    if rep.edges:
        return ("此刻没有配出成对的锁等待明细（检查于 %s），但阻塞链视图里还有 %d 条等待边 —— "
                "两条查询之间状态可能已经变化，请稍后再查一次。" % (at, len(rep.edges)))
    return NO_WAIT % at + XACT_HINT


def summary(rep: LockReport) -> str:
    """JSON 的 summary:一句话结论,有没有发现都给(2026-12-01 v1.5.5 N9,空结果时不再只有空 findings)。"""
    if not rep.pairs and not rep.deadlocks:
        return empty_sentence(rep)
    at = _at(rep)
    if not rep.pairs:
        return "检测到 %d 个死锁环，但未能取得对应的持有者/等待者明细（检查于 %s）。" % (len(rep.deadlocks), at)
    waiters = {as_int(p.get("waiter_sessionid")) for p in rep.counted}
    ring = "；检测到 %d 个死锁环" % len(rep.deadlocks) if rep.deadlocks else ""
    return "此刻有 %d 对阻塞关系，涉及 %d 个等待会话（检查于 %s）%s。" % (len(rep.counted), len(waiters), at, ring)


def to_json(rep: LockReport) -> str:
    """此刻模式的 --format json:统一信封 + summary + checked_at(只增不减,health 汇总照旧只读 findings)。"""
    d = json.loads(findings_to_json(rep.findings, skill=SKILL))
    return json.dumps(dict(d, summary=summary(rep), checked_at=rep.checked_at, checked_clock=rep.clock),
                      ensure_ascii=False, indent=2)


def render_markdown(rep: LockReport) -> str:
    if not rep.pairs:
        # **空结果要明说。** 空白会被读成「这项没查」。
        if rep.deadlocks:
            # pairs 与 chain 是两条独立查询，中间有时间差：理论上可能查到
            # 死锁环、却拿不到对应的持有者/等待者明细（状态在两次查询之间
            # 变了）。这时不能说"此刻没有锁等待"——那与死锁环矛盾。
            return ("# 锁堵塞分析\n\n检测到死锁环，但未能取得对应的持有者/"
                    "等待者明细（两次查询之间状态发生了变化）。环上的会话："
                    + "；".join(" → ".join(str(s) for s in ring) + " → …回到起点"
                                for ring in rep.deadlocks) + "\n\n" + kb_section(rep.findings))
        # 一句话结论 + 长事务的去处(2026-12-01 v1.5.5 N9;原先是「当前无锁等待 —— 查询正常返回……」)
        return "# 锁堵塞分析\n\n" + empty_sentence(rep) + "\n\n" + kb_section(rep.findings)

    waiter_ids = sorted({as_int(p.get("waiter_sessionid")) for p in rep.counted})
    deepest = max((chain.depth(rep.edges, sid) for sid in waiter_ids), default=0)
    unknown_mode_count = sum(
        1 for p in rep.pairs
        if _mode_conflict(p.get("holder_mode"), p.get("waiter_mode")) is None)
    root_groups = chain.blocked_by_root(rep.edges)

    out = ["# 锁堵塞分析\n",
           "共 %d 条阻塞链、%d 对阻塞关系，涉及 %d 个等待会话，阻塞链最深 %d 层（检查于 %s）。\n"
           % (len(root_groups), len(rep.counted), len(waiter_ids), deepest, _at(rep))]
    out.extend(_truncation_notes(rep))
    # 结论在最前面(v1.6.2):根阻塞者的应用、账号、状态、事务时长,轮流互等 —— 不埋在明细后面
    out.extend(nowsummary.conclusion(rep, root_groups))
    if unknown_mode_count:
        out.append("> %d 对的锁模式不在已知的 8 级矩阵里，互斥关系无法判定，"
                   "已保留在明细中并单独标注，未按「不冲突」丢弃。\n"
                   % unknown_mode_count)
    if rep.deadlocks:
        out.append("> **检测到死锁**：" + "；".join(
            " → ".join(str(s) for s in ring) + " → …回到起点"
            for ring in rep.deadlocks) + "\n")
    # 本行知识库对这些锁发现怎么说——放在明细之前,处置建议(含下面的快速恢复操作)以它为首选依据。
    # 未接入时 kb_section 是空串(整节不出),不留空行
    kb = kb_section(rep.findings)
    if kb:
        out.append(kb)

    out.extend(_pair_details(rep))
    out.extend(_root_sections(rep, root_groups))
    out.append("\n" + _with_note(_render_recovery_section(rep), nowsummary.hot_recovery_note(rep, root_groups)))
    return "\n".join(out)


def _with_note(section: str, note: str) -> str:
    """把提醒放在「快速恢复操作」标题之后、根会话操作之前(v1.7.3:高频短事务排队时结束根会话不是止血)。"""
    if not note:
        return section
    head, sep, rest = section.partition("\n\n")
    return head + "\n\n" + note + ("\n" + rest if sep else "")


def _truncation_notes(rep: LockReport) -> list:
    """明细被 --limit 截断、或取数到了上限时说清楚:计数按全部算,明细与恢复核对只列前 N 对(v1.6.1)。"""
    out = []
    total = len(rep.counted)
    if total > len(rep.pairs):
        out.append("> 阻塞明细只列前 %d 对（共 %d 对，--limit 调整）；上面的计数和下面的判定按全部 %d 对算，"
                   "快速恢复操作一节只核对明细里列出的这 %d 对。\n" % (len(rep.pairs), total, total, len(rep.pairs)))
    if rep.capped:
        out.append("> 成对明细取到了上限 %d 行，阻塞对可能没取全，计数可能偏少。\n" % FETCH_CAP)
    return out


def _pair_details(rep: LockReport) -> list:
    out, body = [], []
    for p in rep.pairs:
        body.append([
            str(p.get("waiter_sessionid")),
            str(p.get("holder_sessionid")) + ("（本身也在等锁，排在它前面）" if p.get("queued_behind") else ""),
            "%s ← %s" % (p.get("waiter_mode"), p.get("holder_mode")),
            "%s %s" % (p.get("locktype"), p.get("lock_object") or ""),
            _wait_display(p),
            str(rep.roots.get(as_int(p.get("waiter_sessionid")), "")),
            render.truncate(p.get("holder_query") or "", 60),
        ])
    out.append("## 阻塞明细\n")
    out.append(render.table(
        ["等待会话", "持有会话", "模式对(waiter←holder)", "锁对象",
         "等待方语句已运行(秒)", "根阻塞会话", "持有方最后可见语句"], body))

    out.append("\n## 互斥关系\n")
    for p in rep.pairs[:5]:
        # 按锁类型说:8 级矩阵与「典型语句」只适用于表锁,事务号 / 行 / 咨询锁各有各的意思(见 locktypes.py)
        try:
            reason, detail = locktypes.explain(p.get("locktype"), p.get("holder_mode"),
                                               p.get("waiter_mode"), p.get("waiter_query") or "")
        except KeyError as exc:
            reason = "互斥关系未知：%s" % exc
            detail = "（未知锁模式，无法给出典型语句）"
        out.append("- 会话 %s ← %s：%s\n  %s"
                   % (p.get("waiter_sessionid"), p.get("holder_sessionid"),
                      reason, detail))

    return out


def _root_sections(rep: LockReport, root_groups: dict) -> list:
    out = ["\n## 阻塞链与根\n"]
    if CHAIN_SCRIPT in rep.missing:
        out.append("阻塞链数据不可用，未核实根阻塞者和死锁环。\n")
    elif not root_groups:
        out.append("没有可归纳的阻塞链（`lockwait.chain` 未给出可用的边，"
                   "「根阻塞会话」栏留空）。\n")
    else:
        mutual = nowsummary.flip_sessions(rep)
        for root, blocked in root_groups.items():
            out.append(nowsummary.root_entry(root, blocked, mutual))
    out.append("")

    ddl = [f for f in rep.findings if f.code in ("LOCK_QUEUE_BEHIND_DDL", "LOCK_DDL_HOLDER")]
    if ddl:
        out.append("## DDL 引起的锁等待\n")
        for f in ddl:
            out.append("- **%s**（%s）：%s" % (f.metric, f.severity.label(), f.evidence))
        out.append("")

    return out


def _direct_blockers(edges: list) -> dict:
    """保留每个等待会话的全部直接阻塞者，以便核对中间节点和共同阻塞者。"""
    out: dict = {}
    for waiter, blocker in edges:
        bucket = out.setdefault(waiter, [])
        if blocker not in bucket:
            bucket.append(blocker)
    return out


def _released_by_killing(blockers: dict, node: int, target: int) -> bool:
    """仅检查所有已采等待路径是否都通向目标。没有出边或遇到环时不推定依赖。"""
    stack = [(node, frozenset())]
    while stack:
        cur, visiting = stack.pop()
        if cur == target:
            continue                      # 这条分支落到 target 上了
        if cur in visiting:
            return False                  # 绕回来了，没碰到 target
        waiting_on = blockers.get(cur)
        if not waiting_on:
            return False                  # chain 没说它在等谁
        deeper = visiting | {cur}
        for nxt in waiting_on:
            stack.append((nxt, deeper))
    return True


def _classify_pairs(rep: LockReport) -> dict:
    """每对等待关系出现一次。对照 pairs 和 chain 的覆盖，区分根、中间节点、共同阻塞者和缺口。"""
    root_ids = set(rep.roots.values())
    holder_sids_in_pairs = {as_int(p.get("holder_sessionid")) for p in rep.pairs}
    blockers = _direct_blockers(rep.edges)

    buckets: dict = {"root": [], "data_gap": [], "coblocker": [],
                     "intermediate": [], "orphan_root": [], "mutual": []}
    flips = {(as_int(p.get("waiter_sessionid")), as_int(p.get("holder_sessionid"))) for p in nowsummary.taking_turns(rep)}
    for p in rep.pairs:
        waiter_sid = as_int(p.get("waiter_sessionid"))
        holder_sid = as_int(p.get("holder_sessionid"))
        if (waiter_sid, holder_sid) in flips:
            buckets["mutual"].append(p)      # 轮流互等 / 同一作业两份互等:没有固定的根(nowsummary.py)
            continue
        if holder_sid in root_ids:
            buckets["root"].append(p)
            continue
        if waiter_sid not in rep.roots:
            buckets["data_gap"].append(p)
            continue
        root_sid = rep.roots[waiter_sid]
        if not _released_by_killing(blockers, holder_sid, root_sid):
            buckets["coblocker"].append(p)
        elif root_sid in holder_sids_in_pairs:
            buckets["intermediate"].append(p)
        else:
            buckets["orphan_root"].append(p)
    return buckets


def _dedup_by_holder(pairs: list) -> list:
    """按已采根会话去重，避免把同一事务重复列为不同的应用核对事项。"""
    seen, out = set(), []
    for p in pairs:
        h = as_int(p.get("holder_sessionid"))
        if h not in seen:
            seen.add(h)
            out.append(p)
    return out


def _dedup_by_waiter_and_holder(pairs: list) -> list:
    """按 (waiter, holder) 这一对去重——枚举"缺口"类文本的单位是
    「对阻塞关系」，按 holder 单独折叠会让两个不同 waiter 撞上同一个
    holder 时被压成一条，数字和枚举都比实际少。"""
    seen, out = set(), []
    for p in pairs:
        key = (as_int(p.get("waiter_sessionid")), as_int(p.get("holder_sessionid")))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _waiters_by_holder(pairs: list) -> dict:
    """按根会话保留实测等待方，去重并保持原采样顺序。"""
    out: dict = {}
    for p in pairs:
        h = as_int(p.get("holder_sessionid"))
        w = p.get("waiter_sessionid")
        bucket = out.setdefault(h, [])
        if w not in bucket:
            bucket.append(w)
    return out


def _kill_statements(root_holders: list):
    """已确认根的 pid 和 sessionid 均须来自采样。保留缺失或格式错误的原因以便人工核对。"""
    kills, failures = [], []
    for p in root_holders:
        pid_raw = p.get("holder_pid")
        sid_raw = p.get("holder_sessionid")
        if is_null(pid_raw) or is_null(sid_raw):
            failures.append((p, "holder_pid/holder_sessionid 缺失（NULL），"
                                "拒绝用默认值 0 顶替去生成 恢复操作"))
            continue
        try:
            safe = dict(p)
            safe["holder_pid"] = as_int(pid_raw)
            safe["holder_sessionid"] = as_int(sid_raw)
        except (ValueError, TypeError) as exc:
            failures.append((p, str(exc)))
            continue
        kills.append(recovery.kill_for(safe))
    return kills, failures


def _render_recovery_section(rep: LockReport) -> str:
    """每个实测的等待方和持有方都列出，只有已确认的根进入处置核对。"""
    if not rep.pairs:
        return recovery.render_kills([])
    buckets = _classify_pairs(rep)
    waiters = _waiters_by_holder(buckets["root"])
    kills, failures = _kill_statements(_dedup_by_holder(buckets["root"]))
    pairs = {name: _dedup_by_waiter_and_holder(rows) for name, rows in buckets.items()}
    return recovery.render_roots(kills, failures, waiters, rep.roots, pairs) + nowsummary.mutual_recovery(pairs["mutual"])


def _read_log(path: str) -> str:
    """`-` = 标准输入(用户贴进对话的日志段走 heredoc);否则是文件。按 UTF-8 读,坏字节替换掉不报错。"""
    if path == "-":
        return sys.stdin.read(deadlocklog.MAX_BYTES + 1)
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return fh.read(deadlocklog.MAX_BYTES + 1)


def run_deadlock_log(path: str, fmt: str) -> int:
    """死锁日志解析:不连库,只读用户给的日志文本(见 deadlocklog.py 为什么这样做)。"""
    try:
        text = _read_log(path)
    except OSError as exc:
        print("error: 读不了日志 %s:%s" % (path, exc), file=sys.stderr)
        return 2
    parsed = deadlocklog.parse(text)
    if fmt == "json":
        print(json.dumps(deadlockreport.to_dict(parsed), ensure_ascii=False, indent=2))
    else:
        print(deadlockreport.render_markdown(parsed), end="")
    return 0


def _span_ts(text: str, what: str) -> str:
    """'YYYY-MM-DD HH:MM[:SS]' → 'YYYY-MM-DD HH:MM:SS';格式不对抛 ValueError(白名单的 DateTime 参数只认这一种)。"""
    t = " ".join((text or "").replace("T", " ").split())
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(t, fmt).strftime(TS_FMT)
        except ValueError:
            continue
    raise ValueError("%s %r 格式不对,要 YYYY-MM-DD HH:MM 或 YYYY-MM-DD HH:MM:SS(数据库所在时区)" % (what, text))


def _span_window(runner, args):
    """(起, 止)。终点不给 = 到数据库此刻(先取一次 hist_status 拿数据库时钟;没带回时按 common/dbclock 兜底)。"""
    begin = _span_ts(args.from_, "--from")
    end = _span_ts(args.to, "--to") if args.to else ""
    if not end:
        st = histchain.parse_status(runner.run(histchain.STATUS_SCRIPT, {"begin_time": begin, "end_time": begin}))
        end = st.db_now or _clock(_instance(args.conn))[0]
    if end <= begin:
        raise ValueError("终点 %s 不晚于起点 %s" % (end, begin))
    return begin, end


def span_dict(rep, findings) -> dict:
    """--from/--to 的 JSON:统一信封 + asp 段(histrender.to_dict) + summary + limits(碰到没落表那段时的限制说明)。"""
    d = json.loads(findings_to_json(findings, skill=SKILL))
    return dict(d, summary=histrender.summary(rep), asp=histrender.to_dict(rep),
                limits=histrender.limits_text(rep))


def run_span(runner, args) -> int:
    """时段回看:某段时间里谁挡了谁,只读落表的 gs_asp(2026-12-01 v1.5.5,见模块说明)。"""
    try:
        begin, end = _span_window(runner, args)
        rep = histchain.collect(runner, begin, end)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (common.DBError, access.QueryError) as exc:
        # 现场环境没导入新增的三条白名单时落到这里:说清是缺脚本,不是「没有锁等待」。
        # v1.5.9:取数器认出了是哪条没登记 / 还是旧版本时,点名属于哪份增量、怎么对齐(common/grmp/stale.py)
        if isinstance(exc, stale.StaleScriptError):
            print(stale.error_line(runner, exc), file=sys.stderr)
        else:
            print(f"error: 时段锁回溯取数失败({exc})。需要白名单里有 {' / '.join(histchain.SCRIPTS)} 三条脚本",
                  file=sys.stderr)
        return 2
    findings = histchain.judge(rep, DIM, WAIT_WARN_S, WAIT_CRIT_S)
    found = list(getattr(runner, "found", []) or [])
    if args.format == "json":
        print(stale.json_with(json.dumps(span_dict(rep, findings), ensure_ascii=False, indent=2), found))
        return 0
    out = histrender.render_markdown(rep, findings, common.config.resolved_name(args.conn), args.limit)
    print(stale.prepend(out + (kb_section(findings) if findings else ""), found), end="")
    return 0


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog="lockwait.py",
                                 description="锁堵塞分析（只读；恢复操作只生成不执行）")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--limit", type=int, default=20, help="阻塞明细条数上限")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    # 死锁明细只在数据库日志里(次数之外数据库不留),本工具读不到日志 —— 由用户把日志段给过来
    ap.add_argument("--deadlock-log", default="", metavar="文件|-",
                    help="解析数据库日志里的死锁段(含 deadlock detected 的那几段);- 表示从标准输入读。不连库")
    # 时段回看:只读落表的活跃会话采样(gs_asp),不生成恢复操作(见 histchain.py);最近还没落表的那段看不到
    ap.add_argument("--from", dest="from_", default="", metavar="'YYYY-MM-DD HH:MM'",
                    help="时段回看起点(数据库所在时区);给了就不看此刻,改读落表的活跃会话采样(gs_asp)")
    ap.add_argument("--to", default="", metavar="'YYYY-MM-DD HH:MM'", help="时段回看终点;不给 = 到此刻")
    args = ap.parse_args(argv)
    if args.deadlock_log:
        return run_deadlock_log(args.deadlock_log, args.format)
    if args.to and not args.from_:
        ap.error("--to 要和 --from 一起给")
    cli.apply_session_arg(args)

    try:
        # Guard:认出没登记 / 还是旧版本的脚本,与健康检查同一口径(v1.5.9,common/grmp/stale.py)
        runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.from_:
        rc = run_span(runner, args)
        stale.record(runner, args.conn)
        return rc
    try:
        rep = collect(runner, args.limit, _instance(args.conn))
    except (common.DBError, access.QueryError) as exc:
        stale.record(runner, args.conn)
        print(stale.error_line(runner, exc), file=sys.stderr)
        return 2
    stale.record(runner, args.conn)
    try:
        if args.format == "json":
            print(stale.json_with(to_json(rep), runner.found))
        else:
            print(stale.prepend(render_markdown(rep), runner.found), end="")
        return 0
    except (ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
