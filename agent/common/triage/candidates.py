"""从同一次台账的已核实记录分组，选择键就是该原因的直接证据编号。"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path

from ..kb import types as kbtypes
from ..sqlqualify import comparison_tokens
from ..timeline import TZ_SHANGHAI, parse_ts
from .dispatch import explicit_select
from . import cpu_rank, replication, running_sql, runtime_plan
from .history import SOURCE as HISTORICAL_LOCK
from .knowledge import current_source, fallback_options, root_state


_PAST_WINDOW = re.compile(
    r"昨(?:日|天|晚|夜|晨|早)|前天|上(?:周|星期|个月|月)|刚才|当时|故障时段|"
    r"\d{1,2}[:：]\d{2}\s*(?:至|到|[-~～—])\s*\d{1,2}[:：]\d{2}|"
    r"\d{4}[-年]\d{1,2}[-月]\d{1,2}|\b(?:yesterday|last night)\b", re.I,
)
_ONGOING = re.compile(r"一直到现在|至今仍|目前仍|现在(?:仍|还|依然)|直到现在|此刻仍")
_RELATION = r"[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*"
_QUALIFIED_TABLE = re.compile(r"\b(?:from|update|into|join|table)\s+(" + _RELATION + ")", re.I | re.ASCII)
_NAMED_RELATION = re.compile(r"(?<![a-z0-9_$.])" + _RELATION + r"(?![a-z0-9_$.])", re.I | re.ASCII)
_LOCK_SYMPTOM = re.compile(r"阻塞|持锁|锁等待|卡住|卡顿|排队|\bblock(?:ed|ing)?\b", re.I)
_WRITE_OR_LOCK = re.compile(r"更新|写入|下单|事务|锁链|持锁|锁等待|\bupdate\b", re.I)


def historical_question(query_text):
    return bool(_PAST_WINDOW.search(query_text) and not _ONGOING.search(query_text))


def fact_question(query_text):
    if re.search(r"变慢|超时|卡[顿住死]|阻塞|原因|调优|异常|并行|慢\s*SQL|故障|压力|激增|飙升", query_text, re.I):
        return False
    return bool(re.search(r"(?:什么|哪个|多少|查询|查看|告诉我).{0,6}版本|版本.{0,6}(?:多少|是什么)|"
                          r"数据库版本|当前版本|版本号|主备角色|登录账号|登录用户|"
                          r"是主库还是备(?:库|机)|当前(?:库名|数据库名|会话号).{0,8}(?:多少|什么)|"
                          r"支持哪些(?:功能|技能)|有哪些(?:功能|技能)", query_text))


def question_class(query_text):
    """问题类别(v1.6.1):有标准答案可查的短问题(版本、主备、账号、能力清单)是搜索类,其余诊断问题是分析类。"""
    from .budget import QUESTION_ANALYSIS, QUESTION_SEARCH
    return QUESTION_SEARCH if fact_question(query_text or "") else QUESTION_ANALYSIS


def lock_question_text(question):
    """更新阻塞与另一条慢查询分别查证，仅用前一现象指定的对象匹配阻塞链。"""
    sql = explicit_select(question)
    if sql:
        parts = re.split(r"[，,；;。]|\bbut\b|另一边|另一路", question.replace(sql, ""), flags=re.I)
        write_issues = [s for s in parts if _LOCK_SYMPTOM.search(s) and _WRITE_OR_LOCK.search(s)]
        if write_issues and any("查询" in s or "报表" in s or "SQL" in s.upper() for s in parts if s not in write_issues):
            return "，".join(write_issues)
    return question


def _question_tables(question):
    return {m[1].lower() for m in _QUALIFIED_TABLE.finditer(question)} or {
        m[0].lower() for m in _NAMED_RELATION.finditer(question)}


def _fact(item):
    return {k: getattr(item, k) for k in ("id", "summary", "metric", "value", "baseline", "contribution_pct")}


def _candidate(item, title, primary_object, magnitude=(), context=()):
    magnitude = magnitude or [item]
    group = {ev.id: ev for ev in [item, *magnitude, *context]}
    return {
        "candidate_id": item.id, "title": title, "primary_object": primary_object,
        "evidence_ids": list(group),
        "confirm_check": {
            "exists_ids": [item.id], "time_match_ids": [item.id],
            "magnitude_ids": [ev.id for ev in magnitude], "chain_closed_ids": [item.id],
        },
        "facts": [_fact(ev) for ev in group.values()],
    }


def _lock_candidate(item, shares, settings, risks):
    if item.metric == "lock_cycle":
        return _candidate(item, "阻塞链形成环形等待", "阻塞链")
    if item.metric not in ("root_waiters", ""):
        return None
    obj = item.objects[0] if item.objects else ""
    primary = ("pid=" + obj) if obj.isdigit() else obj
    title = "空闲事务持锁阻塞后续请求" if root_state(item) == "idle in transaction" else "根会话持锁阻塞后续请求"
    related_shares = [s for s in shares if set(s.objects).intersection(item.objects)]
    related_risks = [r for r in risks if primary in r.objects and isinstance(r.value, dict)
                     and str(r.value.get("pid")) == obj and str(r.value.get("sessionid")) in item.objects]
    return _candidate(item, title, primary, magnitude=related_shares, context=[*settings, *related_risks[-1:]])


def _plan_title(summary):
    # 用户 SQL 或索引定义也可能含有算子名称，只认计划段。
    plan = re.split(r"(?:估算|实际)执行计划[：:]", summary, maxsplit=1)
    if len(plan) != 2:
        return ""
    ops = plan[1].split("已核对索引目录", 1)[0]
    if re.search(r"\b(?:Seq Scan|CStore Scan)\b", ops, re.I):
        return "指定查询的计划使用全表扫描"
    if re.search(r"\bSort\b", ops):
        return "指定查询的计划需要排序"
    return ""


def _replication_candidate(item, rows, query_text):
    """备库:回放落后只能作潜在根因(写入大户在主库);主库:日志用量遥遥领先的会话,配日志生成速度与备库落后。"""
    if replication.candidate_kind(item, query_text) == "standby":
        return {**_candidate(item, replication.STANDBY_TITLE, replication.STANDBY_OBJECT),
                "missing": replication.STANDBY_MISSING}
    rate, lag = replication.writer_support(rows)
    if not rate or not lag:
        return None
    return _candidate(item, replication.WRITER_TITLE, "pid=" + item.objects[0], magnitude=[item, *rate[-1:]],
                      context=lag[-1:])


def candidate_causes(items, *, query_text="", eval_window=None):
    """供首诊与提交判断共用。累计排行、变更次数、空闲计数和参数本身不能建立因果链。"""
    if fact_question(query_text):
        return []
    rows = [it for it in items if it.id and it.kind == "measured" and it.confirmed]
    past = historical_question(query_text) or (eval_window or {}).get("mode") == "window"
    locks = [it for it in rows if it.source == "triage.lock_chain"]
    shares = [it for it in rows if it.metric == "realtime_lock_wait_ratio_pct"] if len(locks) == 1 else []
    settings = [it for it in rows if it.source == "env.profile" and it.metric == "lockwait_timeout_seconds"]
    risks = [it for it in rows if it.source == "confirm.xact_rollback_risk" and it.metric == "rollback_observation"]
    lock_text = lock_question_text(query_text)
    lock_tables = _question_tables(lock_text)
    query_tables = _question_tables(explicit_select(query_text) or query_text)
    found = []
    for item in rows:
        objects = {str(o).lower() for o in item.objects}
        requested_tables = lock_tables if item.source in ("triage.lock_chain", HISTORICAL_LOCK) else query_tables
        if requested_tables and not requested_tables.intersection(objects):
            continue
        candidate = None
        if item.source == HISTORICAL_LOCK and item.metric == "historical_root_waiters" and item.objects and eval_window:
            begin, end, observed = (parse_ts(v) for v in (eval_window.get("begin"), eval_window.get("end"), item.ts))
            if begin and end and observed and begin <= observed <= end:
                candidate = _candidate(item, "故障时段持锁会话阻塞后续请求", "会话 " + item.objects[0])
        elif item.source == "triage.lock_chain" and not past:
            if not re.search(r"\bselect\b", query_text, re.I) or _LOCK_SYMPTOM.search(query_text):
                candidate = _lock_candidate(item, shares, settings, risks)
        elif item.source == "sqltune.plan" and item.metric == "observed_plan" and item.objects and not past:
            title = _plan_title(item.summary)
            if title:
                candidate = _candidate(item, title, "、".join(item.objects))
        elif (item.source == running_sql.SOURCE and item.metric == running_sql.METRIC and item.objects
              and item.objects[0].isdigit() and not past and running_sql.relevant(query_text)):
            plans = [it for it in rows if it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1]]
            candidate = _candidate(item, running_sql.CANDIDATE_TITLE, "pid=" + item.objects[0], context=plans[-1:])
        elif item.source == cpu_rank.SESSION_SOURCE and item.objects and not past and cpu_rank.relevant(query_text):
            candidate = _candidate(item, cpu_rank.CANDIDATE_TITLE, "SQL " + item.objects[0],
                                   context=[it for it in rows if it.source == cpu_rank.CONTRAST_SOURCE][-1:])
        elif not past and replication.candidate_kind(item, query_text):
            candidate = _replication_candidate(item, rows, query_text)
        elif item.source == "triage.sql_delta" and item.metric in ("sql_calls_surge", "sql_new_load"):
            if item.objects and not re.search(r"单次|接口慢|请求慢", query_text):
                title = "语句调用增加，推高窗口内累计耗时" if item.metric == "sql_calls_surge" else "新增业务语句贡献窗口内耗时增量"
                candidate = _candidate(item, title, "SQL " + item.objects[0])
        if candidate:
            found.append(candidate)
    return found


def _action(item, target, kind, text, verify, risk, *, executor="DBA", priority="P1", approval="不需要", role=""):
    from ..evidence.schema import ActionItem

    return ActionItem(priority=priority, owner="app" if executor == "应用侧" else "dba", kind=kind,
                      executor=executor, approval=approval, text=text, target=target, evidence_ids=(item.id,),
                      manual=True, verify=verify, risk_reason=risk, why=_action_basis(item),
                      role=role or {"P0": "止血", "P1": "优化", "P2": "复查"}[priority])


def _action_basis(item):
    if item.source == "sqltune.plan":
        return _plan_title(item.summary)
    if item.source == "triage.sql_delta":
        return "这条语句的调用量及累计耗时已与基线窗口作过对照。"
    if item.source == running_sql.SOURCE:
        return "该语句在本次连续采样中一直在执行，等待以磁盘读写为主。"
    if item.source == replication.WRITER_SOURCE:
        return replication.WRITER_BASIS
    if item.source == cpu_rank.SESSION_SOURCE:
        return cpu_rank.BASIS
    return "阻塞链已采到环形等待。" if item.metric == "lock_cycle" else "该会话位于本次实测阻塞链的根部。"


def _lock_action(item):
    if item.value is not None and (not isinstance(item.value, (float, int)) or item.value <= 0):
        return None
    if item.metric == "lock_cycle":
        return _action(item, "阻塞链", "复查观察", "采集环内各事务已持有和正在等待的锁，核对它们的加锁次序。",
                       "按相同业务路径复查阻塞链是否再次成环。", "环可能在下次采样前解除，需保留本次锁链。", priority="P2")
    if not item.objects or not item.objects[0].isdecimal():
        return None
    target = "pid=" + item.objects[0]
    app = item.objects[1] if len(item.objects) > 1 else ""
    owner = (app + " 的应用负责人" if app not in ("lock", "-") and re.fullmatch(r"[a-z][a-z0-9_-]*", app, re.I)
             else "应用负责人")
    if root_state(item) == "idle in transaction":
        text = f"由{owner}核对持锁会话 {target} 对应的业务请求，确认业务结果后提交或回滚该事务。"
    else:
        text = f"请{owner}核对持锁会话 {target} 的业务请求进度，在事务正常收尾时释放所持的锁。"
    return _action(item, target, "应用侧处理", text, "复查该会话的阻塞链是否消失、原先排队的请求能否完成。",
                   "回滚会撤销未提交的修改，须由业务负责人确认事务结果。", executor="应用侧",
                   priority="P0", approval="需要且待审批")


def _plan_action(item, query):
    from ..evidence import grounding

    if len(item.objects) != 1 or not re.fullmatch(_RELATION, item.objects[0], re.I | re.ASCII):
        return None
    table = item.objects[0]
    sql, sep, plan = item.summary.partition("。")
    requested = explicit_select(query)
    if requested and (not sep or comparison_tokens(sql.removeprefix("本次语句 ")) != comparison_tokens(requested)):
        return None
    operators, catalog_sep, indexes = plan.partition("已核对索引目录")
    # 只为计划中原样出现的简单等值过滤列提供测试方案；已有同列索引时先复核原计划。
    key = re.search(r"(?:^|\n)\s*Filter:\s*\(+\s*(?:[a-z_][\w$]*\.)?([a-z_][\w$]*)\s*=\s*(?:[-+]?\d+|\$\d+|')",
                    operators, re.I | re.ASCII)
    if (catalog_sep and key and re.search(r"\bSeq Scan\b", operators, re.I)
            and grounding._index_columns_observed({"table": table, "columns": key[1]}, [item])
            and not re.search(r'\(\s*"?' + re.escape(key[1]) + r'"?(?![\w$])', indexes.partition("。")[0], re.I)):
        return _action(item, table, "建索引", f"在测试库为 {table} 建立 ({key[1]}) 索引，使用原语句和同一绑定值做对照。",
                       "对比建索引前后的执行计划和实测耗时，再决定是否申请上线。", "索引占用空间，后续写入也需维护索引。",
                       approval="需要且待审批", role="根治")
    node = "排序" if "排序" in _plan_title(item.summary) else "扫描"
    return _action(item, table, "复查观察", f"在测试库核对 {table} 在原查询中的{node}开销，使用相同绑定值测量运行时间。",
                   "记录原计划节点的实际行数与耗时，和估算行数对照。", "执行原查询会消耗测试库资源。", priority="P2")


def _base_action(item, query):
    if item.source == HISTORICAL_LOCK:
        if not re.search(r"窗内最后状态 idle in transaction|等待 (?:transactionid|tuple)\b", item.summary.partition("，等待方语句")[0], re.I):
            return _action(item, "会话 " + item.objects[0], "复查观察", "核对历史持锁请求对应的应用日志和释放锁的时机。",
                           "按相同业务时段重新采样，比较等待是否复现。", "历史会话号可能已复用。", priority="P2")
        return _action(item, "会话 " + item.objects[0], "应用侧处理",
                       "核对历史持锁请求的事务边界，将可独立的耗时步骤移至事务外，业务结束时及时提交或回滚。",
                       "在相同业务路径复测，再按时段核对等待是否消失。",
                       "调整事务边界须保持业务原子性，经测试和发布审批后实施。历史会话号可能已复用。",
                       executor="应用侧", approval="需要且待审批", role="根治")
    if item.source == "triage.lock_chain":
        return _lock_action(item)
    if item.source == "sqltune.plan":
        return _plan_action(item, query)
    if item.source == "triage.sql_delta" and item.objects:
        target = item.objects[0]
        return _action(item, target, "复查观察", f"请应用负责人按语句编号 {target} 核对窗口内的调用来源和频次。",
                       "在相同业务时段比较该语句的调用次数、累计耗时和单次耗时。", "比较时段的业务量不同会影响结果。",
                       executor="应用侧", priority="P2")
    if item.source == replication.WRITER_SOURCE and item.objects and item.objects[0].isdigit():
        return _action(item, "pid=" + item.objects[0], "应用侧处理", replication.throttle_text(item),
                       replication.THROTTLE_VERIFY, replication.THROTTLE_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    if item.source == cpu_rank.SESSION_SOURCE and item.objects:
        # 止血:此刻吃 CPU 的语句由应用侧降低调用频率(需人工执行、待审批)
        return _action(item, item.objects[0], "应用侧处理", cpu_rank.throttle_text(item),
                       cpu_rank.THROTTLE_VERIFY, cpu_rank.THROTTLE_RISK, executor="应用侧", priority="P0",
                       approval="需要且待审批")
    if item.source == running_sql.SOURCE and item.objects and item.objects[0].isdigit():
        # 止血:仍在执行、以磁盘读写为主的长语句,确认可中断后取消(需人工执行、待审批)
        return _action(item, "pid=" + item.objects[0], "应用侧处理", running_sql.cancel_text(item),
                       running_sql.CANCEL_VERIFY, running_sql.cancel_risk(item), executor="应用侧", priority="P0",
                       approval="需要且待审批")
    return None


def _running_sql_options(item, evidence):
    """长语句止血之外的两项:此刻计划的复查(P2),运行态计划里有大排序时的改写(P1 根治)。"""
    target = "pid=" + item.objects[0]
    options = [_action(item, target, "复查观察",
                       f"在会话 {target} 仍在执行时查看该语句此刻的执行计划，核对读写量大的计划节点（全表扫描、排序或哈希写临时文件）。",
                       "复查该会话是否仍在执行，以及磁盘读写是否随它结束而回落。",
                       "语句可能在复查前已经结束，届时此刻的执行计划已取不到。", priority="P2")]
    plans = [it for it in evidence if it.source == runtime_plan.PLAN_SOURCE and it.objects[:1] == item.objects[:1]]
    if plans and runtime_plan.plan_shows_sort(plans[-1]):
        options.append(_action(item, target, "改语句", running_sql.rewrite_text(item), running_sql.REWRITE_VERIFY,
                               running_sql.REWRITE_RISK, executor="应用侧", approval="需要且待审批", role="根治"))
    return options


def _extra_options(item, evidence):
    """止血之外按证据补的处置:长语句见 _running_sql_options;CPU 头号语句补一项取计划的复查(P2)。"""
    if item.source == running_sql.SOURCE:
        return _running_sql_options(item, evidence)
    if item.source == cpu_rank.SESSION_SOURCE:
        return [_action(item, item.objects[0], "复查观察", cpu_rank.plan_text(item), cpu_rank.PLAN_VERIFY,
                        cpu_rank.PLAN_RISK, priority="P2")]
    return ()


def _current_record(item, ledger):
    from ..evidence.grounding import _in_window

    if not item.ts:
        return True  # 旧台账和快照窗口聚合可以没有逐条采样时间。
    if not _in_window(item.ts, ledger.eval_window):
        return False
    if ledger.eval_window.get("mode") == "window" or not ledger.started_at:
        return True
    sampled = parse_ts(item.ts)
    if sampled is None and re.fullmatch(r"\d\d?:\d{2}(?::\d{2})?", item.ts):
        try:
            clock = time.fromisoformat(item.ts.zfill(5) if len(item.ts) <= 5 else item.ts.zfill(8))
        except ValueError:
            return False
        started = datetime.fromtimestamp(ledger.started_at, TZ_SHANGHAI)
        same_day = datetime.combine(started.date(), clock, tzinfo=TZ_SHANGHAI)
        sampled = min((same_day + timedelta(days=d) for d in (-1, 0, 1)), key=lambda stamp: abs(stamp - started))
    # 旧格式只有分钟，当前格式只到秒；比较时保留采样时间原有的精度。
    resolution = 60 if re.fullmatch(r"\d\d?:\d{2}", item.ts) else 1
    return sampled is not None and sampled.timestamp() + resolution > ledger.started_at


def kb_action_conditions(ref):
    """从命中源保留适用边界和明确的执行前提，供本次台账反复使用。"""
    keys = ("applies", "versions", "severity", "archived", "status", "superseded", "superseded_by", "current",
            "expires_at", "objects", "signals", "anti_patterns", "action_conditions", "not_applies")
    info = {key: ref.meta[key] for key in keys if key in ref.meta}
    sections = {**(ref.meta.get("sections") or {}), **ref.sections}
    if sections.get("执行前提"):
        info["action_conditions"] = list(dict.fromkeys((*kbtypes.as_list(info.get("action_conditions")), sections["执行前提"])))
    return info


def case_action_material(case):
    info = kb_action_conditions(case)
    sections = {**(case.meta.get("sections") or {}), **case.sections}
    return {
        **info, "id": case.short_id, "title": case.title, "score": case.score,
        "conclusion": case.meta.get("conclusion", ""), "action": sections.get("处置", ""),
        "sections": {k: sections[k] for k in ("现场", "处置", "最终验证") if sections.get(k)},
        "distinguishing_evidence": str(sections.get("区分证据") or "").strip()[:200],
        "historical_observation": str(sections.get("现场") or "").strip()[:200],
        "versions": list(kbtypes.as_list(case.meta.get("versions"))),
        "superseded": case.meta.get("superseded") or [], "expires_at": str(case.meta.get("expires_at") or ""),
        "anti_patterns": list(kbtypes.as_list(case.meta.get("anti_patterns"))),
        "action_conditions": kbtypes.as_list(info.get("action_conditions")),
        "related_runbooks": list(kbtypes.as_list(case.meta.get("related_runbooks"))),
    }


def runbook_action_material(ref, kb_dir=None):
    """仅按当前命中手册的登记文件名提取正文，兼容检索索引只带摘要的版本。"""
    import logging
    from ..kb.config import resolve_kb_dir

    info = kb_action_conditions(ref)
    sections = {**(ref.meta.get("sections") or {}), **ref.sections}
    step = sections.get("步骤") or sections.get("操作步骤") or ref.meta.get("steps")
    if step and info.get("action_conditions"):
        return {**info, "action": step}
    kind = kbtypes.TYPED["runbook"]
    if not kind.id_ok(ref.short_id):
        return info
    root = (Path(kb_dir) if kb_dir else resolve_kb_dir(None)).resolve()
    rel = Path(ref.meta.get("file") or (kind.dir + "/" + ref.short_id + ".md"))
    if rel.is_absolute() or ".." in rel.parts or rel.parts[:1] != (kind.dir,) or rel.name != ref.short_id + ".md":
        return info
    path = (root / rel).resolve()
    if not path.is_relative_to(root / kind.dir) or path.name != rel.name:
        return info
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {**info, "action": step} if step else info
    except (OSError, UnicodeError) as exc:
        logging.getLogger(__name__).warning("未能读取命中手册 %s（%s）", ref.short_id, type(exc).__name__)
        return info
    item, errors, _ = kbtypes.parse_item(raw, path, "runbook")
    if errors or item is None or item.id != ref.short_id:
        return info
    current = kb_action_conditions(item)
    return {**current, "action": item.sections.get("步骤") or item.sections.get("操作步骤") or ""}


def _kb_rows(ledger, item, catalog=None):
    from ..evidence import kb_policy

    rows = []
    for group in ("rules", "runbooks", "precedents"):
        for row in ledger.kb_hits.get(group, ()):
            if not isinstance(row, Mapping) or not isinstance(row.get("id"), str) or not row["id"] or row.get("docset"):
                continue
            row = kb_policy._source(row, catalog)
            if not current_source(row, ledger):
                continue
            if group == "precedents" and (row.get("conclusion") != "已确认" or row.get("superseded")):
                continue
            raw = row.get("rule") or row.get("action") or row.get("steps") or ""
            body = "。".join(s for s in kb_policy._parts(raw) if isinstance(s, str))
            scope = " ".join(str(row.get(k) or "") for k in ("title", "distinguishing_evidence", "signals"))
            if _kb_matches(item, row, scope + " " + body):
                order = 0 if group == "rules" and kb_policy._mandatory(row) else 1
                rows.append((order, row, body))
    return sorted(rows, key=lambda entry: entry[0])


def _kb_matches(item, row, description):
    from ..evidence import grounding, kb_policy

    facts = grounding.item_text(item).lower()
    if kb_policy._contradicts(description.lower(), facts, facts):
        return False
    # 带限定对象的条目只能应用于本次同一对象。
    declared = [*kb_policy._parts(row.get("objects")), *_question_tables(description)]
    if declared and not all(grounding.supports_action_target(str(obj), [item]) for obj in declared):
        return False
    if any(not grounding.supports_action_target(obj, [item]) for obj in grounding.identifiers(description)):
        return False
    if item.source == "triage.lock_chain":
        if re.search(r"空闲事务|事务内空闲|idle in transaction", description, re.I) and root_state(item) != "idle in transaction":
            return False
        return bool(_LOCK_SYMPTOM.search(description) or re.search(r"空闲事务|事务内空闲|idle in transaction", description, re.I))
    if item.source == "sqltune.plan":
        return bool(declared or re.search(r"查询|执行计划|扫描|排序|过滤", description))
    if item.source in (running_sql.SOURCE, cpu_rank.SESSION_SOURCE, *replication.SOURCES):
        return False  # 只给复查执行计划的观察项，知识库处置不在首诊直接绑定到仍在执行的会话上。
    return bool(re.search(r"高频|调用|提交频次|小事务", description))


def _lock_knowledge(item, base, text):
    if base.role == "根治":
        return base if re.search(r"(?:收短|缩短).{0,4}事务", text) else None
    if re.search(r"(?:先|优先)由应用侧处理(?:持锁)?事务", text):
        return base
    if root_state(item) != "idle in transaction" or not re.search(r"应用|连接池", text):
        return None
    methods = ((r"(?:回收|归还|释放).{0,8}连接", "回收对应的空闲连接"),
               (r"回滚.{0,8}事务", "回滚该事务"))
    operations = [label for pattern, label in methods if re.search(pattern, text)]
    if not operations:
        return None
    return replace(base, text=f"核对持锁会话 {base.target} 的业务归属，经业务确认后由应用侧" + "，并".join(operations) + "。")


def _knowledge_action(item, base, row, body):
    from ..evidence import action_policy, grounding, kb_policy

    clauses = [c for c in kb_policy._SPLIT.split(body) if c and not kb_policy._prohibition(c)]
    # 仅投影能逐项绑定到本根因的做法。未知前提、历史审批和 DBA 中断不授予操作权限。
    if any(re.search(r"若|如果|仅当|只有|除非|已获批|仅限", c) for c in clauses):
        return None
    text = " ".join(clauses)
    if base.kind == "应用侧处理":
        base = _lock_knowledge(item, base, text)
        if base is None:
            return None
    elif item.source == "sqltune.plan" and "收集统计信息" in action_policy.text_operations(text):
        base = _action(item, base.target, "收集统计信息", f"在测试库收集 {base.target} 的统计信息，用原查询重看执行计划。",
                       "用相同绑定值对照估算行数和实际行数。", "收集统计信息消耗资源，也可能改变其他查询的计划。",
                       approval="需要且待审批")
    elif (item.source == "triage.sql_delta" and "合并小事务" in action_policy.text_operations(text) and
          re.search(r"逐条提交|逐行提交|高频小事务", item.summary)):
        base = _action(item, base.target, "合并小事务", f"请应用负责人按业务一致性边界合并语句 {base.target} 的小事务提交。",
                       "在相同业务量下比较提交次数、语句累计耗时及单次耗时。",
                       "批次过大会延长持锁时间，并增加单次回滚代价。", executor="应用侧", approval="需要且待审批", role="根治")
    elif base.kind == "建索引" and "建索引" in action_policy.text_operations(text):
        specs = (*grounding._INDEX_COLUMNS.finditer(body), *grounding.proposed_indexes(body))
        if any(spec["table"].lower() != base.target.lower() or f"({spec['columns']})".lower() not in base.text.lower()
               for spec in specs):
            return None
    else:
        return None
    conditions = tuple(part for part in kb_policy._parts(row.get("action_conditions"))
                       if isinstance(part, str) and not kb_policy._ends_session(part))
    return replace(base, kb_ref_id=row["id"], kb_conditions=conditions)


def _permitted(action, rows):
    from ..evidence import action_policy, kb_policy

    if any(action_policy.field_errors(action)):
        return False
    for _, row, body in rows:
        forbidden = [c for c in kb_policy._SPLIT.split(body) if kb_policy._prohibition(c)]
        forbidden.extend(kb_policy._parts(row.get("anti_patterns")))
        if any(action.kind in action_policy.text_operations(kb_policy._NOISE.sub("", c))
               or kb_policy._action_matches(c, action.text) for c in forbidden if isinstance(c, str)):
            return False
    return True


def _action_options(item, base, rows, extra=()):
    bases = [base, *extra]
    state = root_state(item)
    if state in ("active", "idle in transaction") and base.kind == "应用侧处理":
        boundary = ("将可独立的耗时步骤移至事务外，在保持业务原子性的前提下缩短持锁区间。"
                    if state == "active" else "缩短持锁区间，确保业务完成时提交、异常退出时回滚。")
        bases.append(_action(
            item, base.target, "应用侧处理",
            f"请应用负责人核对持锁会话 {base.target} 对应请求的事务边界，" + boundary,
            "在测试环境覆盖正常和异常退出，确认请求结束时事务也已结束，再复查同业务的阻塞链。",
            "调整事务边界须保持业务操作的原子性，经测试和发布审批后实施。",
            executor="应用侧", approval="需要且待审批", role="根治"))
    for proposal in bases:
        matches = [option for _, row, body in rows if (option := _knowledge_action(item, proposal, row, body))]
        yield from matches or [proposal]


def action_candidates(ledger):
    """在本次台账中生成可直接采用的处置。重新读取合入分支的台账即可看到新的直接证据。"""
    from ..evidence.ledger import EvidenceLedger, from_triage_pack

    if not isinstance(ledger, EvidenceLedger):
        ledger = from_triage_pack(ledger, query_text=ledger.query_text)
    evidence = [item for item in ledger.items if _current_record(item, ledger)]
    roots = candidate_causes(evidence, query_text=ledger.query_text, eval_window=ledger.eval_window)
    by_id = ledger.by_id()
    result = []
    for root in roots:
        item = by_id[root["candidate_id"]]
        base = _base_action(item, ledger.query_text)
        if base is None:
            continue
        rows = _kb_rows(ledger, item)
        fallbacks = fallback_options(item, rows)
        codes = {"应用侧处理": "APP", "复查观察": "CHECK", "建索引": "IDX", "收集统计信息": "STATS", "合并小事务": "BATCH",
                 "改语句": "SQL"}
        extra = _extra_options(item, evidence)
        seen = set()
        for action in _action_options(item, base, rows, extra):
            code = f"A-{item.id}-{codes[action.kind]}"
            if action.role == "根治" and action.kind == "应用侧处理":
                code += "-XACT"
            if action.kb_ref_id:
                code += "-" + action.kb_ref_id
            if code not in seen and _permitted(action, rows):
                choice = {"candidate_id": code, "cause_candidate_id": item.id, "action": action.to_dict()}
                if fallbacks and action.role == "止血" and action.kind == "应用侧处理":
                    choice["conditional_fallbacks"] = fallbacks
                result.append(choice)
                seen.add(code)
    return result
