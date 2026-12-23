"""首诊包并发采集与证据台账组装 —— 并发完成环境读取、本地 KB 检索与数据库快查，输出 ≤2 KB 摘要并原子落盘明细。"""
from __future__ import annotations

import json
import os
import pathlib
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import action_risk, config as gconfig, histchain
from .. import timeline as tl
from ..env_profile.parsers import build_summary_line
from ..grmp.safe_call import SafeResult, collect_stale_findings, format_unavailable, safe_run
from ..kb import env_weight as kbenv
from ..kb import query as kbquery
from . import assessment, budget as tbudget, history
from . import autonomous as tauto
from .candidates import action_candidates, candidate_causes, case_action_material, fact_question, historical_question, kb_action_conditions, runbook_action_material
from .dispatch import _CHANGE_CORROBORATION_RE, _SYS_OBJ_PREFIXES, _extract_sql_objects, _has_lock_conflict_signals
from . import changes as tchanges
from . import compound as tcompound
from . import dispatch as tdispatch
from . import replication as trepl
from . import recurring as trecur
from . import running_mem as trmem
from . import running_sql as trunning
from . import window_sql as twsql
from . import runtime_plan as truntime
from . import conn_mix as tconn
from . import cpu_rank as tcpu
from . import session_mix as tmix
from . import standby_cancel as tcancel
from . import stats_skew as tstats
from . import switches as tswitch
from . import kb_terms as tkb
from . import parse_time as tparse
from . import sql_delta as tsql
from . import time_model as tmodel
from . import wait_event_delta as twed
from . import winprobe as twin
from . import winsnap as twinsnap
from . import vacuum_root as tvacuum
from . import obs_clock
from . import idle_txn as tidle
from .lock_chain import LockChainSummary, analyze_lock_chain, lock_evidence_fields

if TYPE_CHECKING:
    from ..inspect.profile import Profile

# 1.7.0 拆到 kb_terms.py,旧的私有名留着(单测与其他模块按这些名字引用)
_kb_hits_from_result = tkb.hits_from_result
_extract_triage_kb_features = tkb.extract_features

ENV_TRIAGE_CONCURRENCY = "GSDB_TRIAGE_CONCURRENCY"
DEFAULT_CONCURRENCY = 3
MAX_CONCURRENCY = 6
DEFAULT_ITEM_TIMEOUT_S = 10.0
MAX_DETAIL_FILES = 20
# 首诊会话采样(emergency.snapshot_capture)取的行数上限;采满上限时不知道漏了多少,等锁占比放弃计数。
# 中间件单次结果集上限 10000;会话多的库(200 出头就很常见)取 1000 行才能数全。running_sql 跟采同用此值。
SNAPSHOT_LIMIT = 1000
WINDOW_CUMULATIVE_NOTE = "（这是自统计重置以来的累计值，不对应所问时段，只作背景）"
NOW_CUMULATIVE_NOTE = "（这是自统计重置以来的累计值，不对应此刻，只作背景）"


@dataclass(frozen=True)
class TriageEvidence:
    """首诊包产出的单条带编号事实证据(E1, E2, ...)。"""
    id: str
    source: str
    category: str
    summary: str
    metric: str = ""
    value: Any = None
    baseline: Any = None
    contribution_pct: Optional[float] = None
    objects: Tuple[str, ...] = ()
    confirmed: bool = True
    kind: str = "measured"
    ts: str = ""
    waiter_pairs: Tuple[Dict[str, str], ...] = ()
    waiter_statements: Tuple[Dict[str, Any], ...] = ()
    # 构成((名目, 条数), …),如连接按状态的条数(conn_mix):只供首诊摘要核对量级,不进台账与明细
    breakdown: Tuple[Tuple[str, int], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            **({"waiter_pairs": list(self.waiter_pairs)} if self.waiter_pairs else {}),
            **({"waiter_statements": list(self.waiter_statements)} if self.waiter_statements else {}),
            "id": self.id,
            "source": self.source,
            "kind": self.kind,
            "category": self.category,
            "metric": self.metric,
            "value": self.value,
            "baseline": self.baseline,
            "contribution_pct": self.contribution_pct,
            "summary": self.summary,
            "objects": list(self.objects),
            "confirmed": self.confirmed,
            "ts": self.ts,
        }


@dataclass(frozen=True)
class TriagePack:
    """首诊包全量结构化交付物。"""
    pack_id: str
    instance_key: str
    env_summary: str
    eval_window: Dict[str, Any]
    started_at: float
    elapsed_s: float
    reliability: tl.ReliabilityInfo
    time_model: tmodel.TimeModelSummary
    sql_deltas: Tuple[tsql.SqlDeltaItem, ...] = ()
    lock_summary: LockChainSummary = field(default_factory=LockChainSummary)
    changes: Optional[tchanges.ChangesReport] = None
    kb_hits: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    evidence: Tuple[TriageEvidence, ...] = ()
    timeline: Tuple[tl.TimelineEvent, ...] = ()
    stop_decision: tbudget.StopDecision = field(default_factory=lambda: tbudget.evaluate_stop_rules())
    dispatch_plan: Optional[tdispatch.DispatchPlan] = None
    skipped_items: Tuple[str, ...] = ()
    stale_findings: Tuple[Dict[str, Any], ...] = ()
    detail_file: str = ""
    query_text: str = ""
    compound: tcompound.CompoundAssessment = field(default_factory=tcompound.CompoundAssessment)
    topics: Optional[frozenset] = None    # 现象画像主题(v1.7.0 巡检,switches.py);None = 开关照旧读原话

    @property
    def switches(self) -> tswitch.Switches:
        return tswitch.resolve(self.query_text, self.topics)

    @property
    def candidate_causes(self) -> List[Dict[str, Any]]:
        return candidate_causes(self.evidence, query_text=self.query_text, eval_window=self.eval_window,
                                topics=self.topics)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "instance_key": self.instance_key,
            "env_summary": self.env_summary,
            "eval_window": dict(self.eval_window),
            "started_at": round(self.started_at, 3),
            "elapsed_s": round(self.elapsed_s, 2),
            "reliability": self.reliability.to_dict(),
            "time_model": self.time_model.to_dict(),
            "sql_deltas": [s.to_dict() for s in self.sql_deltas],
            "lock_summary": self.lock_summary.to_dict(),
            "changes": self.changes.to_dict() if self.changes else None,
            "kb_hits": self.kb_hits,
            "evidence": [e.to_dict() for e in self.evidence],
            "candidate_causes": self.candidate_causes,
            "action_candidates": action_candidates(self),
            "timeline": [e.to_dict() for e in self.timeline],
            "stop_decision": self.stop_decision.to_dict(),
            "dispatch_plan": self.dispatch_plan.to_dict() if self.dispatch_plan else None,
            "compound": self.compound.to_dict(),
            "skipped_items": list(self.skipped_items),
            "stale_findings": list(self.stale_findings),
            "detail_file": self.detail_file,
            **({"topics": sorted(self.topics)} if self.topics is not None else {}),
        }


