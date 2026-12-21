"""首诊包并发调度计划(RULINGS.md 第三节 WP4 追加):确定性决策 single / fanout。

纪律:
  · 要不要并行由本模块确定性决定,不由模型猜;
  · 基本信息、追问、知识问答、短问题、首诊包已说清根因(STOP_EXPLAINED)或数据库无责(STOP_DB_NORMAL)一律 single;
  · 仅当存在 >=2 个互相独立、各自需要「跑技能加解读」的分支且预计串行耗时 >40s 时输出 fanout;
  · 并行上限读取 GSDB_FANOUT_MAX(默认 3, 0 表示关闭强制退回 single);
  · 附带响应纪律(started_at / render_deadline_s=150 / hard_limit_s=180 / branch_timeout_s=60,v1.6.1 分析类问题)与单支退路 fallback_branch。
"""
from __future__ import annotations

import os
import re
import shlex
import time
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp.statement import is_read_only, split_statements
from .budget import BRANCH_BUDGET_S, HARD_LIMIT_S, RENDER_DEADLINE_S, STOP_DB_NORMAL, STOP_EXPLAINED, StopDecision

ENV_FANOUT_MAX = "GSDB_FANOUT_MAX"
DEFAULT_FANOUT_MAX = 3
MAX_FANOUT_CAP = 6
FANOUT_SERIAL_THRESHOLD_S = 40.0
MERGE_RENDER_EST_S = 12.0

_ALWAYS_SINGLE_INTENTS = frozenset({"info", "followup", "qa", "health_clean", "emergency", "recheck"})

# 健康复核方向(v1.7.0 巡检):健康检查需处理的发现(finding_triage 的 actionable 桶)落在哪一类,
# 就出对应的复核分支。由巡检的现象画像带进来(common/inspect/profile_health.py 按维度归类)。
HEALTH_FOCUS_WAIT = "wait"        # 等待、锁与阻塞、长事务、连接 → B_HEALTH_WAIT(gaussdb-waitevent)
HEALTH_FOCUS_VACUUM = "vacuum"    # 死元组与膨胀、复制槽与 WAL 保留 → B_HEALTH_VAC(gaussdb-vacuum)
HEALTH_FOCUS_ALL = frozenset({HEALTH_FOCUS_WAIT, HEALTH_FOCUS_VACUUM})
# 已有分支覆盖了同一方向时不再重复出复核分支:锁阻塞分支本身就在查等待与阻塞
_HEALTH_COVERED_BY = {HEALTH_FOCUS_WAIT: frozenset({"B_LOCK"}), HEALTH_FOCUS_VACUUM: frozenset()}


@dataclass(frozen=True)
class DispatchBranch:
    """单个可并行验证的独立假设分支。"""
    id: str
    hypothesis: str
    skill: str
    command: str
    args: Tuple[str, ...]
    question: str
    est_seconds: float
    priority: int = 10
    stdin: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "hypothesis": self.hypothesis,
            "skill": self.skill,
            "command": self.command,
            "args": list(self.args),
            "question": self.question,
            "est_seconds": round(self.est_seconds, 1),
            "priority": self.priority,
            "stdin": self.stdin,
        }


@dataclass(frozen=True)
class DispatchPlan:
    """首诊包输出的确定性调度计划。"""
    mode: str                                       # single | fanout
    reason: str
    started_at: float
    render_deadline_s: float
    hard_limit_s: float
    branch_timeout_s: float
    max_parallel: int
    serial_est_s: float
    parallel_est_s: float
    branches: Tuple[DispatchBranch, ...] = ()
    fallback_branch: Optional[DispatchBranch] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "started_at": round(self.started_at, 3),
            "render_deadline_s": self.render_deadline_s,
            "hard_limit_s": self.hard_limit_s,
            "branch_timeout_s": self.branch_timeout_s,
            "max_parallel": self.max_parallel,
            "serial_est_s": round(self.serial_est_s, 1),
            "parallel_est_s": round(self.parallel_est_s, 1),
            "branches": [b.to_dict() for b in self.branches],
            "fallback_branch": self.fallback_branch.to_dict() if self.fallback_branch else None,
        }


