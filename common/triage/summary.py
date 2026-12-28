"""首诊包精简 stdout 渲染器 —— 严格控制输出 ≤ 2048 字节(2 KB),全量明细走落盘文件。"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from typing import List, Mapping, Optional, Sequence, Tuple

from .assessment import (
    HISTORY_COVERAGE_SOURCES,
    LOCK_HISTORY_FOLLOWUP,
    LOCK_HISTORY_NO_FLUSH_FOLLOWUP,
    WINDOW_EVIDENCE_GAP,
    WINDOW_FOLLOWUP,
)
from .candidates import action_candidates, candidate_causes
from .dispatch import branch_command
from .kb_brief import brief_candidates
from .knowledge import MANUAL_HINT, lock_comparisons
from .lock_chain import estimated_lock_seconds
from .pack import TriagePack
from . import conn_mix, cpu_rank, parse_time, replication, session_mix, standby_cancel, stats_skew
from . import normal_metrics
from . import switches as tswitch
from . import potential as tpotential
from . import quiet_scope as tquiet
from . import nextrec, vacuum_root, window_sql, winprobe
from . import budget as tbudget
from . import pending as tpending
from . import window_hint
from . import change_lead as tchange_lead

MAX_SUMMARY_BYTES = 2048
# 多个独立候选时(v1.6.2)每多一个候选多给这么多字节、封顶 MAX_MULTI_BYTES:2 KB 只装得下一个候选的实测,
# 后面候选的那条实测会被整条裁掉,模型只看到标题。
EXTRA_PER_CANDIDATE_BYTES = 640
MIN_PARTIAL_FACT_BYTES = 160         # 证据行截短后至少留这么多字节,不然整行丢掉
MAX_MULTI_BYTES = 3200
STOP_REF = re.compile(r"\[(E\d+)\]")     # 停止评估原因里点名的证据编号
# 照抄即可提交的 render 命令:技能目录用环境变量写法(与 SKILL.md、权限规则一致),判断经单引号输入块传入。
DIAGNOSE_COMMAND = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py"
SUBMIT_TITLE = "判断模板（选择根因与处置编号，整段照抄执行即提交）"
# 巡检(有画像)时原本出 confirmed 的模板改出 potential(v1.7.0):巡检档证据门要求已确证根因有库内、库外两类来源,
# 首诊候选全是库内实测,照抄 confirmed 必被退回;处置照旧「止血 + 首选」(定级按处置优先级,不因预填方式变)
INSPECT_SUBMIT_TITLE = "判断模板（首诊候选按潜在根因预填；补到库外来源并在 evidence_ids 引用后把 status 改成 confirmed，整段照抄执行即提交）"
INSPECT_TITLE_NOTE = "；本模板按潜在根因预填"
# 不能带尖括号:证据门把 <…> 当没替换的占位符退回
INSPECT_MISSING = "只有库内实测一类来源：跑 inspect.py check 补调库外接口，或用 record 的 platform 函数按需取备份、任务、操作日志、监控曲线"
TRIMMED_TITLE = "判断模板（按需增选候选、填入适用依据后整段照抄执行即提交，全部证据见明细）"
# 调度计划还有待跑分支、停止评估是 CONTINUE 时:首诊模板只含首诊候选,照抄提交就跳过了分支,计划证据和处置进不了台账
PLAN_PENDING_TITLE = "判断模板（先执行上方调度计划的分支；plan-branch 回包会给出含新证据的模板，用那份提交；时限不够时才用本模板）"
BRANCH_PENDING_TITLE = "判断模板（先执行上方调度计划的分支，回包放进判断的 branch_results 一并提交；时限不够时才只交本模板）"
# 停止评估是 CONTINUE、原因里写着必须先做的下一步(如登录备库再首诊)时(v1.6.2):本模板还不是结论,照抄就跳过了那一步
NEXT_STEP_TITLE = "判断模板（先按上方「停止评估」里的下一步执行，取到结果后再交；时限不够时才用本模板）"
# 问连接数、所选候选解释的连接不到一半时(conn_mix.coverage):先补按应用的连接构成
CONN_SHORT_TITLE = "判断模板（先执行上方 record 补按应用的连接构成，按新实测改写后再提交；时限不够时才用本模板）"
# 首诊证据不足时不收口:先用 record 把技能实测记进台账(数字取自技能输出),补完仍确证不了再交模板。
RECORD_HINT = "先照抄执行下面的 record 补实测（读数由技能输出记进台账并编号），补完仍确证不了再交下方模板："
# 首诊与 plan-branch 都没给出候选时,模型不知道 candidate_id 填什么:写清三种交法。{plan} 处:台账里有语句实测时
# 给一条照抄可执行的 plan-branch 命令(句柄、台账已填好,PLAN_BRANCH_HINT),没有时不提 plan-branch。
NO_CANDIDATE_HINT = ("本次还没有可选的根因和处置编号：查证后有了候选{plan}就按编号交 confirmed；"
                     "有实测但确证不了交 potential，root_causes 各写 title、primary_object、evidence_ids（本次实测编号）和 missing，"
                     "actions 可为 []；都没有就照下面交 inconclusive。")
PLAN_BRANCH_HINT = "（查语句计划就照抄执行 {command}，把 <sql_id> 换成语句号；回包带计划证据与新模板）"


def _brief(text, size):
    data = str(text).encode("utf-8")
    if len(data) <= size:
        return str(text)
    return data[:max(0, size - 3)].decode("utf-8", errors="ignore").rstrip() + "…"


def _detail_command(ledger_path: str = "", session_handle: str = "", script_path: str = "") -> str:
    entry = f"python3 {script_path}" if script_path else "diagnose.py"
    cmd = f"{entry} detail"
    if session_handle:
        cmd += f" --session {session_handle}"
    elif not ledger_path:
        cmd += " --session <本次句柄>"
    cmd += f" --ledger {ledger_path or '<本次台账>'} --section evidence"
    return cmd


def _trim_to_limit(
    lines: List[str],
    detail_file: str,
    max_bytes: int = MAX_SUMMARY_BYTES,
    *,
    ledger_path: str = "",
    session_handle: str = "",
    script_path: str = "",
) -> str:
    tail = (
        f"\n查明细：{_detail_command(ledger_path, session_handle, script_path)}\n"
        if (detail_file or ledger_path)
        else "\n"
    )
    body = "\n".join(lines).rstrip() + tail
    if len(body.encode("utf-8")) <= max_bytes:
        return body

    # 优先逐行丢弃较靠后的次要条目,保住头部、证据前段与调度计划
    kept = list(lines)
    note = "…（详见明细）"
    while kept:
        candidate = "\n".join(kept + [note]) + tail
        size = len(candidate.encode("utf-8"))
        if size <= max_bytes:
            return candidate
        # 证据行放不下整行时截短保住前半句(v1.6.2):整行丢掉时模型只看到候选标题,看不到任何实测
        last = kept[-1].encode("utf-8")
        room = len(last) - (size - max_bytes) - len("…".encode("utf-8"))
        if kept[-1].startswith("- [") and room >= MIN_PARTIAL_FACT_BYTES:
            kept[-1] = last[:room].decode("utf-8", errors="ignore").rstrip() + "…"
            continue
        kept.pop()

    # 极端兜底:按 UTF-8 字节硬截断
    raw = body.encode("utf-8")
    keep_len = max(0, max_bytes - len(tail.encode("utf-8")) - 16)
    return raw[:keep_len].decode("utf-8", errors="ignore").rstrip() + "…" + tail


def _lock_sample_line(item):
    samples = item.waiter_statements
    sample = next((s for s in samples if s.get("query")), None)
    if not sample:
        return "没采到等待方语句" if samples else ""
    pair = next((r for r in (*item.waiter_pairs, *sample.get("locks", ()))
                 if r.get("waiter_sessionid") == sample["sessionid"]
                 and r.get("holder_sessionid") == sample["holder_sessionid"]), {})
    details = ["等待方会话 " + sample["sessionid"]]
    if pair.get("locktype"):
        fields = ("locktype",) if pair["locktype"] == "transactionid" else ("locktype", "lock_object", "locktag")
        details.append("锁记录 " + " ".join(str(pair[k]) for k in fields if pair.get(k)))
    details.append("等待方当前语句 " + _brief(sample["query"], 200))
    return "，".join(details)


def _fact_summary(fact, by_id):
    summary = fact["summary"]
    item = by_id.get(fact["id"])
    if item and item.metric == "root_waiters" and len(item.waiter_statements) == 1:
        age = estimated_lock_seconds(item, item.waiter_statements[0])
        if age is not None:
            clock = f"等待方语句最长已运行 {age:.1f}s"
            summary = summary.replace(clock + "）", clock + "，这段时间基本都在等锁）", 1)
    return summary


def _stop_refs(pack: TriagePack) -> List[str]:
    """停止评估原因里点名的证据编号(按出现顺序、去重)。"""
    stop = getattr(pack, "stop_decision", None)
    return list(dict.fromkeys(STOP_REF.findall(getattr(stop, "reason", "") or "")))


def _evidence_lines(pack: TriagePack) -> List[str]:
    if not pack.candidate_causes:
        sources = ("triage.time_model", "triage.top_sql", "triage.sql_delta", "triage.sql_window_current", *HISTORY_COVERAGE_SOURCES,
                   *replication.SOURCES, cpu_rank.CONTRAST_SOURCE, *winprobe.SOURCES, *session_mix.SOURCES, *conn_mix.SOURCES,
                   *stats_skew.SOURCES, parse_time.SOURCE, window_sql.SOURCE, *standby_cancel.SOURCES)
        rows = [ev for ev in pack.evidence if ev.source in sources and ev.confirmed and ev.kind == "measured"]
        # 停止评估里点名的证据(如下一步要登录的备库别名)排最前,其次是 potential 模板引用的实测:裁剪时不先丢(v1.6.2)
        cited = [*_stop_refs(pack), *tpotential.cited(pack.evidence)]
        rows = sorted(rows, key=lambda ev: cited.index(ev.id) if ev.id in cited else len(cited))
        return (["- [%s] %s" % (ev.id, ev.summary) for ev in rows]
                + standby_cancel.summary_lines(pack.evidence, [ev.id for ev in rows]))
    lines = []
    shown = set()
    by_id = {ev.id: ev for ev in pack.evidence}
    deferred = []
    multi = len(pack.candidate_causes) > 1
    for group in pack.candidate_causes:
        lines.append("候选 %s %s｜已核实证据组 %s" % (
            group["candidate_id"], group["title"], "、".join(group["evidence_ids"])))
        if any(f["metric"] == "rollback_observation" for f in group["facts"]):
            lines.append("该根会话的回滚风险已采样。分支回包后直接 render，选用此候选即可带入。")
        for fact in group["facts"]:
            # 多个候选时(v1.6.2)先列各候选自己的那条实测,佐证排到所有候选之后:摘要超长从末尾裁剪时,后面的候选不至于整条丢掉
            if multi and fact["id"] != group["candidate_id"]:
                deferred.append(fact)
            elif fact["id"] not in shown:
                lines.append("- [%s] %s" % (fact["id"], _fact_summary(fact, by_id)))
                shown.add(fact["id"])
    # 问连接数(v1.6.2):连接构成(客户端连接数、连接使用率、按状态与应用)不挂在候选上时也列,排在佐证之前、裁剪时不先丢
    for ev in (pack.evidence if _conn_asked(pack) else ()):
        if ev.source == conn_mix.MIX_SOURCE and ev.id not in shown:
            lines.append("- [%s] %s" % (ev.id, ev.summary))
            shown.add(ev.id)
    for fact in deferred:
        if fact["id"] not in shown:
            lines.append("- [%s] %s" % (fact["id"], _fact_summary(fact, by_id)))
            shown.add(fact["id"])
    for ev in pack.evidence:
        if ev.id in shown and ev.metric == "root_waiters":
            sample = _lock_sample_line(ev)
            if sample:
                lines.append("- [%s] %s" % (ev.id, sample))
    # 活跃会话按等待状态的分布(v1.6.2):不挂在哪个候选上时也列出,卡在锁以外的那一拨才看得见
    lines.extend("- [%s] %s" % (ev.id, ev.summary) for ev in pack.evidence
                 if ev.source == session_mix.WAIT_SOURCE and ev.id not in shown)
    # 备库查询被恢复冲突取消时读到的参数(v1.7.2):不挂在候选上也列,处置要写这几项的现值;再提一句分项计数
    lines.extend(standby_cancel.summary_lines(pack.evidence, shown))
    if any(group["primary_object"] == replication.STANDBY_OBJECT for group in pack.candidate_causes):
        lines.append(replication.NEXT_STEP)
    return lines


# 首诊命中已知缺陷时的提醒(v1.7.3):只在有缺陷命中时出现,不占没有缺陷的摘要字节(stdout_budget 补上这几个字节)
DEFECT_HINT = ("版本适用不等于命中，鉴别条件逐条有实测读数前不得归为该缺陷，不归因就不提；要归因在 kb_adoption.defect_verdict "
               "写结论、defect_evidence 按条号填实测编号（如 {\"1\":[\"E3\"]}）")
DEFECT_SHOWN = 3


def defect_hint(defects) -> str:
    """缺陷命中 → 「缺陷 KD-0005(确认适用)、KD-0012(疑似)：版本适用不等于命中……」。"""
    rows = [d for d in defects if isinstance(d, Mapping) and d.get("id")][:DEFECT_SHOWN]
    if not rows:
        return ""
    names = "、".join("%s(%s)" % (d["id"], d.get("label") or d.get("verdict") or "受影响") for d in rows)
    return "缺陷 %s：%s" % (names, DEFECT_HINT)


def _graph_hint(hits: dict) -> str:
    paths = hits.get("graph_paths") or ()
    if not paths:
        return ""
    parts = ["%s→%s（%s）" % (_brief(p["symptom"], 26), _brief(p["cause"], 38), _brief(p["cases"][0], 60))
             for p in paths[:2]]
    return "图谱待核 " + "、".join(parts) + "。与原文和本次实测对照，缺少区分证据时保留疑点。"


def _knowledge_line(hits: dict) -> str:
    parts = []
    if hits.get("precedents"):
        entry = hits["precedents"][0]
        anti = (" 禁忌:" + _brief("、".join(entry["anti_patterns"][:2]), 160)) if entry.get("anti_patterns") else ""
        dist = ""
        if entry.get("distinguishing_evidence"):
            dist = " 区分:" + _brief(entry["distinguishing_evidence"], 120)
        elif entry.get("historical_observation"):
            dist = " 原案现场:" + _brief(entry["historical_observation"], 110)
        conditions = _brief("；".join(entry.get("action_conditions") or []), 150)
        parts.append("先例 %s(%s)%s%s%s" % (entry["id"], entry.get("conclusion") or "?", anti, dist,
                                         (" 条件:" + conditions) if conditions else ""))
    graph = _graph_hint(hits)
    if graph:
        parts.append(graph)
    if hits.get("defects"):
        parts.append(defect_hint(hits["defects"]))
    if hits.get("rules"):
        rule = hits["rules"][0]
        rule_text = _brief(rule.get("rule") or rule.get("title") or "", 240)
        parts.append("%s规范 %s %s" % (rule.get("severity") or "", rule["id"], rule_text))
    return "知识库前置：" + " ｜ ".join(parts) if parts else ""


def _head_lines(pack: TriagePack) -> List[str]:
    """首行;分析类复合题自动延长时紧跟一行新时限(放在最前,摘要超长逐行裁剪时不会被丢掉)。"""
    win = "%s ~ %s" % (pack.eval_window.get("begin", "now"), pack.eval_window.get("end", "now"))
    head = ["实例：%s ｜ 评估：%s ｜ 首诊耗时：%.1fs" % (_brief(pack.env_summary, 220), win, pack.elapsed_s)]
    return head + ([pack.compound.notice()] if pack.compound.extended else [])


def record_suggestions(pack: TriagePack) -> List[nextrec.Suggestion]:
    """证据不足、没有候选、也没有带对象的实测异常(模板只能交 inconclusive)时:按现象列出照抄即可执行的
    record 命令,技能测到的数由 record 记进台账。只有应用活跃数突增的 CPU 问题仍需看同窗语句。其他异常优先保留实测。
    首诊已核对历史来源(语句历史、会话样本、WDR)都没覆盖所问时段时,技能读的是同样的来源,照旧收口。"""
    if pack.candidate_causes or any(ev.source in HISTORY_COVERAGE_SOURCES for ev in pack.evidence):
        return []
    seen = tpotential.anomalies(pack.evidence)
    if seen and not (all(ev.metric == winprobe.METRIC_ACTIVE_SURGE for ev in seen)
                     and re.search(r"CPU|处理器|计算负载", pack.query_text or "", re.I)
                     and nextrec.window_of(pack.eval_window)):
        return []
    sugs = nextrec.suggestions(pack.query_text, pack.eval_window, nextrec.available_skills())
    if seen:
        sugs = tuple(s for s in sugs if s.skill == nextrec.TOPSQL)
    return list(sugs)


def first_read(pack: TriagePack) -> Tuple[str, ...]:
    """仅提前执行首诊已经选定的一项只读补查。"""
    if nextrec.XID_ERROR.search(pack.query_text or ""):
        return next((s.skill_argv for s in record_suggestions(pack) if s.skill == "gaussdb-vacuum"), ())
    query = pack.query_text or ""
    if re.search(r"查询|执行计划|跑批|超时|变慢|SQL", query, re.I) and not re.search(r"CPU|内存|memory|OOM", query, re.I):
        plan = getattr(pack, "dispatch_plan", None)
        branches = plan.branches if plan and plan.mode == "single" else ()
        if len(branches) == 1:
            branch = branches[0]
            if (branch.id == "B_SQL" and branch.skill == "gaussdb-sqltune" and not branch.stdin
                    and len(branch.args) == 3 and branch.args[0] == "--session"
                    and re.fullmatch(r"[1-9][0-9]{0,19}", branch.args[-1])):
                return branch.skill, branch.args[-1]
    if re.search(r"挂着|积压|挂起|不动|没提交|未提交|事务中空闲|idle in transaction", query, re.I):
        grouped = (nextrec.HEALTH, "--include", "overview,conn,xact")
        if any(s.skill_argv == grouped for s in record_suggestions(pack)):
            return grouped
    memory = re.search(r"内存|memory|OOM", pack.query_text or "", re.I)
    if not memory and not re.search(r"CPU|处理器|计算负载", pack.query_text or "", re.I):
        return ()
    skill = nextrec.MEMANALYZE if memory else nextrec.TOPSQL
    return next((s.skill_argv for s in record_suggestions(pack) if s.skill == skill), ())


def _record_lines(pack: TriagePack, ledger_path: str, session_handle: str, script_path: str) -> List[str]:
    sugs = record_suggestions(pack)
    if not sugs:
        return []
    entry = f"python3 {script_path}" if script_path else DIAGNOSE_COMMAND
    return [RECORD_HINT, *(nextrec.command(s, entry, ledger_path, session_handle) for s in sugs)]


def _conn_asked(pack: TriagePack) -> bool:
    """连接构成这一路开没开:runtime 读原话(问连接数),巡检看现象画像(v1.7.0,switches.py)。"""
    return tswitch.resolve(pack.query_text, getattr(pack, "topics", None)).conn


def _conn_short(pack: TriagePack) -> Optional[conn_mix.Coverage]:
    """问连接数、所选候选能解释的客户端连接不到一半时的核对结果;其余情况为 None。"""
    if not _conn_asked(pack):
        return None
    cov = conn_mix.coverage(pack.evidence, pack.candidate_causes)
    return cov if cov is not None and cov.short else None


def _coverage_lines(pack: TriagePack, ledger_path: str, session_handle: str, script_path: str) -> List[str]:
    """量级核对没过时替代「下一步直接 render」:还有多少连接没解释,以及补按应用连接构成的 record 命令。"""
    cov = _conn_short(pack)
    if cov is None:
        return []
    entry = f"python3 {script_path}" if script_path else DIAGNOSE_COMMAND
    return conn_mix.coverage_lines(cov, entry, ledger_path, session_handle, nextrec.available_skills())


def render_triage_summary(
    pack: TriagePack,
    *,
    ledger_path: str = "",
    session_handle: str = "",
    script_path: str = "",
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> str:
    """渲染首诊包 stdout 摘要(严格 ≤2 KB):环境、证据 E1..En、KB 命中、停止规则与调度计划。"""
    lines = _head_lines(pack)
    from ..evidence import catalog_focus
    focus = catalog_focus.topic(pack.query_text or "")
    if focus:
        check = "源表触发事件与 tgenabled" if focus == "trigger" else "目标表 relpersistence 与异常恢复日志"
        lines.append("先核对%s。对齐启动与对象创建、修改时刻。先例须能解释本次写入缺口，"
                     "不符时在取舍中注明差异，已有证据不用再查同一案例。" % check)
    lines.extend(ev.summary for ev in pack.evidence if ev.source == winprobe.hist_xact.SCRIPT)
    plan = pack.dispatch_plan
    if plan is not None:
        lines.append("调度计划：mode=%s" % plan.mode)
        if plan.branches:
            how = ("同一步用 task 工具为每个分支指定 subagent_type=gsdb-worker，各自执行对应命令。"
                   "回包随 render 的 branch_results 提交。" if plan.mode == "fanout" else "定向查证后提交")
            lines.append(how)
            for br in plan.branches:
                if len(br.stdin.encode("utf-8")) > 320:
                    lines.append("%s %s\n标准输入取用户给出的完整 SQL。" %
                                 (br.id, branch_command(replace(br, stdin=""), plan, ledger_path)))
                else:
                    lines.append("%s %s" % (br.id, branch_command(br, plan, ledger_path)))

    stop = pack.stop_decision
    short = _coverage_lines(pack, ledger_path, session_handle, script_path)   # 问连接数:所选候选解释的连接不到一半
    if stop.code == "STOP_EXPLAINED":
        lines.extend(short or ["下一步直接 render --judgment=-。"])
    else:
        lines.append("停止评估：%s — %s" % (stop.code or "CONTINUE", stop.reason))
        lines.extend(tquiet.summary_lines(stop, pack.query_text))   # 此刻安静说明不了所问现象:先按现象取证
        records = (_record_lines(pack, ledger_path, session_handle, script_path)
                   if stop.code == "STOP_EVIDENCE_INSUFFICIENT" else [])
        if records or short:
            lines.extend(records or short)
        elif stop.code == "STOP_EVIDENCE_INSUFFICIENT" and any(ev.source in HISTORY_COVERAGE_SOURCES for ev in pack.evidence):
            lines.append("采证到此结束，下一步直接 render --judgment=- 提交下方模板。")
    # 变更概况那条带上涉及的对象(v1.7.8,change_lead):排在证据行之前,摘要超长从末尾裁剪时不先丢
    changes = tchange_lead.summary_lines(pack.evidence, pack.query_text, bool(pack.candidate_causes))
    lines.extend(changes)
    lines.extend(window_hint.lines(pack, f"python3 {script_path}" if script_path else DIAGNOSE_COMMAND, session_handle, ledger_path))
    knowledge = _knowledge_line(pack.kb_hits)
    choices = action_candidates(pack)
    if any(c.get("conditional_fallbacks") for c in choices):
        knowledge += "（另有条件后备候选，提交后交代触发条件和本次审批要求）"
    evidence = [row for row in _evidence_lines(pack) if not any(row.startswith(c.split("]")[0] + "]") for c in changes)]
    if knowledge:
        tail_len = len(_detail_command(ledger_path, session_handle, script_path).encode()) + 48
        if len("\n".join([*lines, knowledge, *evidence]).encode()) + tail_len > max_bytes:
            required = _knowledge_line({k: pack.kb_hits.get(k) for k in ("rules", "defects")})
            if required:
                lines.append(required)
            if any(c.get("conditional_fallbacks") for c in choices):
                lines.append("条件后备候选须交代触发条件和审批要求。")
            # 优先保留第一条实测及其候选标题，再安放不重复的历史线索。
            cut = next((i + 1 for i, row in enumerate(evidence) if row.startswith("- [")), len(evidence))
            lines.extend(evidence[:cut])
            evidence = evidence[cut:]
            room = max_bytes - len("\n".join(lines).encode()) - tail_len
            lines.extend(brief_candidates(pack.kb_hits, pack.evidence, byte_limit=min(256, room)))
        else:
            lines.append(knowledge)
    lines.extend(evidence)
    for choice in choices:
        act = choice["action"]
        lines.append("处置 %s（根因 %s）%s" % (choice["candidate_id"], choice["cause_candidate_id"], _brief(act["text"], 165))
                     + (MANUAL_HINT if choice.get("manual_fallback") else ""))   # 事务内空闲的根会话:内置后备(摘要限 2 KB,只点一句)

    if plan and any(br.skill == "gaussdb-sqltune" for br in plan.branches):
        lines.append("计划证据和已成立的锁链可一次提交，各挂对应处置。")
    if pack.reliability.warnings:
        lines.append("可信度提醒：" + "；".join(pack.reliability.warnings[:2]))

    if pack.skipped_items:
        lines.append("单项降级：" + "；".join(pack.skipped_items[:2]))
    return _trim_to_limit(lines, pack.detail_file, max_bytes=max_bytes,
                          ledger_path=ledger_path, session_handle=session_handle, script_path=script_path)


def _knowledge_template(pack, groups):
    precs = pack.kb_hits.get("precedents") or []
    rules = pack.kb_hits.get("rules") or []
    kb_tpl: dict = {
        "precedent_matched": None if precs else False,
        "precedent_id": str(precs[0].get("id") or "") if precs else "",
        "precedent_note": "<先核对区分证据后再改precedent_matched为true/false并写理由>" if precs else "知识库无匹配先例",
        "adopted_rule_ids": [str(r.get("id")) for r in rules if r.get("id")],
    }
    direct = {eid for group in groups for eid in group["confirm_check"]["chain_closed_ids"]}
    samples = [item for item in pack.evidence if item.id in direct]
    comparisons = lock_comparisons(samples, precs, pack)
    if comparisons and kb_tpl["precedent_id"] in {c["case_id"] for c in comparisons}:
        from ..evidence import kb_policy

        observed = comparisons[0]["observed"]
        kb_tpl.update(precedent_matched=False, precedent_note="", not_adopted_reason=observed,
                      rejected_precedent_evidence_ids=list(dict.fromkeys(c["evidence_id"] for c in comparisons)),
                      adopted_rule_ids=[r["id"] for r in rules if r.get("id")
                                        and not kb_policy._refuted(r, samples, observed, samples)])
    return kb_tpl


def _db_normal_template(pack: TriagePack, kb_tpl: dict) -> dict:
    """关键指标只用此刻 / 所问时段的已证实实测,累计榜不充数(normal_metrics);
    一条都没有就不下「数据库侧正常」的结论,改交 inconclusive 并写明缺口。"""
    metrics = normal_metrics.current(pack.evidence)
    if not metrics:
        return {"status": "inconclusive", "kb_adoption": kb_tpl, "inconclusive": {
            "confirmed_so_far": "首诊未获得可定位原因的实测记录", "missing_evidence": normal_metrics.MISSING, "next_step": "",
        }}
    return {"status": "db_normal", "kb_adoption": kb_tpl, "db_normal": {
        "summary": "在本次采样范围内未发现数据库侧瓶颈", "key_metrics": list(metrics), "handoff_direction": "",
    }}


def build_judgment_template(pack: TriagePack) -> dict:
    """生成可直接提交的判断模板，采用首诊记录的实测证据编号、停止规则与知识库命中。"""
    groups = pack.candidate_causes
    kb_tpl = _knowledge_template(pack, groups if pack.stop_decision.code not in (
        "STOP_DB_NORMAL", "STOP_EVIDENCE_INSUFFICIENT") else ())
    if pack.stop_decision.code == "STOP_DB_NORMAL":
        return _db_normal_template(pack, kb_tpl)
    if not groups or pack.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT":
        # 判缺证、但台账里有带对象的实测异常(如所问时段某应用活跃会话激增):给潜在根因骨架,缺口写进 missing
        drafted = tpotential.template(pack.evidence, kb_tpl)
        if drafted:
            return drafted
        coverage = next((ev for source in HISTORY_COVERAGE_SOURCES for ev in pack.evidence if ev.source == source), None)
        if coverage:
            if coverage.source == "triage.lock_history_coverage":
                unflushed = "尚未落进 gs_asp" in coverage.summary
                missing = ("主因是活跃会话样本还在内存里、尚未落进 gs_asp 历史表，且生产环境禁止查询 ASP 内存视图"
                           if unflushed else coverage.summary)
                return {"status": "inconclusive", "kb_adoption": kb_tpl, "inconclusive": {
                    "confirmed_so_far": coverage.summary,
                    "missing_evidence": missing,
                    "next_step": LOCK_HISTORY_FOLLOWUP if unflushed else LOCK_HISTORY_NO_FLUSH_FOLLOWUP,
                }}
            return {"status": "inconclusive", "kb_adoption": kb_tpl, "inconclusive": {
                "confirmed_so_far": coverage.summary.split("。")[0], "missing_evidence": WINDOW_EVIDENCE_GAP,
                "next_step": WINDOW_FOLLOWUP,
            }}
        known = next((ev.summary for source in ("triage.sql_window_current", "triage.time_model")
                      for ev in pack.evidence if ev.source == source and ev.confirmed and ev.kind == "measured"), "")
        return {"status": "inconclusive", "kb_adoption": kb_tpl, "inconclusive": {
            "confirmed_so_far": known or "首诊未获得可定位原因的实测记录",
            "missing_evidence": pack.stop_decision.reason if pack.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT" else "缺少能把对象与所问现象相连的故障时段记录",
            "next_step": "",
        }}
    roots, actions, urgent = [], [], []
    choices = action_candidates(pack)
    for i, group in enumerate(groups, 1):
        rid = "RC%d" % i
        roots.append({
            "id": rid, "candidate_id": group["candidate_id"], "title": group["title"], "primary_object": group["primary_object"],
            "impact": "", "app_view": "", "db_mechanism": group["title"], "evidence_ids": group["evidence_ids"],
            "confirm_check": group["confirm_check"],
        })
        first, stop_bleed = _root_choices(choices, group["candidate_id"])
        if first:
            actions.append({"root_cause_id": rid, "candidate_id": first["candidate_id"]})
        # 直接等根会话的是排队中的排他 DDL 时,先取消它的那条(candidates 标 queued_ddl)排在根会话止血前面
        queued = [row for row in choices if row["cause_candidate_id"] == group["candidate_id"] and row.get("queued_ddl")]
        urgent += [{"root_cause_id": rid, "candidate_id": row["candidate_id"]} for row in (*queued, stop_bleed, first) if row]
    if any(group.get("missing") for group in groups):
        # 有候选按本次实测只能作潜在根因(如备库回放落后:写入大户在主库上),整份按潜在根因写,缺口原样写进 missing
        for root, group in zip(roots, groups):
            root["missing"] = group.get("missing", "")
        return {"status": "potential", "root_causes": roots, "kb_adoption": kb_tpl, "actions": actions}
    confirmed = {"status": "confirmed", "root_causes": roots, "kb_adoption": kb_tpl, "actions": urgent}
    return as_inspection_potential(confirmed) if _inspection(pack) else confirmed


def _inspection(pack: TriagePack) -> bool:
    return getattr(pack, "topics", None) is not None


def as_inspection_potential(tpl: Mapping) -> dict:
    """巡检里的 confirmed 模板改成 potential:每个根因补 missing(已有的不改),处置不动。其余状态原样。"""
    if tpl.get("status") != "confirmed":
        return dict(tpl)
    roots = [{**r, "missing": r.get("missing") or INSPECT_MISSING} for r in tpl.get("root_causes") or ()]
    return {**tpl, "status": "potential", "root_causes": roots}


def inspect_title(title: str) -> str:
    """巡检按潜在根因预填时的模板标题:原标题换成 INSPECT_SUBMIT_TITLE,「先执行…」这类标题末尾补半句。"""
    if title == SUBMIT_TITLE:
        return INSPECT_SUBMIT_TITLE
    return title[:-1] + INSPECT_TITLE_NOTE + "）" if title.endswith("）") else title


def _stop_bleed(row: Mapping) -> bool:
    action = row.get("action") or {}
    return action.get("priority") == "P0" and action.get("role") != "根治"


def _root_choices(choices: Sequence[Mapping], cause_id: str) -> Tuple[Optional[Mapping], Optional[Mapping]]:
    """(首选处置, 首选之外的 P0 止血)。已确证根因的默认模板两条都带:首选只是复查时,照抄提交也不丢止血(止血排前,裁剪先留)。"""
    rows = [row for row in choices if row["cause_candidate_id"] == cause_id]
    first = rows[0] if rows else None
    stop_bleed = next((row for row in rows if _stop_bleed(row)), None)
    return first, (None if stop_bleed is first else stop_bleed)


def render_command(ledger_path: str = "", session_handle: str = "", script_path: str = "") -> str:
    """提交判断的命令首行(其后接判断 JSON 和单独一行的 JSON 结束标记)。

    知道本脚本的实际路径时写实际路径(与「查明细」那条命令同一写法),不知道才用技能目录环境变量。
    """
    entry = f"python3 {script_path}" if script_path else DIAGNOSE_COMMAND
    session = f" --session {session_handle}" if session_handle else ""
    return f"{entry} render{session} --ledger {ledger_path or '<本次台账>'} --judgment=- <<'JSON'"


def plan_branch_command(ledger_path: str = "", session_handle: str = "", script_path: str = "") -> str:
    """查某条语句计划的 plan-branch 命令(句柄、台账与 render 命令同一写法,能填就填;语句号留给模型换)。"""
    entry = f"python3 {script_path}" if script_path else DIAGNOSE_COMMAND
    session = f" --session {session_handle}" if session_handle else ""
    return f"{entry} plan-branch{session} --ledger {ledger_path or '<本次台账>'} <sql_id>"


def no_candidate_hint(ledger_path: str = "", session_handle: str = "", script_path: str = "", *,
                      sql: bool = True) -> str:
    """没有候选时的交法说明。sql:台账里有语句实测(可查计划)时带一条照抄可执行的 plan-branch 命令;
    没有时不提 plan-branch(提了也无从查起,还挤占摘要的字节)。"""
    plan = PLAN_BRANCH_HINT.format(command=plan_branch_command(ledger_path, session_handle, script_path)) if sql else ""
    return NO_CANDIDATE_HINT.format(plan=plan)


def _has_sql(items: Sequence) -> bool:
    """台账 / 首诊证据里有没有语句实测(category = sql,如累计榜、窗口增量、正在跑的长语句;或计划技能记的证据)。"""
    return any(getattr(item, "category", "") == "sql" or str(getattr(item, "source", "")).startswith("sqltune.")
               for item in items)


def _wait_title(pack: TriagePack) -> str:
    """首诊模板还不该直接交时的标题:调度计划还有待跑分支(停止评估是 CONTINUE),停止评估写着必须先做的下一步
    (登录备库再首诊等,v1.6.2),此刻安静说明不了原话点名的对象、数据、计划、报错类现象(quiet_scope,v1.7.2),
    或问连接数时所选候选解释的连接不到一半。可以直接交时返回空串(用原标题)。"""
    plan, stop = pack.dispatch_plan, pack.stop_decision
    if plan is not None and plan.branches and not stop.should_stop:
        planned = any(br.skill == tpending.PLAN_SKILL for br in plan.branches)
        return PLAN_PENDING_TITLE if planned else BRANCH_PENDING_TITLE
    if not stop.should_stop and tbudget.RULE_NEXT_STEP_FIRST in stop.triggered_rules:
        return NEXT_STEP_TITLE
    if tquiet.title(stop):
        return tquiet.title(stop)
    return CONN_SHORT_TITLE if _conn_short(pack) is not None else ""


def submission_block(template: Mapping, ledger_path: str = "", session_handle: str = "", *,
                     title: str = SUBMIT_TITLE, hints: Sequence[str] = (), script_path: str = "") -> str:
    """照抄即可执行的提交块:说明、标题、render 命令、判断 JSON、结束标记。"""
    tpl_json = json.dumps(template, ensure_ascii=False, separators=(",", ":"))
    lines = [*hints, title + "：", render_command(ledger_path, session_handle, script_path), tpl_json, "JSON"]
    return "\n".join(lines) + "\n"


def _kb_sample(kb_hits: Mapping) -> dict:
    precs = (kb_hits or {}).get("precedents") or []
    rules = [str(r.get("id")) for r in (kb_hits or {}).get("rules") or [] if isinstance(r, Mapping) and r.get("id")]
    if precs and isinstance(precs[0], Mapping):
        return {"precedent_matched": None, "precedent_id": str(precs[0].get("id") or ""),
                "precedent_note": "<写实测同异>", "adopted_rule_ids": rules}
    return {"adopted_rule_ids": rules} if rules else {}


def _pending_title(pending: Sequence[str]) -> str:
    """plan-branch 回包里首诊还派了别的分支时的模板标题(pending.other_branches);没有时用原标题。"""
    if not pending:
        return SUBMIT_TITLE
    return "判断模板（先收齐 %s 分支的回包、放进判断的 branch_results，再执行提交；时限不够时才只交本模板）" % "、".join(pending)


def ledger_submission(ledger, ledger_path: str, session_handle: str = "", choices: Sequence[Mapping] = (),
                      script_path: str = "", pending: Sequence[str] = ()) -> str:
    """按台账当前的候选(含分支合入的计划证据)给出照抄即可提交的判断;没有候选或处置编号时写清怎么交。

    样例先在本地过一遍证据门:候选按现有实测确证不了(缺量级、时间等条件)时,样例改按潜在根因写,免得照抄就被退回。
    pending:首诊调度计划里还没收齐的其他分支编号,有时标题改为先收齐这些分支。
    """
    from ..evidence.submission import prepare_submission

    title = _pending_title(pending)
    roots = candidate_causes(ledger.items, query_text=ledger.query_text, eval_window=ledger.eval_window,
                             topics=getattr(ledger, "topics", None))
    drafted = _drafted_potential(ledger) if not roots else None
    if drafted is not None:   # 没有候选、但有带对象的实测异常(如换计划又单次变慢的语句):与首诊回执同一份潜在根因
        heads = "；".join(r.get("title", "") for r in drafted["root_causes"])
        hints = ["首诊实测只能指向潜在根因（%s）：照抄提交，或按实测改写；补到能确证的实测后再改交 confirmed。" % heads]
        title = inspect_title(title) if getattr(ledger, "is_inspect", False) else title
        return submission_block(drafted, ledger_path, session_handle, title=title, hints=hints, script_path=script_path)
    if not roots:
        return submission_block({"status": "inconclusive"}, ledger_path, session_handle, title=title,
                                hints=(no_candidate_hint(ledger_path, session_handle, script_path,
                                                         sql=_has_sql(ledger.items)),),
                                script_path=script_path)
    actions, bare = [], []
    for i, root in enumerate(roots, 1):
        first = next((c for c in choices if c["cause_candidate_id"] == root["candidate_id"]), None)
        if first:
            actions.append({"root_cause_id": "RC%d" % i, "candidate_id": first["candidate_id"]})
        else:
            bare.append(root["candidate_id"])
    ids = "、".join(r["candidate_id"] for r in roots)
    sample = {"status": "confirmed", "root_causes": [{"candidate_id": r["candidate_id"], "db_mechanism": r["title"]}
                                                     for r in roots], "actions": actions}
    kb = _kb_sample(ledger.kb_hits)
    if kb:
        sample["kb_adoption"] = kb
    hints = ["可选根因编号：%s。db_mechanism 按实测改写，能确证几个就留几个；确证不了改交 potential 并写 missing。" % ids]
    if getattr(ledger, "is_inspect", False):   # 巡检台账:首诊候选按潜在根因预填(同 build_judgment_template)
        sample = {**sample, "status": "potential", "root_causes": [
            {"candidate_id": r["candidate_id"], "missing": r.get("missing") or INSPECT_MISSING} for r in roots]}
        hints = ["可选根因编号：%s。首诊候选按潜在根因预填：补到库外来源并在 evidence_ids 引用后把 status 改成 confirmed。"
                 % ids]
        title = inspect_title(title)
        checked = None
    elif any(r.get("missing") for r in roots):
        sample = {**sample, "status": "potential", "root_causes": [
            {"candidate_id": r["candidate_id"], **({"missing": r["missing"]} if r.get("missing") else {})} for r in roots]}
        hints = ["可选根因编号：%s。按本次实测只能作潜在根因，missing 写着还差哪项实测。" % ids]
        checked = None
    else:
        checked = prepare_submission(ledger, sample).result
    if checked is not None and not checked.ok and all(v.rule.startswith("gate2.") for v in checked.violations):
        # 例如只有执行计划:能说明机制,证明不了它对所问现象的量级和时间。缺的条件原样写进 missing。
        gaps = _brief("；".join(dict.fromkeys(v.message for v in checked.violations)), 200)
        sample = {**sample, "status": "potential", "root_causes": [
            {"candidate_id": r["candidate_id"], "missing": gaps} for r in roots]}
        hints = ["可选根因编号：%s。按本次实测还确证不了，样例按潜在根因写，missing 是证据门指出的缺口；"
                 "补到这些实测后再改交 confirmed。" % ids]
    if bare:
        hints.append("根因 %s 本次没有可选的处置编号：actions 里不挂它，不要自编编号。" % "、".join(bare))
    return submission_block(sample, ledger_path, session_handle, title=title, hints=hints, script_path=script_path)


def _drafted_potential(ledger) -> Optional[dict]:
    """台账没有候选、但有换计划又单次变慢的语句时的潜在根因样例(potential.template,与首诊回执同一份);
    只认这一种落点,其余照旧给 inconclusive(诊断的提交块不变)。本地过不了证据门就不给。"""
    from ..evidence.submission import prepare_submission

    tpl = tpotential.template(ledger.items, {}) if window_sql.shift_items(ledger.items) else None
    if tpl is None:
        return None
    sample = {"status": "potential", "root_causes": [_compact_potential(r) for r in tpl["root_causes"]],
              "actions": tpl["actions"]}
    return sample if prepare_submission(ledger, sample).result.ok else None


def _compact_potential(root: Mapping) -> dict:
    """紧凑模板里的潜在根因:来自候选的写候选编号;首诊据时段实测拟的(没有候选)写标题、对象、证据编号。"""
    if root.get("candidate_id"):
        return {"candidate_id": root["candidate_id"], **({"missing": root["missing"]} if root.get("missing") else {})}
    return {key: root[key] for key in ("title", "primary_object", "evidence_ids", "missing") if root.get(key)}


def render_judgment_template(pack: TriagePack, ledger_path: str = "", *, compact: bool = False, max_bytes: int = 700,
                             session_handle: str = "", script_path: str = "") -> str:
    """渲染附在 `diagnose.py triage` 末尾的紧凑判断模板说明（引导一次过证据门并获取写作素材）。"""
    ev_ids = [ev.id for ev in pack.evidence if ev.id]
    ev_hint = ",".join(ev_ids) if ev_ids else "无(应填status=inconclusive)"
    tpl = build_judgment_template(pack)
    if compact:
        kb = tpl["kb_adoption"]
        compact_tpl = {"status": tpl["status"]}
        if tpl["status"] == "inconclusive" and any(ev.source in HISTORY_COVERAGE_SOURCES for ev in pack.evidence):
            compact_tpl["inconclusive"] = tpl["inconclusive"]
        if tpl["status"] == "confirmed":
            compact_tpl["root_causes"] = [
                {"candidate_id": root["evidence_ids"][0], "db_mechanism": root["db_mechanism"]} for root in tpl["root_causes"]]
            compact_tpl["actions"] = tpl["actions"]
        elif tpl["status"] == "potential":
            compact_tpl["root_causes"] = [_compact_potential(root) for root in tpl["root_causes"]]
            compact_tpl["actions"] = tpl["actions"]
        if kb["precedent_id"] or kb["adopted_rule_ids"]:
            compact_tpl["kb_adoption"] = (kb if kb.get("rejected_precedent_evidence_ids") else
                                          {**kb, "precedent_note": "<写实测同异>"} if kb["precedent_id"] else
                                          {"adopted_rule_ids": kb["adopted_rule_ids"]})
        tpl = compact_tpl
    tpl_json = json.dumps(tpl, ensure_ascii=False, separators=(",", ":"))
    led_arg = ledger_path or "<台账>"
    if compact:
        prefilled = _inspection(pack) and tpl["status"] == "potential" and bool(pack.candidate_causes)
        title = INSPECT_SUBMIT_TITLE if prefilled else SUBMIT_TITLE
        if len((title + tpl_json).encode("utf-8")) > max_bytes:
            if tpl.get("root_causes"):
                tpl["root_causes"] = tpl["root_causes"][:1]
                tpl["actions"] = [act for act in tpl["actions"] if act["root_cause_id"] == "RC1"][:1]
            title = TRIMMED_TITLE
            tpl_json = json.dumps(tpl, ensure_ascii=False, separators=(",", ":"))
            if len((title + tpl_json).encode("utf-8")) > max_bytes:
                tpl.pop("kb_adoption", None)
        title = _wait_title(pack) or title     # 模板内容按原标题的预算裁剪,标题只换说法
        title = inspect_title(title) if prefilled and title != INSPECT_SUBMIT_TITLE else title
        bare = tpl["status"] == "inconclusive" and "inconclusive" not in tpl and not pack.candidate_causes
        # 摘要在让先跑 record 时那就是下一步,不再给 plan-branch 命令(省下字节留给 record 命令)
        sql = bare and _has_sql(pack.evidence) and not (pack.stop_decision.code == "STOP_EVIDENCE_INSUFFICIENT"
                                                       and _record_lines(pack, ledger_path, session_handle, script_path))
        hints = (no_candidate_hint(ledger_path, session_handle, script_path, sql=sql),) if bare else ()
        return submission_block(tpl, ledger_path, session_handle, title=title, hints=hints, script_path=script_path)
    lines = [
        "判断模板（证据编号取自上方核心证据 [%s]；已确证核心根因有几个就在 root_causes 写几个，提交 `diagnose.py render --ledger %s --judgment -` 校验拿写作素材，再用自然语言写最终回答）：" % (ev_hint, led_arg),
        tpl_json,
        "备选出口：数据库无责用 status=db_normal(填 db_normal.{summary,key_metrics,handoff_direction})；"
        "确证不了但有实测依据用 status=potential(root_causes 按可能性 1–3 个，各填 missing 写还差什么，可挂 P0/P1)；"
        "连实测依据都没有用 status=inconclusive(填 inconclusive.{confirmed_so_far,missing_evidence,next_step}，禁 P0/P1)。",
    ]
    return "\n".join(lines) + "\n"


def stdout_budget(pack: TriagePack) -> int:
    """首诊 stdout 的字节上限:一个候选 2 KB;每多一种来源的候选多给一段,封顶 MAX_MULTI_BYTES。
    同一种来源的多个候选(如多个锁源头)摘要逐条列出就够,不加预算。"""
    sources = {ev.id: ev.source for ev in pack.evidence}
    kinds = {sources.get(str(c.get("candidate_id")), str(c.get("candidate_id"))) for c in pack.candidate_causes}
    # 没有候选、模板交 potential 时(v1.6.2):模板引用的每条支撑实测各加一段,原文都要在摘要里看得到
    cited = () if pack.candidate_causes else tpotential.cited(pack.evidence)
    # 停止评估点名的证据(如下一步要登录的备库别名)也各加一段(v1.6.2):它排在证据最前,预算不够会整条裁掉
    named = () if pack.candidate_causes else [eid for eid in _stop_refs(pack) if eid not in cited]
    extra = max(0, len(kinds) - 1, max(0, len(cited) - 1) + len(named)) * EXTRA_PER_CANDIDATE_BYTES
    # 自动清理根候选写了两种机制(v1.6.2):标题在候选行与判断模板里各出现一次,多出的字节补上,不挤掉证据行
    extra += 2 * sum(vacuum_root.widened_bytes(str(c.get("title") or "")) for c in pack.candidate_causes)
    # 此刻安静说明不了所问现象时(quiet_scope,v1.7.2):多出的那句下一步与换过的标题补上字节,不挤掉证据行
    stop = getattr(pack, "stop_decision", None)
    quiet = (*tquiet.summary_lines(stop, getattr(pack, "query_text", "")), tquiet.title(stop))
    extra += sum(len(line.encode("utf-8")) for line in quiet)
    # 命中已知缺陷时知识库前置行多出的那句提醒(v1.7.3):补上字节,不挤掉证据行
    extra += len(defect_hint((getattr(pack, "kb_hits", None) or {}).get("defects") or ()).encode("utf-8"))
    extra += len(_graph_hint(getattr(pack, "kb_hits", None) or {}).encode("utf-8"))
    # 变更概况那条带上涉及的对象(v1.7.8):多出的字节补上,不挤掉证据行
    extra += sum(len(line.encode("utf-8")) + 1 for line in tchange_lead.summary_lines(
        getattr(pack, "evidence", ()), getattr(pack, "query_text", ""), bool(pack.candidate_causes)))
    return min(MAX_MULTI_BYTES, MAX_SUMMARY_BYTES + extra)


def render_triage_stdout(
    pack: TriagePack,
    ledger_path: str = "",
    *,
    session_handle: str = "",
    script_path: str = "",
    max_bytes: Optional[int] = None,
) -> str:
    """统一渲染 `diagnose.py triage` 完整 stdout(摘要 + 台账路径 + 判断模板),严格控制在 max_bytes 内(默认 stdout_budget)。"""
    return triage_stdout_parts(pack, ledger_path, session_handle=session_handle, script_path=script_path,
                               max_bytes=max_bytes)[0]


def triage_stdout_parts(
    pack: TriagePack,
    ledger_path: str = "",
    *,
    session_handle: str = "",
    script_path: str = "",
    max_bytes: Optional[int] = None,
) -> Tuple[str, str]:
    """返回(完整 stdout, 末尾的提交块原文)。提交块同时随首诊回执的 submission 字段交给诊断轮插件,两处逐字相同。"""
    max_bytes = max_bytes or stdout_budget(pack)
    led_line = ("台账文件：%s\n" % ledger_path) if ledger_path else ""
    tpl_budget = 960 if any(ev.source in HISTORY_COVERAGE_SOURCES for ev in pack.evidence) else 700
    tpl_block = render_judgment_template(pack, ledger_path, compact=True, max_bytes=tpl_budget,
                                         session_handle=session_handle, script_path=script_path)
    tail = led_line + tpl_block
    tail_bytes = len(tail.encode("utf-8"))
    summary_budget = max(256, max_bytes - tail_bytes - 4)
    summary_txt = render_triage_summary(
        pack, ledger_path=ledger_path, session_handle=session_handle, script_path=script_path, max_bytes=summary_budget,
    ).rstrip()
    combined = summary_txt + "\n" + tail
    if len(combined.encode("utf-8")) <= max_bytes:
        return combined, tpl_block
    # 极端超长路径兜底:提交块要整段照抄执行,只截摘要,保住台账路径与提交块(结束标记不能被截掉)
    keep = max(0, max_bytes - tail_bytes - 5)
    head = summary_txt.encode("utf-8")[:keep].decode("utf-8", errors="ignore").rstrip()
    return head + "…\n" + tail, tpl_block