def triage_concurrency(env: Optional[Mapping[str, str]] = None) -> int:
    raw = str((os.environ if env is None else env).get(ENV_TRIAGE_CONCURRENCY, "")).strip()
    if not raw:
        return DEFAULT_CONCURRENCY
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_CONCURRENCY
    return max(1, min(val, MAX_CONCURRENCY))


def _persist_detail(instance_key: str, pack_id: str, payload: Dict[str, Any], detail_dir: Optional[pathlib.Path]) -> str:
    try:
        from .. import io_util
        base = detail_dir or (gconfig.state_dir() / "details" / "triage")
        path = base / ("%s-%s.json" % (pack_id, instance_key or "default"))
        io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2))
        files = sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[MAX_DETAIL_FILES:]:
            try:
                old.unlink()
            except OSError:
                pass
        return str(path)
    except OSError:
        return ""


def _add_cumulative_top(add, top: tsql.SqlDeltaItem, window: bool) -> None:
    """没有对比窗口时的累计榜第一(问 CPU 时按 CPU 时间排,其余按总耗时排)。
    累计榜是自统计重置以来的总量,与所问时段、与此刻都对不上,只留作背景,不作已证实的实测。"""
    note = WINDOW_CUMULATIVE_NOTE if window else NOW_CUMULATIVE_NOTE
    if top.cpu_ms is not None:
        summary = ("语句 %s 在榜内累计 CPU 时间 %.1f 秒，占榜内 CPU 时间 %.1f%%；累计耗时 %.1f 秒（其中数据 IO %.1f 秒），"
                   "执行 %d 次；没有对比窗口%s" % (top.sql_id, top.cpu_ms / 1000, top.delta_share_pct, top.cur_db_ms / 1000,
                                             (top.io_ms or 0.0) / 1000, top.cur_calls, note))
        metric, value = "sql_total_cpu_ms", top.cpu_ms
    else:
        summary = "语句 %s 在榜内累计耗时 %.1f ms，执行 %d 次，平均 %.1f ms；没有对比窗口%s" % (
            top.sql_id, top.cur_db_ms, top.cur_calls, top.cur_avg_ms, note)
        metric, value = "sql_total_ms", top.cur_db_ms
    add("triage.top_sql", "sql", summary, metric=metric, value=value, objects=(top.sql_id,), confirmed=False)


def _window_cpu_text(item: tsql.SqlDeltaItem) -> str:
    """问 CPU 时窗口对比按窗口内 CPU 排,摘要写出窗口内 CPU 与数据 IO。"""
    if item.cpu_ms is None:
        return ""
    io = "（数据 IO %.1f ms）" % item.io_ms if item.io_ms is not None else ""
    return "；故障窗口内 CPU %.1f ms%s" % (item.cpu_ms, io)


def _add_sql_and_change_evidence(add, tm: tmodel.TimeModelSummary, sqls: Sequence[tsql.SqlDeltaItem],
                                 chg: Optional[tchanges.ChangesReport], window: bool = False) -> None:
    biz_sqls = [s for s in sqls if not s.is_maintenance]
    for top in biz_sqls[:3]:
        if top.driver == "baseline_unobserved":
            add("triage.sql_window_current", "sql",
                "语句 %s 在故障窗执行 %d 次，累计 %.1f ms，平均 %.1f ms。可见基线缺少该对象的完整样本，无法比较。" %
                (top.sql_id, top.cur_calls, top.cur_db_ms, top.cur_avg_ms),
                metric="sql_window_total_ms", value=top.cur_db_ms,
                objects=(top.sql_id, *_extract_sql_objects(top.query_sample)))
            continue
        if top.delta_db_ms is None:
            _add_cumulative_top(add, top, window)
            break
        if top.delta_db_ms > 0:
            metric = {"calls_surge": "sql_calls_surge", "both": "sql_calls_surge",
                      "new_sql": "sql_new_load"}.get(top.driver) if tdispatch.sql_needs_check(top) else None
            add("triage.sql_delta", "sql", "语句 %s：故障窗口与基线的累计耗时 %.1f / %.1f ms，调用 %d / %d 次，单次 %.1f ms / %s；累计增加 %.1f ms，占榜内正增量 %.1f%%%s" %
                (top.sql_id, top.cur_db_ms, top.base_db_ms, top.cur_calls, top.base_calls, top.cur_avg_ms,
                 ("%.1f ms" % top.base_avg_ms) if top.base_calls else "无调用", top.delta_db_ms, top.delta_share_pct,
                 _window_cpu_text(top) + trecur.note(top)),
                metric=metric or "sql_window_total_ms", value=top.cur_db_ms, baseline=top.base_db_ms,
                contribution_pct=top.delta_share_pct, objects=(top.sql_id, *_extract_sql_objects(top.query_sample)))
    if chg and (chg.has_changes or any(src.startswith("change.") for src in chg.measured_sources)
                or any("change." in note for note in chg.skipped_items)):
        add("triage.changes", "change", "近 %d 小时：%s%s" % (chg.hours, chg.count_summary(), "，窗口内启动过实例" if chg.restarted_within_window else ""),
            metric="observed_changes", value=None, objects=tchanges.ddl_objects(chg))
    if tm.current_db_ms_per_s is not None and tm.baseline_db_ms_per_s is not None:
        add("triage.time_model", "time_model", "快照窗口数据库总耗时速率 %.2f 毫秒/秒，建档基线 %.2f 毫秒/秒" %
            (tm.current_db_ms_per_s, tm.baseline_db_ms_per_s), metric="db_ms_per_s", value=tm.current_db_ms_per_s, baseline=tm.baseline_db_ms_per_s)