def branch_command(branch: DispatchBranch, plan: DispatchPlan, ledger_path: str = "") -> str:
    """命令与输入分别构造。分支只能运行当前计划指定的技能。"""
    prefix = branch.command if branch.command.startswith("python3 ") else "python3 " + branch.command
    args = list(branch.args)
    if branch.skill == "gaussdb-sqltune" and ledger_path:
        prefix = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py plan-branch"
        args.extend(("--ledger", ledger_path))
    until = min(plan.started_at + plan.render_deadline_s, time.time() + plan.branch_timeout_s)
    cmd = prefix + " " + shlex.join(args + ["--branch-deadline", str(int(until))])
    if branch.stdin:
        marker = "SQL"
        while marker in branch.stdin.splitlines():
            marker += "_"
        cmd += " <<'%s'\n%s\n%s" % (marker, branch.stdin, marker)
    return cmd


def fanout_max(env: Optional[Mapping[str, str]] = None) -> int:
    """读取并发分支上限 GSDB_FANOUT_MAX(默认 3; 0=关闭; 超过 6 封顶 6)。"""
    raw = str((os.environ if env is None else env).get(ENV_FANOUT_MAX, "")).strip()
    if not raw:
        return DEFAULT_FANOUT_MAX
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_FANOUT_MAX
    if val <= 0:
        return 0
    return min(val, MAX_FANOUT_CAP)


_SQL_TABLE_RE = re.compile(
    r"\b(?:update|from|into|join|table)\s+([a-zA-Z_][\w$]*(?:\.[a-zA-Z_][\w$]*)?)",
    re.I,
)
_CHANGE_CORROBORATION_RE = re.compile(
    r"(?:上线|发布|变更|改动|\bddl\b|加索引|删索引|改参数|参数变化)",
    re.I,
)
_SYS_OBJ_PREFIXES = ("pg_", "gs_", "dbe_", "snapshot.", "information_schema.")


def _extract_sql_objects(sql_text: str) -> Tuple[str, ...]:
    objs: List[str] = []
    for m in _SQL_TABLE_RE.finditer(sql_text or ""):
        name = m.group(1).strip().strip('"').lower()
        if not name or name.startswith(_SYS_OBJ_PREFIXES):
            continue
        if name not in objs:
            objs.append(name)
        if "." in name:
            bare = name.split(".", 1)[1]
            if bare and bare not in objs:
                objs.append(bare)
    return tuple(objs)


def explicit_select(question: str) -> str:
    """识别题述中引号/括号内的原句，或位于末尾并以 SELECT 起始的单条语句。"""
    quoted = re.search(r"`(SELECT\s+[^`]+)`", question, re.I)
    wrapped = re.search(r"[（「“]\s*(SELECT\s+[^）」”]+?)\s*[）」”]", question, re.I)
    bare = re.search(r"(?:^|[：:；;，,。\n])\s*(SELECT\s+[^；。]+?)\s*[。；]?\s*$", question, re.I)
    match = quoted or wrapped or bare
    if not match:
        return ""
    sql = match[1].strip()
    return sql if len(split_statements(sql)) == 1 and is_read_only(sql) else ""


def sql_needs_check(item, *, sampled_load=False):
    """调度线索：窗口有明显增量，或慢调用、重负载与累计排行同时出现。此处不做根因判断。"""
    if item.is_maintenance or not item.sql_id:
        return False
    if item.delta_db_ms is not None:   # 前一天同时段也跑过的定时语句(recurring)和平稳的一样,不作线索
        return item.delta_db_ms >= 1000 and (item.driver not in ("stable", "recurring") or item.plan_drifted)
    return item.cur_avg_ms >= 1000 or (item.driver == "cumulative" and sampled_load
                                       and item.cur_db_ms >= 1000 and item.delta_share_pct >= 30)


def related_change(*, locks, biz_sqls, chg, rel, query_text):
    if not chg or not chg.has_changes:
        return False
    if _CHANGE_CORROBORATION_RE.search(query_text):
        return bool(chg.ddl_items or chg.config_diffs or chg.stats_items)
    if not locks.edge_count and not any(sql_needs_check(item) for item in biz_sqls):
        return False
    if chg.restarted_within_window and (rel.stats_age_hours is None or rel.stats_age_hours < 0.5):
        return False
    objects = {str(root.get("lock_object") or "").lower() for root in locks.root_sessions}
    for query in [*(r.get("query") or "" for r in locks.root_sessions), *(s.query_sample for s in biz_sqls[:2])]:
        objects.update(_extract_sql_objects(query))
    objects.discard("")
    for ddl in chg.ddl_items:
        name = str(ddl.get("object_name") or "").lower()
        schema = str(ddl.get("schema_name") or "").lower()
        qualified = [o for o in objects if "." in o]
        possible = {o.split(".", 1)[1] for o in qualified if o.startswith(schema + ".")} if qualified and schema else objects
        if name and (name in possible or any(ddl.get("object_type") == "i" and "_%s_" % o in "_" + name + "_"
                                             for o in possible if len(o) >= 4)):
            return True
    return False


