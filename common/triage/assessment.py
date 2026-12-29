"""结合首诊观测与所问时段，判断数据可靠性、停止条件和后续分支。"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import histchain, timeline as tl
from ..grmp.safe_call import SafeResult, safe_run
from . import budget, dispatch, history, reltime
from . import replication
from . import potential as tpotential
from . import quiet_scope as tquiet
from . import switches as tswitch
from . import window_sql
from .candidates import asked_past, candidate_causes, fact_question
from .changes import ChangesReport
from .sql_delta import SqlDeltaItem
from .time_model import TimeModelSummary

if TYPE_CHECKING:
    from .pack import LockChainSummary


@dataclass(frozen=True)
class TriageRequest:
    query_text: str
    intent: str
    tier: str
    session_handle: str
    wdr_requested: bool
    memory_pressure: bool
    begin_snap: Optional[int]
    end_snap: Optional[int]
    begin_time: str
    end_time: str
    has_snap: bool
    # 以下三项来自巡检的现象画像(v1.7.0,pack._profile_parts);topics 为 None = runtime,行为与 1.6.2 一致
    topics: Optional[frozenset] = None
    kb_terms: Tuple[str, ...] = ()
    health_focus: frozenset = frozenset()

    @property
    def inspection(self) -> bool:
        return self.topics is not None

    @property
    def switches(self) -> tswitch.Switches:
        return tswitch.resolve(self.query_text, self.topics)

    def past(self) -> bool:
        """问的是不是过去的事(candidates.asked_past:runtime 读原话;有画像而没有原话时不算)。"""
        return asked_past(self.query_text, self.topics)

    def current(self) -> bool:
        """问的是此刻的现象、可以为它跟采会话。巡检不按「搜索类短问题」挡(巡检总是分析类)。"""
        if self.past():
            return False
        return self.inspection or not fact_question(self.query_text)

    def eval_window(self):
        return {
            "begin": self.begin_time or (str(self.begin_snap) if self.has_snap else "now"),
            "end": self.end_time or (str(self.end_snap) if self.has_snap else "now"),
            "mode": "window" if self.has_snap or (self.begin_time and self.end_time) else "now",
        }

    def lock_window(self, snapshots):
        times = {str(row.get("snapshot_id")): row.get("end_ts") or row.get("start_ts") or ""
                 for row in snapshots}
        return (self.begin_time or times.get(str(self.begin_snap), ""),
                self.end_time or times.get(str(self.end_snap), ""))


@dataclass(frozen=True)
class Observations:
    time_model: TimeModelSummary
    locks: LockChainSummary
    sqls: Tuple[SqlDeltaItem, ...]
    changes: Optional[ChangesReport]
    reliability: tl.ReliabilityInfo
    kb_hits: Dict[str, List[Dict[str, Any]]]
    root_share: Optional[float]
    snapshots: Sequence[Mapping[str, Any]]
    live_queries_ok: bool
    skipped: List[str]
    stale_findings: Tuple[Dict[str, Any], ...]
    history_gap: str = ""
    lock_history_gap: str = ""
    historical_locks: tuple = ()
    running_sql: tuple = ()     # 此刻仍在执行、以磁盘读写为主的长语句(running_sql.observe 的结果)
    running_plans: tuple = ()   # 上述长语句此刻的运行态计划与索引目录(runtime_plan.runtime_plans)
    replication: tuple = ()     # 复制一路:备库回放落后、主库各备库落后分段与日志来源(replication.observe)
    cpu_sessions: tuple = ()    # 问 CPU 时:此刻在 CPU 上的会话集中在哪条语句(cpu_rank.session_evidence)
    cpu_contrast: tuple = ()    # 问 CPU 时:总耗时榜第一却主要耗在数据 IO 的语句(cpu_rank.contrast)
    window_facts: tuple = ()    # 所问时段那几分钟留下的实测(winprobe.Fact:活跃会话、快照对计数、峰值)
    session_mix: tuple = ()     # 此刻会话 / 连接的构成(session_mix、conn_mix,v1.6.2):等待分布、提交等同步备、拼常量、空闲连接大户
    wait_delta: tuple = ()      # 窗口模式有基线时:IO 类等待事件两段的次数与单次耗时(wait_event_delta.evidence)
    standby_cancel: tuple = ()  # 备库查询被恢复冲突取消时:相关参数此刻的取值(standby_cancel.observe,v1.7.2)
    idle_txn: bool = False      # 首诊里看到了事务中空闲的会话(idle_txn.seen,v1.7.2 rc9):记空闲事务超时、会话超时


WINDOW_EVIDENCE_GAP = "本次未取得能够解释该时段故障的历史负载记录"
WINDOW_FACTS_GAP = ("已取得所问时段留下的分钟级活跃会话或快照级计数（见台账里的时段实测），"
                    "但首诊还不能据此确证到具体对象")
WINDOW_FOLLOWUP = "请提供故障时段的数据库运行日志，以便核对当时的慢语句或等待记录。"
LOCK_HISTORY_FOLLOWUP = (
    "请提供故障时段的数据库运行日志并结合同一时段的应用日志排查；"
    "也可以等样本落表后再回看一次；如果问题再次发生，趁阻塞还在时直接查「现在谁挡了谁」。"
)
LOCK_HISTORY_NO_FLUSH_FOLLOWUP = (
    "请提供故障时段的数据库运行日志并结合同一时段的应用日志排查；"
    "如果问题再次发生，趁阻塞还在时直接查「现在谁挡了谁」。"
)
HISTORY_COVERAGE_SOURCES = ("triage.lock_history_coverage", "triage.history_coverage")


def relative_window(query, db_timezone, now=None):
    """日期时段按库时区解释；刚恢复的锁等待按最近十分钟搜索，以实际样本时间报告；
    「大约 N 小时 M 分钟前」「N 分钟前」这类相对说法见 reltime;「A 前到 B 前」的相对时段比「昨天下午」这类粗说法准,先认。"""
    query = reltime.squeezed(query)
    ranged = reltime.range_window(query, reltime.local_now(db_timezone, now))
    if ranged[0]:
        return ranged
    day = reltime.DAY_WORDS
    clock = r"([01]?\d|2[0-3])[:：]([0-5]\d)(?:[:：]([0-5]\d))?"
    matches = reltime.day_ranges(query)   # 日期词与钟点间可夹「下午」这类时段词(12 小时制换 24 小时制)
    if (history.LOCK_QUESTION.search(query) and re.search(r"几分钟前|刚才|刚刚", query)
            and not re.search(day + r"|上周|\d+[年月日]|\d[-:]\d|仍在|一直到现在", query)):
        end = reltime.local_now(db_timezone, now)
        return str(end - dt.timedelta(minutes=10)), str(end)
    if not matches:   # 「从今天早上上班起」这类相对起点:终点取此刻(只用于实例级资源曲线,见 reltime.since_window)
        since = reltime.since_window(query, reltime.local_now(db_timezone, now))
        if since[0]:
            return since
        yesterday = reltime.yesterday_window(query, reltime.local_now(db_timezone, now))
        if yesterday[0]:
            return yesterday
    if not matches and not re.search(day, query):
        return reltime.ago_window(query, reltime.local_now(db_timezone, now))
    # 恰好一处「日期词 钟点 到 钟点」才取;句里别的日期词(如「昨晚上线」说的是变更)不参与判断
    if len(matches) != 1 or len(re.findall(clock, query)) != 2:
        return "", ""
    # 「昨天 / 今天」按库的日期:库钟与本机钟可能跨日
    return reltime.day_window(matches[0], reltime.local_now(db_timezone, now))


# 观测覆盖度要读不记日志的语句历史表,备库上整条报「Temporary or unlogged table cannot be accessed on the standby」
# (与 env_profile.collector 同一处理):已知是备库时不调;调了才知道是备库(本次指纹 in_recovery)时,这条报错不算降级。
OBS_COVERAGE = "env.obs_coverage"


def known_standby(env_profile) -> bool:
    """环境档案已表明是备库。"""
    return getattr(getattr(env_profile, "version_layer", None), "role", "") == "standby"


def history_tasks(runner, *, standby=False):
    coverage = {} if standby else {OBS_COVERAGE: lambda: safe_run(runner, OBS_COVERAGE)}
    return {
        **coverage,
        "wdr.wdr_enabled": lambda: safe_run(runner, "wdr.wdr_enabled"),
        "wdr.snapshots": lambda: safe_run(runner, "wdr.snapshots", {"limit": 1}),
    }


def _fingerprint_standby(result) -> bool:
    from ..env_profile.parsers import parse_fingerprint
    fingerprint = parse_fingerprint(result) if isinstance(result, SafeResult) else None
    return bool(fingerprint and fingerprint.in_recovery)


def drop_standby_coverage(raw):
    """本次指纹表明是备库、观测覆盖度又没取到时，把它从首诊结果里去掉(不算降级;覆盖判定照没取到处理)。返回新字典。"""
    coverage = raw.get(OBS_COVERAGE)
    if not isinstance(coverage, SafeResult) or coverage.ok or not _fingerprint_standby(raw.get("env.fingerprint")):
        return raw
    return {key: value for key, value in raw.items() if key != OBS_COVERAGE}


def _outside_window(row, begin, end):
    if str(row.get("row_cnt")) == "0" and not (row.get("earliest") or row.get("latest")):
        return True
    first, last = tl.parse_ts(row.get("earliest")), tl.parse_ts(row.get("latest"))
    return bool(first and last and first <= last and (last < begin or first > end))


def _lock_gap_from_report(rep):
    """优先依据 histchain 实测状态给出「为什么回看不了」的完整原因，不丢掉未落表主因。"""
    if not isinstance(rep, histchain.HistReport) or not rep.unavailable:
        return ""
    st = rep.status
    if st is not None and histchain.recent_gap(rep) is not None and st.enabled is not False and st.flush_mode != "file":
        newest = f"gs_asp 最新样本到 {st.table_last}" if st.table_last else "gs_asp 里还没有样本"
        flush = histchain.flush_text(st) if (st.sample_num or st.flush_rate) else "内存写满才按比例落进 gs_asp"
        return (f"当时的锁阻塞回看不了：gs_asp 落表样本未覆盖所问时段（{newest}；{flush}），"
                "主因是活跃会话样本还在内存里、尚未落进 gs_asp 历史表，且生产环境禁止查询 ASP 内存视图")
    reason = rep.unavailable.replace("原因与替代办法见限制说明", "").strip(" 。")
    if "回看不了" in reason:
        return reason
    return f"当时的锁阻塞回看不了：{reason}"


def lock_history_gap(raw, request):
    """只就有明确时间范围的阻塞追问判定落表覆盖，不从其他计数推测谁挡了谁。
    request 只要有 query_text / begin_time / end_time(单测与旧调用方传的是简单对象);有画像主题时按主题开关。"""
    if not tswitch.resolve(request.query_text, getattr(request, "topics", None)).lock:
        return ""
    from_report = _lock_gap_from_report(raw.get("historical_locks"))
    if from_report:
        return from_report
    begin, end = tl.parse_ts(request.begin_time), tl.parse_ts(request.end_time)
    coverage = raw.get("env.obs_coverage")
    if not begin or not end or end <= begin or not isinstance(coverage, SafeResult) or not coverage.ok:
        return ""
    asp = next((row for row in coverage.rows if row.get("src") == "gs_asp"), {})
    if not _outside_window(asp, begin, end):
        return ""
    first = tl.parse_ts(asp.get("earliest"))
    if first and end <= first:
        return ("当时的锁阻塞回看不了：gs_asp 落表样本未覆盖所问时段"
                f"（早于最早落表样本 {asp.get('earliest')}，可能已过保留期），生产环境禁止查询 ASP 内存视图")
    return ("当时的锁阻塞回看不了：gs_asp 落表样本未覆盖所问时段，"
            "主因是活跃会话样本还在内存里、尚未落进 gs_asp 历史表，且生产环境禁止查询 ASP 内存视图")


def history_gap(raw, request):
    """只在实测来源为空或与明确的故障窗不相交时收口。开关关闭不能排除仍留有旧快照。"""
    begin, end = tl.parse_ts(request.begin_time), tl.parse_ts(request.end_time)
    if not begin or not end or end <= begin or request.has_snap:
        return ""
    coverage = raw.get("env.obs_coverage")
    if not isinstance(coverage, SafeResult) or not coverage.ok:
        return ""
    spans = {r.get("src"): r for r in coverage.rows}
    if not all(_outside_window(spans.get(src, {}), begin, end) for src in ("statement_history", "gs_asp")):
        return ""
    snapshots, switch = raw.get("wdr.snapshots"), raw.get("wdr.wdr_enabled")
    off = isinstance(switch, SafeResult) and switch.ok and any(
        str(row.get("enable_wdr_snapshot", "")).lower() == "off" for row in switch.rows)
    if isinstance(snapshots, SafeResult) and snapshots.ok:
        if snapshots.rows:
            latest = tl.parse_ts(snapshots.rows[0].get("end_ts"))
            if latest is None or latest >= begin:
                return ""
        wdr = "当前留存的 WDR 快照未覆盖所问时段"
    elif off:
        wdr = "当前 WDR 开关关闭，本次未能读取历史快照目录"
    else:
        return ""
    return f"{wdr}；所问时段也没有留存的语句历史或落表会话样本。{WINDOW_EVIDENCE_GAP}。"


def assess_reliability(request: TriageRequest, model: TimeModelSummary, change_report, env_profile, db_timezone):
    fingerprint = getattr(env_profile, "fingerprint", None)
    start_time = getattr(change_report, "start_time", "") or getattr(fingerprint, "start_time", "")
    stats_reset = getattr(change_report, "stats_reset", "") or getattr(fingerprint, "stats_reset", "")
    reliability = tl.assess_reliability(
        start_time=start_time, stats_reset_at=stats_reset, eval_begin=request.begin_time,
        eval_end=request.end_time, db_timezone=db_timezone,
    )
    model = replace(model, crosses_restart=reliability.crosses_restart)
    if model.counters_decreased and not reliability.crosses_restart:
        warning = "快照间累计计数倒退，窗口差值不可用。请核对统计重置与实例启动记录。"
        reliability = replace(reliability, warnings=reliability.warnings + (warning,))
    return model, reliability


ASP_ONSET_TEXT = "按 ASP 每分钟活跃会话判出的拐点（分辨率一分钟；%s，峰值/基线=%.1fx）"


def _onset_event(model, evidence):
    """拐点事件指向判出它的那条证据(按来源找编号,不写死 E1);分钟序列补出的拐点写明出处与分辨率。"""
    source = model.onset_source or "triage.time_model"
    evidence_id = next((ev.id for ev in evidence if ev.source == source), "")
    summary = (ASP_ONSET_TEXT if model.onset_source else "负载/等待拐点(%s, 峰值/基线=%.1fx)") % (
        model.onset_shape, model.peak_to_baseline_ratio)
    return tl.make_event(model.onset_ts, source=source, category="symptom", evidence_id=evidence_id, summary=summary)


def timeline_events(obs: Observations, evidence=()):
    events = list(obs.changes.timeline) if obs.changes else []
    model = obs.time_model
    if model.onset_ts:
        events.append(_onset_event(model, evidence))
    if obs.locks.root_sessions and obs.locks.root_sessions[0].get("xact_start"):
        root = obs.locks.root_sessions[0]
        events.append(tl.make_event(
            root["xact_start"], source="triage.lock_chain", category="blocker",
            summary="阻塞根会话 %s 事务启动" % root["pid"],
        ))
    return events


def _leading_cause(request, obs, business_sqls, compared, roots):
    model = obs.time_model
    lock_conflict = dispatch._has_lock_conflict_signals(
        locks=obs.locks, biz_sqls=business_sqls, chg=obs.changes, rel=obs.reliability,
        query_text=request.query_text, wdr_requested=request.wdr_requested, memory_pressure=request.memory_pressure,
    )
    compared_sql = bool(compared and not obs.locks.edge_count)
    if compared_sql:
        share = compared[0].delta_share_pct
        measure = "榜内正增量占比"
    elif model.source_kind == "measured" and model.baseline_shift is not None:
        # 窗口模式有基线:主瓶颈按相对基线的增量判,占比也按它占数据库总耗时增量的比例算(不按份额)
        share = model.baseline_shift.delta_share_pct or 0.0
        measure = "相对基线的增量占比"
    else:
        share = (obs.root_share if model.source_kind == "derived" else model.dominant_pct) or 0.0
        measure = "活跃会话中等待该源头的占比"
    supported = bool(roots and not (model.crosses_restart or model.counters_decreased) and (
        (model.source_kind == "derived" and not lock_conflict)
        or (compared_sql and compared[0].driver in ("calls_surge", "both", "new_sql") and not request.wdr_requested)
    ))
    return share, measure, supported


def _candidate_branches(request, obs, business_sqls, abnormal, roots, past, quiet_now):
    # 空闲现场的累计排行不能指认当前的慢调用。窗口增量和题述中的查询仍可单独查证。
    locks = obs.locks
    allow_rank = (not quiet_now and not request.wdr_requested and
                  (request.has_snap or not locks.edge_count or re.search(r"查询|慢\s*SQL|报表", request.query_text, re.I)))
    sql_ids = tuple(sql.sql_id for sql in abnormal
                    if sql.delta_db_ms is not None or sql.driver == "baseline_unobserved" or allow_rank)
    if obs.cpu_sessions:   # 问 CPU:定向查证先查此刻在 CPU 上的头号语句,而不是累计榜第一
        hot = str(obs.cpu_sessions[0]["objects"][0])
        sql_ids = (hot, *(sid for sid in sql_ids if sid != hot))
    shifted = window_sql.lead_sql(obs.window_facts)
    if shifted:   # 所问时段里换了计划又单次变慢的语句(window_sql):定向查证先查它
        sql_ids = (shifted, *(sid for sid in sql_ids if sid != shifted))
    begin, end = request.lock_window(obs.snapshots)
    return dispatch.infer_candidate_branches(
        session_handle=request.session_handle, query_text=request.query_text,
        lock_already_observed=bool(len(locks.root_sessions) == 1 and not locks.has_cycle
                                   and locks.root_sessions[0].get("state") and roots),
        dominant_wait_class=obs.time_model.dominant_wait_class,
        has_blocking_chain=bool(locks.root_sessions or locks.has_cycle) and not past,
        top_sql_ids=sql_ids, has_recent_changes=dispatch.related_change(
            locks=locks, biz_sqls=business_sqls, chg=obs.changes, rel=obs.reliability, query_text=request.query_text),
        has_kb_precedent=bool(obs.kb_hits.get("precedents") and re.search(r"先例|旧案|规范", request.query_text)),
        wdr_requested=request.wdr_requested, memory_pressure=request.memory_pressure,
        begin_snap=request.begin_snap, end_snap=request.end_snap, begin_time=begin, end_time=end,
        health_focus=getattr(request, "health_focus", frozenset()),
        called_procs=_called_procs(obs),
    )


def _called_procs(obs):
    """自治事务证据里候选调用方正在调用的过程(带模式的名字,v1.7.3,见 autonomous.py)。"""
    from . import autonomous
    return tuple(str(o) for f in (getattr(obs, "session_mix", ()) or ())
                 if isinstance(f, dict) and f.get("source") == autonomous.SOURCE
                 for o in tuple(f.get("objects") or ())[1:] if "." in str(o))


def plan_next(request: TriageRequest, obs: Observations, evidence, eval_window, *, past, elapsed_s, started_at, env):
    model = obs.time_model
    business_sqls = [sql for sql in obs.sqls if not sql.is_maintenance]
    compared = [sql for sql in business_sqls if sql.delta_db_ms is not None]
    sampled_load = (
        model.dominant_pct is not None and not model.db_normal_signal and model.source_kind == "measured"
        and model.cpu_time_ms is not None and model.db_time_ms and model.cpu_time_ms / model.db_time_ms >= 0.3
    )
    abnormal = [sql for sql in business_sqls if dispatch.sql_needs_check(sql, sampled_load=sampled_load)]
    roots = candidate_causes(evidence, query_text=request.query_text, eval_window=eval_window,
                             topics=getattr(request, "topics", None))
    # 主库上落后卡在备机回放、写入大户不成立:不收口(CONTINUE),下一步去那台备库用同一句原话再首诊
    stuck = replication.stuck_item(evidence)
    share, measure, supported = _leading_cause(request, obs, business_sqls, compared, roots)
    quiet_now = (model.realtime_active_sessions == 0 and model.realtime_waiting_sessions == 0
                 and not obs.locks.edge_count and obs.live_queries_ok)
    branches = _candidate_branches(request, obs, business_sqls, abnormal, roots, past, quiet_now)
    # 此刻安静只说明此刻没有在跑的压力:原话点名对象、数据、权限、计划、报错这类现象时不算正常的依据(quiet_scope)
    unexplained = tquiet.named(request.query_text) if quiet_now and not model.db_normal_signal else ()
    normal = ((model.db_normal_signal or (quiet_now and not unexplained))
              and not abnormal and not roots and not branches and not stuck)
    gap = ""
    shifted = window_sql.lead_sql(obs.window_facts)     # 有换了计划的线索语句:去查它的计划,不停在「确证不到对象」
    if (past or eval_window["mode"] == "window") and not (model.db_time_ms is not None or compared or roots or shifted):
        if any(sql.driver == "baseline_unobserved" for sql in business_sqls):
            if not (branches or roots):
                gap = "已取得故障窗内的语句记录，基线缺少同一对象的完整样本，尚不能判断耗时变化或据此归因"
        elif obs.window_facts:   # 有带对象的实测异常时写明只能给潜在根因、还缺什么(与下方 potential 模板一致)
            gap = tpotential.gap_reason(evidence) or WINDOW_FACTS_GAP
        else:
            gap = WINDOW_EVIDENCE_GAP if obs.history_gap else "首诊未取得覆盖所问故障时段的快照或语句记录，当前采样不能用于追溯"
    elif not (normal or branches or roots or stuck):
        gap = (tpotential.gap_reason(evidence) or tquiet.gap_text(unexplained)
               or "本次采样不足以将报告的现象与数据库对象建立因果联系")
    stop = budget.evaluate_stop_rules(
        tier=request.tier, mode=request.intent, top_cause_share_pct=share, share_measure=measure,
        historical_lock_confirmed=bool(obs.historical_locks and roots and not branches and
                                       all(root["facts"][0]["metric"] == "historical_root_waiters" for root in roots)),
        top_cause_confirmed=supported, db_normal_signal=normal, evidence_gap=gap,
        dominant_wait_class=model.dominant_wait_class, steps_used=1, elapsed_s=elapsed_s, skipped_items=obs.skipped,
    )
    if unexplained and stop.code == budget.STOP_EVIDENCE_INSUFFICIENT and stop.reason == tquiet.gap_text(unexplained):
        stop = replace(stop, triggered_rules=(*stop.triggered_rules, tquiet.RULE))   # 摘要据此引导先按现象取证
    if stuck is not None and not stop.should_stop:
        step = replication.stuck_next_step(stuck)
        stop = replace(stop, reason=step if not (roots or branches) else "%s；%s" % (stop.reason, step),
                       triggered_rules=(*stop.triggered_rules, budget.RULE_NEXT_STEP_FIRST))
    # 巡检(有画像主题)总是分析类,不按「搜索类短问题」降成 info
    info = getattr(request, "topics", None) is None and fact_question(request.query_text)
    plan = dispatch.build_dispatch_plan(
        intent="info" if info else request.intent, stop=stop,
        started_at=started_at, env=env, candidates=branches,
    )
    return roots, stop, plan