def _build_evidence(
    tm: tmodel.TimeModelSummary, locks: LockChainSummary, sqls: Sequence[tsql.SqlDeltaItem],
    chg: Optional[tchanges.ChangesReport], sampled_at: str = "", env_profile=None,
    running: Sequence[Mapping[str, Any]] = (), replication: Sequence[Mapping[str, Any]] = (),
    running_plans: Sequence[Mapping[str, Any]] = (), cpu_sessions: Sequence[Mapping[str, Any]] = (),
    cpu_contrast: Sequence[Mapping[str, Any]] = (), window: bool = False, extra: Sequence[Mapping[str, Any]] = (),
    idle_txn: bool = False,
) -> Tuple[TriageEvidence, ...]:
    items: List[TriageEvidence] = []
    add = lambda source, category, summary, **kw: items.append(
        TriageEvidence(id="E%d" % (len(items) + 1), source=source, category=category, summary=summary, ts=kw.pop("ts", sampled_at), **kw)
    )
    tmodel.add_evidence(add, tm)
    for root in locks.root_sessions:
        add("triage.lock_chain", "lock", **lock_evidence_fields(root))
    if locks.has_cycle:
        add("triage.lock_chain", "lock", "阻塞链检测到环形等待(死锁环),涉及 %d 条阻塞边" % locks.edge_count,
            metric="lock_cycle", value=locks.edge_count, objects=("deadlock",))
    if locks.root_sessions:
        tmodel.add_lock_timeout(add, env_profile, include_statement_timeout=True)
    elif any(not s.is_maintenance for s in sqls):
        tmodel.add_statement_timeout(add, env_profile)
    _add_sql_and_change_evidence(add, tm, sqls, chg, window=window)
    # 排在已有证据之后:没有长语句的现场,原有证据编号不变。
    for fields in running:   # 按会话内存认的长语句(running_mem)自带来源与类别
        if "source" in fields:
            add(**fields)
        else:
            add(trunning.SOURCE, "sql", **fields)
    for fields in (*running_plans, *replication, *cpu_sessions, *cpu_contrast, *extra):
        add(**fields)
    # 空闲事务超时、会话超时(v1.7.2 rc9):有锁链根会话、或任何来源出现事务中空闲的会话时记;排在最后,原有证据编号不变
    if locks.root_sessions or idle_txn:
        tmodel.add_session_timeouts(add, env_profile)
    return tuple(items)


def _sample_sessions(runner, deadline, skipped):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    sample, errors = _run_triage_tasks(
        {"snapshot": lambda: safe_run(runner, "emergency.snapshot_capture", {"limit": SNAPSHOT_LIMIT})},
        workers=1, timeout_s=remaining)
    skipped.extend(errors)
    result = sample.get("snapshot")
    if not result or not result.ok:
        if result:
            skipped.extend(format_unavailable([result]))
        return None
    return result.rows


def _realtime_lock_model(locks, tm, sessions):
    active, waiting = tmodel.snapshot_lock_counts(sessions, SNAPSHOT_LIMIT)
    share = None
    matched_root = ""
    if active and len(locks.root_sessions) == 1:
        root_id = str(locks.root_sessions[0]["sessionid"])
        _, matching = tmodel.snapshot_lock_counts(sessions, SNAPSHOT_LIMIT, root=root_id)
        if matching is not None and matching != waiting:
            # 会话快照与锁链查询相隔一两秒,轮流互等时方向可能正好相反:只有这一条锁链时,快照里等在链上任一参与方
            # 身上的会话都属于这条链(各参与方当一次终点,终点互不重叠);多条锁链时不走这里,不跨链归并。
            # 只在扩展后对上总数(确认是同一条链、根挂得上)时才用;对不上时占比照旧只数根,与改前一致。
            extended = matching + sum(tmodel.snapshot_lock_counts(sessions, SNAPSHOT_LIMIT, root=sid)[1] or 0
                                      for sid in sorted(_chain_members(locks.root_sessions[0]) - {root_id}))
            matching = extended if extended == waiting else matching
        share = 100 * matching / active if matching is not None else None
        if matching and matching == waiting:
            matched_root = root_id
    io_waiting = (sum(1 for r in sessions if str(r.get("client_connection")) == "1" and r.get("state") == "active"
                      and trunning.wait_class(r) == "io") if active is not None else None)
    tm = tmodel.derive_realtime_time_model(tm, lock_edge_count=locks.edge_count, root_count=len(locks.root_sessions),
        has_cycle=locks.has_cycle, total_waiters=waiting, active_sessions=active, io_waiting=io_waiting)
    return replace(tm, realtime_lock_root=matched_root), share


def _chain_members(root: Mapping[str, Any]) -> set:
    """唯一一条锁链的参与方:根,加上链上每条等待边的两端(waiter_statements 记了整条链的每条边)。"""
    members = {str(root["sessionid"])}
    for edge in root.get("waiter_statements") or ():
        members.update(str(edge[k]) for k in ("sessionid", "holder_sessionid") if edge.get(k))
    return members