def _has_lock_conflict_signals(*, locks, biz_sqls, chg, rel, query_text, wdr_requested, memory_pressure):
    if len(locks.root_sessions) != 1 or locks.has_cycle or wdr_requested or memory_pressure:
        return True
    if explicit_select(query_text) or re.search(r"(?:查询|报表|慢\s*SQL).{0,45}(?:慢|超时)|(?:另一边|另一路|同时).{0,55}(?:查询|扫描)", query_text, re.I):
        return True
    if any(sql_needs_check(s) and (s.plan_drifted or s.delta_db_ms is not None) for s in biz_sqls):
        return True
    return related_change(locks=locks, biz_sqls=biz_sqls, chg=chg, rel=rel, query_text=query_text)


_IDENT = re.compile(r"[a-z_][a-z0-9_$]*(?:\.[a-z_][a-z0-9_$]*){1,2}", re.I | re.ASCII)


def infer_candidate_branches(
    *,
    session_handle: str = "",
    query_text: str = "",
    lock_already_observed: bool = False,
    dominant_wait_class: str = "",
    has_blocking_chain: bool = False,
    top_sql_ids: Sequence[str] = (),
    has_recent_changes: bool = False,
    has_kb_precedent: bool = False,
    wdr_requested: bool = False,
    memory_pressure: bool = False,
    health_issue_count: int = 0,
    begin_snap: Optional[int] = None,
    end_snap: Optional[int] = None,
    begin_time: str = "",
    end_time: str = "",
    health_focus: AbstractSet[str] = frozenset(),
    called_procs: Sequence[str] = (),
) -> Tuple[DispatchBranch, ...]:
    """根据首诊信号自动推断互相独立的候选验证分支(按优先级降序,参数与各技能 CLI 严格对齐)。
    called_procs(v1.7.3):锁链上排队的是自治事务会话、同次采样里认出了候选调用方正在调用的过程时,
    取第一个过程的定义(B_PROC),核对过程体里的自治事务声明与加锁的表。"""
    sess_arg = ("--session", session_handle) if session_handle else ()
    branches: List[DispatchBranch] = []

    if wdr_requested:
        has_snap = begin_snap is not None and end_snap is not None and int(begin_snap) < int(end_snap)
        wdr_args = (
            ("collect",) + sess_arg + ("--begin", str(int(begin_snap)), "--end", str(int(end_snap)))
            if has_snap else ("snaps",) + sess_arg
        )
        branches.append(DispatchBranch(
            id="B_WDR_LOAD", hypothesis="分析 WDR 负载画像与等待事件主因",
            skill="gaussdb-wdr", command="$GSDB_SKILLS_DIR/gaussdb-wdr/scripts/wdr.py",
            args=wdr_args,
            question="WDR 窗口内主要负载增幅与前排等待类是什么？", est_seconds=22.0, priority=1,
        ))
        if top_sql_ids:
            branches.append(DispatchBranch(
                id="B_WDR_SQL", hypothesis="定位 WDR 窗口内元凶 SQL 与计划变化",
                skill="gaussdb-sqltune", command="$GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py",
                args=sess_arg + (str(top_sql_ids[0]),),
                question="窗口内这条业务语句的计划与实测变化能支持哪些原因和处置？", est_seconds=22.0, priority=2,
            ))
        if has_kb_precedent:
            branches.append(DispatchBranch(
                id="B_KB_NORM", hypothesis="核对本地知识库先例、已知缺陷与规范禁忌",
                skill="gaussdb-kb", command="$GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py",
                args=("query", "--q", dominant_wait_class or "WDR 性能异常"),
                question="命中先例的区分证据与处置条件是否适用？", est_seconds=12.0, priority=3,
            ))
        return tuple(branches)

    # 若等待链已经解释更新卡顿，直接验证用户明确给出的独立查询。保留完整原句交给只读计划守卫。
    explicit = explicit_select(query_text)
    if (has_blocking_chain or dominant_wait_class == "LOCK_EVENT") and not (explicit and lock_already_observed):
        branches.append(DispatchBranch(
            id="B_LOCK", hypothesis="按实测阻塞关系定位源头与根事务",
            skill="gaussdb-lockwait", command="$GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py",
            args=sess_arg + (("--from", begin_time, "--to", end_time) if begin_time and end_time else ()),
            question="阻塞链指向哪些根会话，各挡住哪些对象、多少等待者？",
            est_seconds=22.0, priority=1,
        ))

    if called_procs and has_blocking_chain and _IDENT.fullmatch(str(called_procs[0])):
        branches.append(DispatchBranch(
            id="B_PROC", hypothesis="取被调用过程的定义，核对自治事务声明与加锁的表、行",
            skill="gaussdb-procinfo", command="$GSDB_SKILLS_DIR/gaussdb-procinfo/scripts/procinfo.py",
            args=sess_arg + (str(called_procs[0]),),
            question="过程体里有没有 PRAGMA AUTONOMOUS_TRANSACTION，在哪张表的哪一行上加锁？",
            est_seconds=15.0, priority=2,
        ))

    if explicit:
        branches.append(DispatchBranch(
            id="B_SQL", hypothesis="核对用户指定查询的过滤与排序路径", skill="gaussdb-sqltune",
            command="$GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py", args=sess_arg + ("--sql-stdin",),
            stdin=explicit, question="当前查询实际使用哪种扫描路径？", est_seconds=22.0, priority=2,
        ))
    elif top_sql_ids and dominant_wait_class in ("CPU", "IO_EVENT", "LWLOCK_EVENT", "LOCK_EVENT", "OTHER", ""):
        branches.append(DispatchBranch(
            id="B_SQL", hypothesis="确证头号增量 SQL 执行计划或扫描放大根因",
            skill="gaussdb-sqltune", command="$GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py",
            args=sess_arg + (str(top_sql_ids[0]),),
            question="头号 SQL(%s)的执行计划最慢算子与改法是什么？" % top_sql_ids[0],
            est_seconds=22.0, priority=2,
        ))

    if memory_pressure:
        branches.append(DispatchBranch(
            id="B_MEM", hypothesis="确证动态内存上下文或算子落盘占用源头",
            skill="gaussdb-memanalyze", command="$GSDB_SKILLS_DIR/gaussdb-memanalyze/scripts/memanalyze.py",
            args=sess_arg, question="内存冲高来自哪个上下文与对应会话/SQL？",
            est_seconds=22.0, priority=2,
        ))

    if has_recent_changes:
        branches.append(DispatchBranch(
            id="B_CHANGE", hypothesis="核对近期 DDL/统计/参数变更与故障拐点的因果先后",
            skill="gaussdb-changes", command="$GSDB_SKILLS_DIR/gaussdb-changes/scripts/changes.py",
            args=sess_arg + ("--detail",),
            question="最近 24 小时是否有早于故障拐点的 DDL/统计/参数变更？",
            est_seconds=20.0, priority=3,
        ))

    if has_kb_precedent and len(branches) >= 2:
        branches.append(DispatchBranch(
            id="B_KB", hypothesis="复核命中先例的区分证据与反向处置禁令",
            skill="gaussdb-kb", command="$GSDB_SKILLS_DIR/gaussdb-kb/scripts/kb.py",
            args=("query", "--q", dominant_wait_class or "历史先例"),
            question="命中先例的区分证据与本次现场是否一致？",
            est_seconds=12.0, priority=4,
        ))

    if health_focus:
        # 巡检画像(v1.7.0):按健康发现的类别出复核分支,与其它分支并存;同一方向已有分支在查的不重复出
        present = {b.id for b in branches}
        branches.extend(b for b in health_branches(health_focus, session_handle)
                        if not present & _HEALTH_COVERED_BY[_HEALTH_BRANCH_FOCUS[b.id]])
    elif health_issue_count >= 2 and not branches:
        branches.extend(health_branches(HEALTH_FOCUS_ALL, session_handle))

    branches.sort(key=lambda b: (b.priority, b.id))
    return tuple(branches)