def _baseline_db_rate(env_profile: Any) -> Optional[float]:
    ml = getattr(env_profile, "monitor_layer", None)
    baselines = getattr(ml, "baselines", None) if ml is not None else None
    metrics = baselines.get("metrics") if isinstance(baselines, Mapping) else None
    entry = metrics.get("db_time_ms_per_s") if isinstance(metrics, Mapping) else None
    if isinstance(entry, Mapping):
        for k in ("p90", "p50"):
            if entry.get(k) is not None:
                try:
                    return float(entry[k])
                except (TypeError, ValueError):
                    pass
    return None


def _collect_lock_risk(runner, root, deadline, eid, skipped):
    """在首诊总时限内复核仍阻塞业务的同一会话，风险采样不作根因证据。"""
    script = "diag.xact_rollback_risk"
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not str(root["pid"]).isdigit():
        return ()
    results, errors = _run_triage_tasks(
        {script: lambda: safe_run(runner, script, {"pid": int(root["pid"])})},
        workers=1, timeout_s=remaining)
    skipped.extend(errors)
    result = results.get(script)
    if result is None or not result.ok:
        if result is not None:
            skipped.extend(format_unavailable([result]))
        return ()
    matched = [r for r in result.rows if str(r.get("pid")) == root["pid"] and str(r.get("sessionid")) == root["sessionid"]]
    if len(matched) != 1:
        return ()
    row = matched[0]
    if any(root[k] and root[k] != row.get(v) for k, v in (("state", "state"), ("app_name", "app_name"))):
        return ()
    try:
        held, written, waiting, age = (int(row[k]) for k in ("held_locks", "write_locks", "direct_waiters", "xact_sec"))
    except (KeyError, ValueError, TypeError, OverflowError):
        return ()
    if not (0 <= written <= held and waiting > 0 and age + 1 >= (root["xact_age_s"] or 0)):
        return ()
    card = action_risk.assess_terminate_session(row)
    fields = ("pid", "sessionid", "usename", "app_name", "state", "xact_sec", "held_locks", "write_locks", "direct_waiters", "used_mem_mb")
    return (TriageEvidence(
        id=eid, source="confirm.xact_rollback_risk", category="risk", metric="rollback_observation",
        objects=("pid=" + root["pid"],), value={k: row[k] for k in fields if row.get(k) not in (None, "")},
        ts=obs_clock.observed_ts(),
        summary="会话 pid=%s 的风险采样。%s。%s，直接等待会话 %s 个。%s" %
                (root["pid"], card.rollback_cost, card.lock_level, waiting,
                 "强制断开属高风险，须同行复核。" if card.peer_review_required else ""),
    ),)


def _run_triage_tasks(
    tasks: Mapping[str, Callable[[], Any]],
    *,
    workers: int,
    timeout_s: float,
) -> Tuple[Dict[str, Any], List[str]]:
    from .. import io_util
    skipped: List[str] = []

    def _on_err(name: str, exc: Exception) -> Any:
        skipped.append("%s:执行异常(%s)" % (name, str(exc)[:120]))
        return None

    def _on_to(name: str, budget: float) -> Any:
        skipped.append("%s:超时(>%.0fs)" % (name, budget))
        return None

    raw_out, _timed = io_util.run_daemon_tasks(
        tasks,
        max_workers=max(1, min(int(workers), max(1, len(tasks)))),
        timeout_s=timeout_s,
        on_error=_on_err,
        on_timeout=_on_to,
    )
    return {k: v for k, v in raw_out.items() if v is not None}, skipped


def _build_triage_tasks(
    runner: Any,
    *,
    query_text: str = "",
    begin_snap: Optional[int],
    end_snap: Optional[int],
    base_begin_snap: Optional[int],
    base_end_snap: Optional[int],
    begin_time: str,
    end_time: str,
    memory: bool = False,
    standby: bool = False,
    switches: Optional[tswitch.Switches] = None,
) -> Tuple[Dict[str, Callable[[], Any]], bool]:
    sw = switches if switches is not None else tswitch.from_text(query_text)
    has_snap = begin_snap is not None and end_snap is not None and int(begin_snap) < int(end_snap)
    tasks: Dict[str, Callable[[], Any]] = {
        "lockwait.chain": lambda: safe_run(runner, "lockwait.chain"),
        "lockwait.pairs": lambda: safe_run(runner, "lockwait.pairs", {"limit": 20}),
        "health.long_xact": lambda: safe_run(runner, "health.long_xact", {"limit": 20}),
        "topsql.top_sql": lambda: safe_run(runner, "topsql.top_sql", {"order": "total_elapse_time DESC", "limit": 15}),
        "env.fingerprint": lambda: safe_run(runner, "env.fingerprint"),
        "change.recent_ddl": lambda: safe_run(runner, "change.recent_ddl", {"hours": 24, "limit": 30}),
        "change.recent_stats": lambda: safe_run(runner, "change.recent_stats", {"hours": 24, "limit": 30}),
    }
    if sw.cpu:
        tasks[tcpu.TASK] = tcpu.task(runner)
        if not has_snap and not begin_time:    # 问此刻 CPU:最近两个快照区间的解析 / 计划耗时占比(v1.6.2)
            tasks[tparse.SOURCE] = lambda: tparse.observe(runner)
    # 写入阻塞与连接耗尽都可能表现为请求卡住，同次首诊保留两类证据供回放。
    blocked_write = (not begin_time and not has_snap and
                     re.search(r"(?:写入|插入|更新|删除|提交|update|insert|delete).{0,16}(?:卡住|阻塞|等锁|卡死)",
                               query_text or "", re.I))
    if sw.conn or blocked_write:
        tasks[tconn.SCRIPT] = tconn.task(runner)
    if not has_snap and not begin_time and sw.stats:   # 问此刻变慢 / 计划 / 上线后:统计严重失真的大表
        tasks[tstats.SCRIPT] = tstats.task(runner)
    if has_snap:
        tasks["change.config_diff"] = lambda: safe_run(
            runner, "change.config_diff", {"begin_snap": int(begin_snap), "end_snap": int(end_snap)},
        )
        tasks["waitevent.instance_time"] = lambda: safe_run(runner, "waitevent.instance_time", {"b": int(begin_snap), "e": int(end_snap)})
        tasks["waitevent.events"] = lambda: safe_run(runner, "waitevent.events", {"b": int(begin_snap), "e": int(end_snap), "top": 15})
        tasks["env.wdr_load_series"] = lambda: safe_run(runner, "env.wdr_load_series", {"begin_snap": int(begin_snap), "end_snap": int(end_snap)})
        if base_begin_snap is not None and base_end_snap is not None and int(base_begin_snap) < int(base_end_snap):
            tasks["diag.sql_baseline_compare"] = lambda: safe_run(
                runner, "diag.sql_baseline_compare",
                {"cur_b": int(begin_snap), "cur_e": int(end_snap),
                 "base_b": int(base_begin_snap), "base_e": int(base_end_snap), "limit": 15},
            )
            # 主瓶颈按相对基线的增量判、IO 事件两段的次数与单次耗时(wait_event_delta)
            tasks.update(twed.tasks(runner, (int(begin_snap), int(end_snap)), (int(base_begin_snap), int(base_end_snap))))
    if begin_time and end_time and "diag.sql_baseline_compare" not in tasks:
        tasks.update(twsql.tasks(runner, begin_time, end_time))   # 凑不出对比快照对:按语句的分钟级活跃会话
    if begin_time and end_time:
        if sw.lock:
            begin, end = (str(v) + ":00" if len(str(v)) == 16 else str(v) for v in (begin_time, end_time))
            tasks["historical_locks"] = lambda: histchain.collect(runner, begin, end)
        tasks.update({} if has_snap else assessment.history_tasks(runner, standby=standby))
        tasks["diag.sql_plan_drift"] = lambda: safe_run(
            runner, "diag.sql_plan_drift", {"begin_time": begin_time, "end_time": end_time, "limit": 15},
        )
        probes = twin.tasks(runner, begin_time, end_time, memory=memory, query=query_text)
        # 有明确历史问题时优先取该项，避免首诊并发额度都被当前值占用。
        history = probes.pop(twin.hist_xact.SCRIPT, None)
        if history:
            tasks = {twin.hist_xact.SCRIPT: history, **tasks}
        tasks.update(probes)
    return tasks, has_snap


def _initial_queries(tasks, workers, timeout_s, query_text, env_profile, kb_dir):
    text = (query_text or "").strip()
    if text and (kb_dir is None or pathlib.Path(kb_dir).is_dir()):
        context = (kbenv.EnvQueryContext.from_env_profile(env_profile) if env_profile is not None
                   else kbenv.EnvQueryContext())
        tasks["_kb_initial"] = lambda: kbquery.search_with_env(
            text, context, kb_dir=kb_dir, purpose="triage", free_text=True,
        )
    return _run_triage_tasks(tasks, workers=workers, timeout_s=timeout_s)


def _change_report_and_stale(raw, skipped, db_timezone):
    change_keys = ("env.fingerprint", "change.recent_ddl", "change.recent_stats", "change.config_diff")
    changes = {key: raw[key] for key in change_keys if isinstance(raw.get(key), SafeResult)}
    report = tchanges.build_changes_report(changes, hours=24, db_timezone=db_timezone) if changes else None
    others = [value for key, value in raw.items() if key not in change_keys and isinstance(value, SafeResult)]
    skipped.extend(format_unavailable(others))
    stale = [finding.to_dict() for finding in collect_stale_findings(others)]
    if report is not None:
        skipped.extend(report.skipped_items)
        stale.extend(report.stale_findings)
    return report, tuple(stale)


def _enrich_kb(initial, features, query_text, env_profile, kb_dir, deadline, skipped, kb_terms=None):
    result = initial
    if (any(features.values()) or result is None) and (kb_dir is None or pathlib.Path(kb_dir).is_dir()):
        context = (kbenv.EnvQueryContext.from_env_profile(env_profile, **features) if env_profile is not None
                   else kbenv.EnvQueryContext(**features))
        text = tkb.kb_text(query_text, features, kb_terms)
        enriched, errors = _run_triage_tasks(
            {"kb": lambda: kbquery.search_with_env(text, context, kb_dir=kb_dir, purpose="triage", free_text=True)},
            workers=1, timeout_s=max(0.0, deadline - time.monotonic()),
        )
        result = enriched.get("kb", result)
        skipped.extend(errors)
    if isinstance(result, kbquery.QueryResult):
        return _kb_hits_from_result(result, kb_dir)
    return {key: [] for key in ("precedents", "rules", "runbooks", "defects", "docs")}


def _param(env_profile, name):
    params = getattr(env_profile, "param_layer", None)
    return str(params.get(name) or "") if params is not None else ""


def _cpu_exclude(series):
    """按 CPU 归属数会话时不计入的:拼常量的那一拨(已单列候选);在过程调用里等自治事务返回的候选调用方
    (没有等待事件但不在吃 CPU,v1.7.3,见 autonomous.py)。"""
    checks = [f for f in (tmix.cohort_filter(series), tauto.caller_filter(series)) if f is not None]
    if not checks:
        return None
    return lambda row: any(f(row) for f in checks)