_HEALTH_BRANCH_FOCUS = {"B_HEALTH_WAIT": HEALTH_FOCUS_WAIT, "B_HEALTH_VAC": HEALTH_FOCUS_VACUUM}


def health_branches(focus: AbstractSet[str], session_handle: str = "") -> Tuple[DispatchBranch, ...]:
    """健康检查发现的复核分支(B_HEALTH_WAIT / B_HEALTH_VAC),按 focus 里的方向出。巡检编排在第 1 轮健康检查
    回来之后也可以直接调它补分支。未登记的方向是调用方的 bug,直接报错。"""
    unknown = sorted(set(focus) - HEALTH_FOCUS_ALL)
    if unknown:
        raise ValueError("未登记的健康复核方向:%s" % ", ".join(unknown))
    sess_arg = ("--session", session_handle) if session_handle else ()
    out: List[DispatchBranch] = []
    if HEALTH_FOCUS_WAIT in focus:
        out.append(DispatchBranch(
            id="B_HEALTH_WAIT", hypothesis="复核巡检中等待与阻塞类高优问题",
            skill="gaussdb-waitevent", command="$GSDB_SKILLS_DIR/gaussdb-waitevent/scripts/waitevent.py",
            args=sess_arg, question="主要等待瓶颈是否真实影响业务？", est_seconds=22.0, priority=1,
        ))
    if HEALTH_FOCUS_VACUUM in focus:
        out.append(DispatchBranch(
            id="B_HEALTH_VAC", hypothesis="复核巡检中膨胀与回收水位问题",
            skill="gaussdb-vacuum", command="$GSDB_SKILLS_DIR/gaussdb-vacuum/scripts/vacuum.py",
            args=sess_arg, question="死元组或复制槽是否处于失控增长状态？", est_seconds=22.0, priority=2,
        ))
    return tuple(out)