def _session_mix(runner, raw, rows, series, env_profile, deadline, skipped):
    """此刻会话 / 连接的构成(v1.6.2)。有一拨停在提交上等同步备、复制分段又还没取时,补取一次 health.replication 作佐证。"""
    found = [*tmix.observe(series, _param(env_profile, "synchronous_commit")),
             *tconn.observe(rows(tconn.SCRIPT), _param(env_profile, "max_connections")),
             *tstats.evidence(rows(tstats.SCRIPT))]
    parsed = raw.get(tparse.SOURCE)
    if isinstance(parsed, tuple):
        found.extend(parsed)
    found.extend(tauto.evidence(series[0] if series else ()))   # 自治事务会话与候选调用方(v1.7.3),排在最后
    if (any(f["source"] == tmix.COMMIT_SOURCE for f in found) and not rows(trepl.PRIMARY_SCRIPT)
            and deadline - time.monotonic() > 1.0):
        lag = safe_run(runner, trepl.PRIMARY_SCRIPT)
        if lag.ok:
            found.extend(trepl.lag_evidence(lag.rows))
        else:
            skipped.extend(format_unavailable([lag]))
    return tuple(found)


def _collect_observations(runner, request, raw, skipped, env_profile, kb_dir, deadline, window_seconds):
    def rows(key):
        result = raw.get(key)
        return result.rows if isinstance(result, SafeResult) and result.ok else ()

    db_tz = str(getattr(getattr(env_profile, "version_layer", None), "db_timezone", "") or "")
    sw = request.switches
    raw = assessment.drop_standby_coverage(raw)     # 调了才知道是备库:观测覆盖度的报错不算降级
    changes, stale = _change_report_and_stale(raw, skipped, db_tz)
    chain, pairs = rows("lockwait.chain"), rows("lockwait.pairs")
    sessions = _sample_sessions(runner, deadline, skipped) if not request.has_snap and not request.begin_time else None
    locks = analyze_lock_chain(chain, rows("health.long_xact"), pairs, sessions or ())
    snapshots = rows("env.wdr_load_series")
    model = tmodel.analyze_time_model(
        rows("waitevent.instance_time"), rows("waitevent.events"), snapshots,
        window_seconds=window_seconds, baseline_db_ms_per_s=_baseline_db_rate(env_profile),
    )
    window_base = twed.observe(raw)     # 窗口模式有基线:主瓶颈按相对基线的增量判(wait_event_delta)
    skipped.extend(window_base.unavailable if window_base is not None else ())
    model = twed.rebase(model, window_base, rows("waitevent.instance_time"), rows("waitevent.events"))
    root_share = None
    running = ()
    series = ()
    if sessions is not None:
        model, root_share = _realtime_lock_model(locks, model, sessions)
        # 只在问此刻现象、且没点名别的资源时跟采,其余问题不多调中间件。
        current = request.current()
        io_question = sw.io and current
        resample = lambda: _sample_sessions(runner, deadline, skipped)  # noqa: E731
        if io_question:   # 动态内存冲高时长语句按所在会话占的内存认(running_mem),否则照旧按读盘认
            mem_facts, mem_notes = trmem.observe(runner, sessions, deadline=deadline)
            skipped.extend(mem_notes)
            running = mem_facts if mem_facts is not None else trunning.observe(sessions, resample, deadline=deadline)
        if sw.cpu and current:   # 问 CPU:此刻在 CPU 上的会话归属(cpu_rank)
            series = [sessions] if io_question else tcpu.sample_series(sessions, resample, deadline=deadline)
        elif sw.slow and current:   # 「变慢」:只用首轮那次采样,不为它补采(v1.6.2)
            series = [sessions]
    cpu_sessions = tcpu.session_evidence(series, exclude=_cpu_exclude(series),
                                         skipped_label=(tcpu.SKIPPED_CALLERS if tauto.caller_filter(series)
                                                        else tcpu.SKIPPED_COHORT))
    mix = _session_mix(runner, raw, rows, series or ([sessions] if sessions is not None else []), env_profile,
                       deadline, skipped)
    statements = [f for f in running if f.get("objects")]     # 动态内存那条上下文没有会话,不取计划
    plans = (truntime.runtime_plans(runner, statements, deadline=deadline, skipped=skipped,
                                    work_mem=_param(env_profile, "work_mem")) if statements else ())
    running, plans = truntime.with_scanned_tables(running, plans)   # 语句截在 FROM 之前时按计划补上它读的表
    replication = trepl.observe(runner, raw, deadline=deadline, skipped=skipped, sessions=sessions)
    cpu_rows = tcpu.complete(rows(tcpu.TASK))      # 问 CPU 时按 CPU 时间排的累计榜
    sqls = tsql.analyze_sql_deltas(
        rows("diag.sql_baseline_compare"), rows("diag.sql_plan_drift"), cpu_rows or rows("topsql.top_sql"),
        by_cpu=sw.cpu,    # 没有窗口对比时:问 CPU / 画像开了 CPU 一路,按 CPU 时间排的累计榜
        # 窗口对比是增量清单:按增量排;只有这次问的就是 CPU 才按窗口内 CPU 排(画像全开时 CPU 只是顺带采)
        window_by_cpu=tswitch.cpu_asked(request.topics, sw),
    )
    features = _extract_triage_kb_features(model, locks, sqls, changes)
    kb_hits = _enrich_kb(raw.get("_kb_initial"), features, request.query_text, env_profile, kb_dir, deadline, skipped,
                         kb_terms=request.kb_terms if request.inspection else None)
    model, reliability = assessment.assess_reliability(request, model, changes, env_profile, db_tz)
    return assessment.Observations(
        time_model=model, locks=locks, sqls=sqls, changes=changes, reliability=reliability,
        kb_hits=kb_hits, root_share=root_share, snapshots=snapshots, skipped=skipped, stale_findings=stale,
        history_gap=assessment.history_gap(raw, request) if not rows("diag.sql_plan_drift") else "",
        lock_history_gap=assessment.lock_history_gap(raw, request),
        historical_locks=tuple(history.evidence(raw.get("historical_locks"))),
        running_sql=running,
        running_plans=plans,
        replication=replication,
        cpu_sessions=cpu_sessions,
        cpu_contrast=(tcpu.contrast(rows("topsql.top_sql"), tcpu.leader(cpu_sessions, cpu_rows), series)
                      if sw.cpu else ()),     # 对照只给问 CPU 的(「变慢」不需要)
        window_facts=twin.facts_of(raw),
        session_mix=mix,
        wait_delta=twed.evidence(window_base, model),
        standby_cancel=tcancel.observe(raw, trepl.role(env_profile)),
        idle_txn=tidle.seen((*(sessions or ()), *rows("health.long_xact"), *locks.root_sessions), mix),
        live_queries_ok=all(isinstance(raw.get(key), SafeResult) and raw[key].ok
                            for key in ("lockwait.chain", "topsql.top_sql")),
    )


def _with_stats_reset(evidence, changes):
    """统计重置时刻那一条(v1.7.2 rc9,见 tchanges.reset_fields)排在全部证据之后:原有编号不变,不参与候选、调度与复合档判断。"""
    fields = tchanges.reset_fields(changes)
    if not fields:
        return evidence
    return (*evidence, TriageEvidence("E%d" % (len(evidence) + 1), **fields))


def _finish_triage(runner, request, obs, *, instance_key, env_summary, env_profile, detail_dir,
                   started_wall, started_mono, timeout_s, env):
    observed_at = "" if request.has_snap or request.begin_time else obs_clock.observed_ts(env_profile)
    evidence = _build_evidence(obs.time_model, obs.locks, obs.sqls, obs.changes, observed_at, env_profile,
                               running=obs.running_sql, replication=obs.replication, running_plans=obs.running_plans,
                               cpu_sessions=obs.cpu_sessions, cpu_contrast=obs.cpu_contrast,
                               window=request.eval_window()["mode"] == "window",
                               extra=(*obs.session_mix, *obs.wait_delta, *obs.standby_cancel), idle_txn=obs.idle_txn)
    if obs.historical_locks:
        evidence = (*evidence, *(TriageEvidence(f"E{i}", history.SOURCE, "lock", **fields)
                                 for i, fields in enumerate(obs.historical_locks, len(evidence) + 1)))
    elif obs.history_gap:
        evidence = (TriageEvidence("E1", "triage.history_coverage", "environment", obs.history_gap),)
    if obs.lock_history_gap and not obs.historical_locks:
        # 简短的未确证提交只展示前几条实测，所问锁链的覆盖边界优先，已有证据编号照旧。
        coverage = TriageEvidence("E%d" % (len(evidence) + 1), "triage.lock_history_coverage",
                                  "environment", obs.lock_history_gap)
        evidence = (coverage, *evidence)
    # 所问时段那几分钟留下的实测(活跃会话、快照对计数、峰值),排在已有证据之后,原有编号不变
    evidence = (*evidence, *(TriageEvidence("E%d" % i, fact.source, fact.category, **fact.fields())
                             for i, fact in enumerate(obs.window_facts, len(evidence) + 1)))
    events = assessment.timeline_events(obs, evidence)
    eval_window = request.eval_window()
    elapsed_s = time.monotonic() - started_mono
    past = request.past()
    roots, stop, plan = assessment.plan_next(
        request, obs, evidence, eval_window, past=past, elapsed_s=elapsed_s, started_at=started_wall, env=env,
    )
    if (not past and eval_window["mode"] == "now" and len(obs.locks.root_sessions) == 1
            and not obs.locks.has_cycle):
        root = obs.locks.root_sessions[0]
        # 根会话是自动清理:没有业务事务可回滚,不采回滚风险,改补采此刻的清理状态(不论是否分派锁分支,见 vacuum_root)
        cleanup = tvacuum.root_kind(root)
        dispatched = plan.mode == "fanout" and any(b.id == "B_LOCK" for b in plan.branches)
        if (cleanup or dispatched) and any(cause["primary_object"] == "pid=" + root["pid"] for cause in roots):
            deadline = started_mono + min(timeout_s, tbudget.TRIAGE_BUDGET_S, stop.budget.render_deadline_s)
            collect = tvacuum.collect_state if cleanup else _collect_lock_risk
            evidence += collect(runner, root, deadline, "E%d" % (len(evidence) + 1), obs.skipped)
            elapsed_s = time.monotonic() - started_mono
    # 分析类首轮发现不止一条独立线索时自动延长到复合档(300s / 260s 截止),调度计划的截止线同步改
    compound = tcompound.assess_compound(query_text=request.query_text, candidates=roots, evidence=evidence,
                                         plan=plan, stop=stop, inspection=request.inspection)
    evidence = _with_stats_reset(evidence, obs.changes)
    pack_id = obs_clock.file_stamp(env_profile) + "-" + uuid.uuid4().hex[:12]     # 与采集时刻同一钟(库钟点)
    pack = TriagePack(
        pack_id=pack_id, instance_key=instance_key, env_summary=env_summary, eval_window=eval_window,
        started_at=started_wall, elapsed_s=elapsed_s, reliability=obs.reliability, time_model=obs.time_model,
        sql_deltas=obs.sqls, lock_summary=obs.locks, changes=obs.changes, kb_hits=obs.kb_hits, evidence=evidence,
        timeline=tl.build_timeline(events), stop_decision=stop, dispatch_plan=tcompound.extend_plan(plan, compound),
        skipped_items=tuple(dict.fromkeys(obs.skipped)), stale_findings=obs.stale_findings,
        query_text=request.query_text, compound=compound, topics=request.topics,
    )
    detail_file = _persist_detail(instance_key, pack_id, pack.to_dict(), detail_dir)
    return replace(pack, detail_file=detail_file)


def _profile_parts(profile: Any) -> Tuple[Optional[frozenset], Tuple[str, ...], frozenset]:
    """现象画像拆成首诊用的三样:主题、知识库特征词、健康发现指向的复核方向(dispatch.HEALTH_FOCUS_*)。
    None(runtime)给 (None, (), 空集):开关照旧读原话。L0/L1 全开档不论 topics 写了什么,一律全开。"""
    if profile is None:
        return None, (), frozenset()
    topics = tswitch.ALL_TOPICS if profile.all_on else frozenset(profile.topics)
    return topics, tuple(profile.kb_terms), frozenset(getattr(profile, "health_focus", ()) or ())