def build_dispatch_plan(
    *,
    intent: str = "diagnose",
    stop: Optional[StopDecision] = None,
    candidates: Sequence[DispatchBranch] = (),
    started_at: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> DispatchPlan:
    """根据首诊结果与环境配置生成确定性 single / fanout 调度计划。"""
    t0 = time.time() if started_at is None else float(started_at)
    max_par = fanout_max(env)
    ordered = tuple(sorted(candidates, key=lambda b: (b.priority, b.id)))
    fallback = ordered[0] if ordered else None
    serial_est = sum(b.est_seconds for b in ordered)

    def _single(reason: str, kept: Sequence[DispatchBranch] = ()) -> DispatchPlan:
        est = sum(b.est_seconds for b in kept) + (MERGE_RENDER_EST_S if kept else 0.0)
        return DispatchPlan(
            mode="single", reason=reason, started_at=t0,
            render_deadline_s=RENDER_DEADLINE_S, hard_limit_s=HARD_LIMIT_S,
            branch_timeout_s=BRANCH_BUDGET_S, max_parallel=max_par,
            serial_est_s=serial_est, parallel_est_s=est,
            branches=tuple(kept), fallback_branch=fallback,
        )

    if str(intent or "").strip().lower() in _ALWAYS_SINGLE_INTENTS:
        return _single("短问题/追问/应急/复查场景一律走单代理(single)")

    if stop is not None and stop.should_stop:
        if stop.code == STOP_EXPLAINED:
            return _single("首诊已解释所报告的现象，提交已确证的核心根因")
        if stop.code == STOP_DB_NORMAL:
            return _single("首诊包已确认数据库侧正常(STOP_DB_NORMAL)，无需并发扩展")
        return _single("已命中停止规则(%s)，不开启并发分支" % stop.code)

    if max_par == 0:
        return _single("环境变量 %s=0 已关闭并发，退回串行单支" % ENV_FANOUT_MAX,
                       kept=(fallback,) if fallback else ())
    if max_par == 1:
        return _single("并发上限为 1，按单支串行执行", kept=(fallback,) if fallback else ())

    if len(ordered) < 2:
        return _single("待验证独立分支不足 2 个，走单代理执行", kept=ordered)

    selected = ordered[:max_par]
    sel_serial = sum(b.est_seconds for b in selected)
    if sel_serial <= FANOUT_SERIAL_THRESHOLD_S:
        return _single(
            "选中 %d 个分支串行预计 %.1fs(≤%.0fs 阈值)，走单代理执行" % (len(selected), sel_serial, FANOUT_SERIAL_THRESHOLD_S),
            kept=selected,
        )

    par_est = max(b.est_seconds for b in selected) + MERGE_RENDER_EST_S
    return DispatchPlan(
        mode="fanout",
        reason="存在 %d 个独立分支且串行预计 %.1fs(>%.0fs)，启用一步并行子代理(上限 %d)"
               % (len(selected), sel_serial, FANOUT_SERIAL_THRESHOLD_S, max_par),
        started_at=t0,
        render_deadline_s=RENDER_DEADLINE_S,
        hard_limit_s=HARD_LIMIT_S,
        branch_timeout_s=BRANCH_BUDGET_S,
        max_parallel=max_par,
        serial_est_s=sel_serial,
        parallel_est_s=par_est,
        branches=selected,
        fallback_branch=selected[0],
    )