def collect_triage(
    runner: Any,
    *,
    query_text: str = "",
    intent: str = "diagnose",
    tier: str = tbudget.TIER_STANDARD,
    env_profile: Any = None,
    session_handle: str = "",
    instance_key: str = "",
    kb_dir: Optional[pathlib.Path] = None,
    begin_snap: Optional[int] = None,
    end_snap: Optional[int] = None,
    base_begin_snap: Optional[int] = None,
    base_end_snap: Optional[int] = None,
    begin_time: str = "",
    end_time: str = "",
    window_seconds: float = 0.0,
    wdr_requested: bool = False,
    memory_pressure: bool = False,
    detail_dir: Optional[pathlib.Path] = None,
    timeout_s: float = DEFAULT_ITEM_TIMEOUT_S,
    env: Optional[Mapping[str, str]] = None,
    profile: Optional["Profile"] = None,
) -> TriagePack:
    """执行首诊包并发采集:缓存环境档案 + 并行本地 KB 检索 + 4 块数据库快查 + 调度计划。

    profile 是巡检的现象画像(common/inspect/profile.Profile,v1.7.0):给了就按画像开各路采集;
    None(runtime)时与 1.6.2 一致,各路开关读原话。"""
    started_wall, started_mono = time.time(), time.monotonic()
    topics, kb_terms, focus = _profile_parts(profile)
    sw = tswitch.resolve(query_text, topics)
    workers = triage_concurrency(env)
    inst_key = str(instance_key or getattr(env_profile, "instance_key", "") or session_handle or "default")
    env_summary = getattr(env_profile, "summary_line", "")
    if not env_summary and getattr(getattr(env_profile, "version_layer", None), "patch", ""):
        env_summary = build_summary_line(env_profile.version_layer, env_profile.config_layer, env_profile.monitor_layer)
    env_summary = str(env_summary or "未建档实例")
    begin_time, end_time = twinsnap.full_time(begin_time), twinsnap.full_time(end_time)   # 只到分钟的补成带秒
    snap_plan = None
    if begin_time and end_time and begin_snap is None and end_snap is None:
        # 只给时间段:换成包住它的快照对,原有的 WDR 任务照常跑;宽窗口不拿摊薄的速率判正常(winsnap)
        snap_plan = twinsnap.resolve(runner, begin_time, end_time)
        if snap_plan is not None and snap_plan.has_pair:
            begin_snap, end_snap, window_seconds = snap_plan.begin_snap, snap_plan.end_snap, snap_plan.window_seconds
            if base_begin_snap is None and base_end_snap is None:
                base_begin_snap, base_end_snap = snap_plan.base_begin_snap, snap_plan.base_end_snap
    tasks, has_snap = _build_triage_tasks(
        runner, query_text=query_text, begin_snap=begin_snap, end_snap=end_snap, base_begin_snap=base_begin_snap,
        base_end_snap=base_end_snap, begin_time=begin_time, end_time=end_time,
        memory=memory_pressure or sw.memory, standby=assessment.known_standby(env_profile), switches=sw,
    )
    request = assessment.TriageRequest(
        query_text=query_text, intent=intent, tier=tier, session_handle=session_handle,
        wdr_requested=wdr_requested, memory_pressure=memory_pressure, begin_snap=begin_snap, end_snap=end_snap,
        begin_time=begin_time, end_time=end_time, has_snap=has_snap, topics=topics, kb_terms=kb_terms,
        health_focus=focus,
    )
    if request.eval_window()["mode"] == "now" and not request.past():
        tasks.update(trepl.tasks(runner, query_text, env_profile, asked=sw.replication))
    tasks.update(tcancel.tasks(runner, query_text))   # 认出备库查询被恢复冲突取消时读一次参数,并进首轮,不另占时限
    kb_text = query_text if topics is None else " ".join(dict.fromkeys(w for w in (query_text.strip(), *kb_terms) if w))
    raw, skipped = _initial_queries(tasks, workers, timeout_s, kb_text, env_profile, kb_dir)
    obs = _collect_observations(
        runner, request, raw, skipped, env_profile, kb_dir, deadline=started_mono + timeout_s,
        window_seconds=window_seconds,
    )
    if snap_plan is not None:   # 实际评估的快照区间排在时段实测最前,已有证据编号不变
        obs = replace(obs, window_facts=(*twinsnap.facts(snap_plan), *obs.window_facts))
        # 判成新增的语句与前一天同时段核对:每天定时跑的不算新增(recurring)
        sqls, notes = trecur.observe(runner, obs.sqls, snap_plan.prior, deadline=started_mono + timeout_s)
        obs = replace(obs, sqls=sqls, skipped=[*obs.skipped, *notes])
    if not any(s.delta_db_ms is not None for s in obs.sqls):
        # 时段凑不出对比快照对:活跃会话涨得最多的语句换了计划又单次变慢时记实测、作 B_SQL 线索(window_sql)
        facts, notes = twsql.follow(runner, raw, begin_time, end_time, deadline=time.monotonic() + twsql.FOLLOW_S)
        obs = replace(obs, window_facts=(*obs.window_facts, *facts), skipped=[*obs.skipped, *notes])
    # 整点快照判不出拐点时,用分钟级活跃会话补(winsnap.refine_onset;判得出时原样返回)
    obs = replace(obs, time_model=twinsnap.refine_onset(obs.time_model, obs.window_facts))
    return _finish_triage(
        runner, request, obs, instance_key=inst_key, env_summary=env_summary, env_profile=env_profile,
        detail_dir=detail_dir, started_wall=started_wall, started_mono=started_mono, timeout_s=timeout_s, env=env,
    )
