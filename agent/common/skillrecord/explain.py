"""gaussdb-explain 的 --format json → 台账条目(sqltune 复用这里的计划解析与风险提示转换)。

一条语句的执行计划记这几样:
- 计划性质(common/plankind 的那句话,原样)与根节点的估算总代价、估算行数;计划带 actual 时再记根节点实际耗时与行数;
- 计划风险提示逐条(技能的 warn / info 按 common.finding 的级别记 2 / 1,不改级);
- --pid 时该会话当前语句的 query_start 与已运行秒数(技能按数据库钟点算的);
- SQL 历史里的那份计划(history 段)单独一组,口径是那次执行的开始时刻,耗时 / 返回行数取自来源原文;
- 附注(技能的 notes,最多 NOTE_LIMIT 条;带地址的不记)。
时间口径按计划性质写:现做的 EXPLAIN 写「此刻」(--pid 时 ts 取技能给的数据库此刻),SQL 历史里的写那次执行的时刻。
数字都是计划文本 / JSON 里的原值,不换算、不推断。对象:计划节点上的表(「on <表>」)优先,其次 sql_id(从来源认出)、
「会话 N」(--pid),都没有写「实例」;语句文本只进摘要。逐行明细:计划节点(--dims 计划节点)。
归一化文本取不到计划时记一条「未取到计划」(技能的指路原文),不当成没问题。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .. import bindplan, plankind, sql_execution
from . import udfcond
from .base import (INSTANCE, RecordError, Scope, TableSpec, full_ts, is_blank, item, looks_like_address, mentioned,
                   object_metric, table_items, truncate)

SKILL = "gaussdb-explain"
CATEGORY_PLAN = "执行计划"
CATEGORY_HISTORY = "执行计划（SQL 历史）"
CATEGORY_RISK = "计划风险"
CATEGORY_NODES = "计划节点"
CATEGORY_KEY_NODES = "关键算子"
CATEGORY_EXECUTIONS = "执行历史明细"
CATEGORY_SESSION = "会话运行"
KIND_METRIC = "计划性质"
NOTE_METRIC = "附注"
NO_PLAN_METRIC = "未取到计划"
EXECUTION_METRIC = "单次执行"
KEY_NODE_METRIC = "算子明细"
NOTE_LIMIT = 3
NODE_LIMIT = 10
KEY_NODE_LIMIT = 4
EXECUTION_LIMIT = 5
SEVERITY = {"info": 1, "notice": 1, "warn": 2, "warning": 2, "crit": 3, "critical": 3}
NOW_LABELS = {
    plankind.ESTIMATE_NOW: "此刻（现做的 EXPLAIN 估算，未执行）",
    plankind.ACTUAL_NOW: "此刻（现做的 EXPLAIN ANALYZE，实际执行了一次）",
    plankind.RUNTIME_NOW: "此刻（会话的运行态计划）",
}
NO_PLAN_SCOPE = Scope("此刻（没有做 EXPLAIN）")

_COST_RE = re.compile(r"\(cost=(?P<startup>[\d.]+)\.\.(?P<total>[\d.]+) rows=(?P<rows>\d+) width=(?P<width>\d+)\)")
_ACTUAL_RE = re.compile(r"\(actual time=(?P<first>[\d.]+)\.\.(?P<last>[\d.]+) rows=(?P<rows>\d+) loops=(?P<loops>\d+)\)")
_REL_RE = re.compile(r"\bon\s+((?:\"?[\w$]+\"?\.)?\"?[\w$]+\"?)")
_OP_SPLIT = re.compile(r"\s+(?:on|using)\s+")
_SQL_ID_RE = re.compile(r"sql_id=(-?\d+)")
_HISTORY_AT_RE = re.compile(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)(\.\d+)?\S*\s*那次执行")
_KEY_DETAIL_PREFIX = (
    "Index Cond:", "Filter:", "Hash Cond:", "Join Filter:", "Merge Cond:",
    "Recheck Cond:", "Group By Key:", "Sort Key:", "Sort Method:", "Buffers:",
    "Rows Removed", "Hash Key:", "One-Time Filter:", "SubPlan", "never executed",
)
_SOURCE_METRICS = ((re.compile(r"(?<!累计)耗时 ([\d.]+) ms"), "耗时(ms)"),
                   (re.compile(r"数据库累计耗时 ([\d.]+) ms"), "数据库累计耗时(ms)"),
                   (re.compile(r"返回 (\d+) 行"), "返回行数"),
                   (re.compile(r"语句级顺序扫描 (\d+) 行"), "语句级顺序扫描行数"),
                   (re.compile(r"语句级随机扫描 (\d+) 行"), "语句级随机扫描行数"))


def note(category: str, metric: str, value: Any, objects: Sequence[str], scope: Scope, source: str = SKILL,
         extra: str = "", severity: int = 0) -> Dict[str, Any]:
    named = [str(o) for o in objects if str(o).strip() and str(o) != INSTANCE]      # 点名了具体对象就不再写「实例」
    objs = list(dict.fromkeys(named)) or [INSTANCE]
    summary = "%s，%s：%s = %s%s" % (scope.label, category, object_metric(objs, metric), value, extra)
    return item(source, category, metric, value, objs, scope, summary, severity=severity)


def table_named(text: str, tables: Sequence[str]) -> str:
    """文字里点到的表:先认全名(schema.table),再认表名;对应唯一一张已知表时写全名。"""
    for name in tables:
        if mentioned(text, [name]) or mentioned(text, [name.split(".")[-1]]):
            return name
    return ""


def relation(line: str, tables: Sequence[str] = ()) -> str:
    """计划节点「on <表>」里的表;表名不带 schema、已知表里恰有一张同名时补成全名。"""
    m = _REL_RE.search(str(line or ""))
    if not m:
        return ""
    name = m.group(1).replace('"', "")
    full = [t for t in tables if "." not in name and t.split(".")[-1] == name]
    return full[0] if len(full) == 1 else name


def plan_nodes(plan: Any, tables: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """带 (cost=…) 的计划节点:算子、表、估算与实际(有 actual 时)。认不出格式的行跳过,不猜。"""
    out = []
    for raw in str(plan or "").splitlines():
        cost = _COST_RE.search(raw)
        if not cost:
            continue
        head = raw[:cost.start()].strip()
        head = head[2:].strip() if head.startswith("->") else head
        actual = _ACTUAL_RE.search(raw)
        out.append({"op": _OP_SPLIT.split(head)[0].strip(), "rel": relation(head, tables),
                    "cost": cost.groupdict(), "actual": actual.groupdict() if actual else {}})
    return out


def plan_items(plan: Any, objects: Sequence[str], scope: Scope, source: str = SKILL,
               category: str = CATEGORY_PLAN) -> List[Dict[str, Any]]:
    nodes = plan_nodes(plan)
    if not nodes:
        return []
    root = nodes[0]
    pairs = (("根节点估算总代价", root["cost"]["total"]), ("根节点估算行数", root["cost"]["rows"]),
             ("根节点实际耗时(ms)", root["actual"].get("last")), ("根节点实际行数", root["actual"].get("rows")))
    extra = "（根节点 %s）" % truncate(root["op"], 40)
    return [note(category, m, v, objects, scope, source, extra) for m, v in pairs if not is_blank(v)]


def _node_key_details(details: Sequence[str], limit: int = 160) -> str:
    picked = [d.strip() for d in details if d and not looks_like_address(d)
              and any(d.strip().startswith(prefix) for prefix in _KEY_DETAIL_PREFIX)]
    if not picked:
        picked = [d.strip() for d in details if d and not looks_like_address(d)][:2]
    return truncate("；".join(picked), limit) if picked else ""


def _time_span(node: sql_execution.PlanNodeDetail) -> str:
    if node.actual_first_ms and node.actual_last_ms:
        return "%s..%s" % (node.actual_first_ms, node.actual_last_ms)
    return node.actual_last_ms or ""


def node_items(plan: Any, scope: Scope, source: str = SKILL, tables: Sequence[str] = (),
               category: str = CATEGORY_NODES) -> List[Dict[str, Any]]:
    """计划节点逐行明细(--dims 计划节点):对象是节点上的表,没有表的写算子名。"""
    headers = ["对象", "算子", "估算行数", "实际行数", "loops", "实际耗时(ms)", "首..末耗时(ms)", "关键条件"]
    parsed = sql_execution.parse_plan_nodes(str(plan or ""), tables)
    rows = [[n.rel or n.op, n.op, n.est_rows or None, n.actual_rows or None, n.loops or None,
             n.actual_last_ms or None, _time_span(n) or None, _node_key_details(n.details) or None]
            for n in parsed]
    dim = {"dimension": category, "headers": headers, "rows": rows}
    return table_items(dim, TableSpec(keys=("对象",), qualifiers=("算子",), limit=NODE_LIMIT), scope, source)


def _node_priority(idx: int, node: sql_execution.PlanNodeDetail) -> tuple:
    loops = int(node.loops) if str(node.loops or "").isdigit() else 1
    try:
        last_ms = float(node.actual_last_ms) if node.actual_last_ms else 0.0
    except ValueError:
        last_ms = 0.0
    has_cond = 1 if _node_key_details(node.details) else 0
    has_rel = 1 if node.rel else 0
    is_root = 1 if idx == 0 else 0
    return (last_ms * max(1, loops), 1 if loops > 1 else 0, has_cond, has_rel, is_root, -idx)


def key_node_items(plan: Any, objects: Sequence[str], scope: Scope, source: str = SKILL,
                   tables: Sequence[str] = (), category: str = CATEGORY_KEY_NODES) -> List[Dict[str, Any]]:
    """默认记入台账的关键算子摘要(最多 KEY_NODE_LIMIT 个节点,不带 DETAIL_KEY):
    即使未传 --dims 计划节点,loops、Index Cond、Filter、首..末耗时与估算/实际行数也进入台账。"""
    parsed = sql_execution.parse_plan_nodes(str(plan or ""), tables)
    if not parsed:
        return []
    if len(parsed) <= KEY_NODE_LIMIT:
        chosen = list(parsed)
    else:
        ranked = sorted(range(len(parsed)), key=lambda i: _node_priority(i, parsed[i]), reverse=True)[:KEY_NODE_LIMIT]
        chosen = [parsed[i] for i in sorted(ranked)]
    out: List[Dict[str, Any]] = []
    base_objs = [str(o) for o in objects if str(o).strip() and str(o) != INSTANCE]
    for n in chosen:
        objs = list(dict.fromkeys([*base_objs, *([n.rel] if n.rel else [])])) or [n.op]
        span = _time_span(n)
        conds = _node_key_details(n.details, limit=180)
        bits = [f"算子={n.op}"]
        if n.rel:
            bits.append(f"对象={n.rel}")
        if n.index_name:
            bits.append(f"索引={n.index_name}")
        if n.est_rows:
            bits.append(f"估算行={n.est_rows}")
        if n.actual_rows:
            bits.append(f"实际行={n.actual_rows}")
        else:
            bits.append("实际行=未记录(估算)")
        if n.loops:
            bits.append(f"loops={n.loops}")
        if span:
            bits.append(f"首..末耗时={span} ms")
        elif n.cost_total:
            bits.append(f"总代价={n.cost_total}")
        if conds:
            bits.append(f"关键条件={conds}")
        val = n.actual_last_ms or n.cost_total or n.op
        out.append(note(category, KEY_NODE_METRIC, val, objs, scope, source, "（%s）" % "，".join(bits)))
    return out


def execution_items(executions: Any, fallback_objects: Sequence[str], fallback_scope: Scope,
                    source: str = SKILL) -> List[Dict[str, Any]]:
    """将 explain.py --format json 的 executions 列表转为结构化逐次执行条目(最多 EXECUTION_LIMIT 条)。"""
    if not isinstance(executions, (list, tuple)):
        return []
    out: List[Dict[str, Any]] = []
    for raw in executions[:EXECUTION_LIMIT]:
        if not isinstance(raw, Mapping):
            continue
        sql_id = str(raw.get("sql_id") or "").strip()
        objs = [sql_id] if sql_id else list(fallback_objects)
        raw_start = str(raw.get("raw_start") or "").strip()
        sec_ts = full_ts(raw_start[:19]) if raw_start else ""
        scope = Scope("执行历史 %s" % raw_start, ts=sec_ts) if raw_start else fallback_scope
        db_name = str(raw.get("db_name") or "").strip()
        elapsed = raw.get("elapsed_ms")
        db_time = raw.get("db_time_ms")
        rows_ret = raw.get("n_returned_rows")
        reasons = [str(r).strip() for r in (raw.get("selection_reasons") or ()) if str(r).strip()]
        plan_ref = str(raw.get("plan_reference") or "").strip()
        gaps = [str(g).strip() for g in (raw.get("gaps") or ()) if str(g).strip() and not looks_like_address(g)]
        bits: List[str] = []
        if raw_start:
            bits.append("开始=%s" % raw_start)
        if db_name:
            bits.append("库=%s" % db_name)
        bits.append("墙钟=%s ms" % elapsed if elapsed is not None else "墙钟=未采集")
        bits.append("db_time=%s ms" % db_time if db_time is not None else "db_time=未采集")
        bits.append("返回=%s 行" % rows_ret if rows_ret is not None else "返回=未采集")
        for key, label in (("cpu_time_ms", "CPU"), ("data_io_time_ms", "IO"), ("lock_wait_time_ms", "锁等")):
            if raw.get(key) is not None:
                bits.append("%s=%s ms" % (label, raw[key]))
        if reasons:
            bits.append("入选=%s" % ",".join(reasons))
        if plan_ref:
            bits.append("计划口径=%s" % plan_ref)
        if gaps:
            bits.append("缺口=%s" % "；".join(gaps[:2]))
        val: Any = elapsed if elapsed is not None else (db_time if db_time is not None else (raw_start or "已记录"))
        out.append(note(CATEGORY_EXECUTIONS, EXECUTION_METRIC, val, objs, scope, source,
                        "（%s）" % "，".join(bits) if bits else ""))
    return out


def severity_of(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    return SEVERITY.get(str(raw or "").strip().lower(), 0)


def risk_items(findings: Any, objects: Sequence[str], scope: Scope, source: str = SKILL,
               tables: Sequence[str] = ()) -> List[Dict[str, Any]]:
    """计划风险提示(kind / severity / detail / advice)逐条;对象先取提示里的表,再带上语句的对象。"""
    out = []
    for f in findings if isinstance(findings, list) else []:
        metric = str(f.get("kind") or f.get("code") or "").strip() if isinstance(f, Mapping) else ""
        if not metric:
            continue
        detail = str(f.get("detail") or "").strip()
        rel = relation(detail, tables) or table_named(detail, tables)
        objs = ([rel] if rel else []) + [o for o in objects if o not in (INSTANCE, rel)]
        extra = "（建议：%s）" % truncate(f["advice"]) if not is_blank(f.get("advice")) else ""
        out.append(note(CATEGORY_RISK, metric, truncate(detail) or metric, objs, scope, source, extra,
                        severity_of(f.get("severity"))))
    return out


def history_scope(source: Any) -> Scope:
    m = _HISTORY_AT_RE.search(str(source or ""))
    if not m:
        return Scope("SQL 历史里记下的那次执行（当时的实际计划，时刻未给出）")
    sec, frac = m.group(1), m.group(2) or ""
    if frac:
        exact = sec + frac
        return Scope("SQL 历史里 %s 那次执行（当时的实际计划，精确时刻 %s）" % (sec, exact), ts=full_ts(sec))
    return Scope("SQL 历史里 %s 那次执行（当时的实际计划）" % sec, ts=full_ts(sec))


def source_items(source: Any, objects: Sequence[str], scope: Scope, category: str,
                 skill: str = SKILL) -> List[Dict[str, Any]]:
    """SQL 历史来源原文里写的那次执行的耗时 / 返回行数 / 扫描行数(原值)。"""
    text = str(source or "")
    return [note(category, metric, m.group(1), objects, scope, skill)
            for pattern, metric in _SOURCE_METRICS for m in [pattern.search(text)] if m]


def plan_block(plan: Any, kind_text: str, source: Any, objects: Sequence[str], scope: Scope, category: str,
               sql: Any = "", skill: str = SKILL) -> List[Dict[str, Any]]:
    src = "" if looks_like_address(source) else truncate(source)
    bits = (["来源：%s" % src] if src else []) + (["语句：%s" % truncate(sql, 60)] if not is_blank(sql) else [])
    extra = "（%s）" % "；".join(bits) if bits else ""
    head = [note(category, KIND_METRIC, kind_text, objects, scope, skill, extra)] if kind_text else []
    return (head + plan_items(plan, objects, scope, skill, category) + source_items(source, objects, scope, category, skill)
            + misestimate_items(plan, objects, scope, skill, category, sql=sql))


MISESTIMATE_RATIO = 10.0        # 实际与估算差到这个倍数才记
MISESTIMATE_MIN_ROWS = 1000     # 两边都很小(估 1 行、实际 20 行)不记
MISESTIMATE_LIMIT = 3
MISESTIMATE_METRIC = "估算行数偏差(倍)"


def misestimate_items(plan: Any, objects: Sequence[str], scope: Scope, skill: str = SKILL,
                      category: str = CATEGORY_PLAN, sql: Any = "") -> List[Dict[str, Any]]:
    """带实际值的计划里,估算行数与实际行数差 MISESTIMATE_RATIO 倍以上的节点(v1.7.3 rc5,最多 MISESTIMATE_LIMIT 个,
    偏差大的在前):估算、实际两个数写进同一条。通用计划、统计失真时这对数是关键读数,原先只在逐行明细里、
    风险提示又截在 actual 之前,两个数从没同时出现过。两个数都是每次循环的行数(计划原值)。"""
    found = []
    for n in plan_nodes(plan):
        if not n["actual"]:
            continue
        est, real = int(n["cost"]["rows"]), int(n["actual"]["rows"])
        ratio = max(est, real) / max(1, min(est, real))
        if max(est, real) >= MISESTIMATE_MIN_ROWS and ratio >= MISESTIMATE_RATIO:
            found.append((ratio, n, est, real))
    out = []
    for ratio, n, est, real in sorted(found, key=lambda f: -f[0])[:MISESTIMATE_LIMIT]:
        who = ([n["rel"]] if n["rel"] else []) + [o for o in objects if o != n["rel"]]
        bound = "；" + bindplan.MISESTIMATE_NOTE if real > est and bindplan.has_bind(sql) else ""
        extra = "（%s：估算 %d 行、实际 %d 行，%s %.1f 倍%s）" % (truncate(n["op"], 40), est, real,
                                                        "低估" if real > est else "高估", ratio, bound)
        out.append(note(category, MISESTIMATE_METRIC, round(ratio, 1), who, scope, skill, extra))
    return out


def subject(source: Any, session: Optional[Mapping[str, Any]] = None) -> List[str]:
    """对象:来源里的 sql_id;--pid 时再加「会话 N」,来源没写 sql_id 而会话块带了当前语句的 unique_sql_id 时也写上
    (v1.7.3 rc6:按会话看的计划原来只记「会话 N」,和这条语句在 Top SQL 等处的读数对不上)。"""
    m = _SQL_ID_RE.search(str(source or ""))
    out = [m.group(1)] if m else []
    if not out and session and not is_blank(session.get("sql_id")):
        out.append(str(session["sql_id"]).strip())
    if session and not is_blank(session.get("pid")):
        out.append("会话 %s" % session["pid"])
    return out or [INSTANCE]


def _scope(kind: str, source: Any, session: Mapping[str, Any]) -> Scope:
    if kind == plankind.ACTUAL_HISTORY:
        return history_scope(source)
    at = full_ts(str(session.get("db_now") or "")[:19])
    label = NOW_LABELS.get(kind, "此刻（EXPLAIN）")
    return Scope(label[:-1] + "，数据库时间 %s）" % at, ts=at) if at else Scope(label)


def _session_items(session: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    if is_blank(session.get("pid")):
        return []
    who = ["会话 %s" % session["pid"]]
    out = []
    if not is_blank(session.get("query_start")):
        out.append(note(CATEGORY_SESSION, "当前语句开始时刻(query_start)", session["query_start"], who, scope))
    if session.get("running_seconds") is not None:
        why = "；".join(str(session[k]) for k in ("running_text", "running_note") if not is_blank(session.get(k)))
        out.append(note(CATEGORY_SESSION, "当前语句已运行秒数", session["running_seconds"], who, scope,
                        extra="（%s）" % why if why else ""))
    return out


def _history_items(hist: Any) -> List[Dict[str, Any]]:
    if not isinstance(hist, Mapping) or not str(hist.get("plan") or "").strip():
        return []
    scope, objects = history_scope(hist.get("source")), subject(hist.get("source"))
    kind_text = hist.get("plan_kind_text") or plankind.TEXT[plankind.ACTUAL_HISTORY]
    return (plan_block(hist["plan"], kind_text, hist.get("source"), objects, scope, CATEGORY_HISTORY, hist.get("sql"))
            + node_items(hist["plan"], scope, category=CATEGORY_NODES + "（SQL 历史）"))


def note_items(notes: Any, objects: Sequence[str], scope: Scope, category: str = CATEGORY_PLAN,
               skill: str = SKILL) -> List[Dict[str, Any]]:
    kept = [n for n in (notes if isinstance(notes, (list, tuple)) else [])
            if not is_blank(n) and not looks_like_address(n)][:NOTE_LIMIT]
    # 技能的附注(口径交代、做不到什么)不是读数:只作背景
    return [dict(note(category, NOTE_METRIC, truncate(n, 120), objects, scope, skill), confirmed=False) for n in kept]


def _no_plan_items(payload: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    hint = payload.get("hint") or (("改用 %s" % payload["next_skill"]) if payload.get("next_skill") else "计划为空")
    return [note(CATEGORY_PLAN, NO_PLAN_METRIC, truncate(hint, 120), objects, NO_PLAN_SCOPE)]


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(payload, Mapping) or "plan" not in payload or "source" not in payload:
        raise RecordError("gaussdb-explain 的输出缺 plan / source,不是 --format json 的形状")
    session = payload["session"] if isinstance(payload.get("session"), Mapping) else {}
    objects = subject(payload.get("source"), session)
    plan = str(payload.get("plan") or "")
    if not plan.strip():
        return _no_plan_items(payload, objects) + note_items(payload.get("notes"), objects, NO_PLAN_SCOPE)
    kind = str(payload.get("plan_kind") or plankind.of_explain(bool(payload.get("analyzed"))))
    scope = _scope(kind, payload.get("source"), session)
    kind_text = payload.get("plan_kind_text") or plankind.TEXT.get(kind, "")
    return (plan_block(plan, kind_text, payload.get("source"), objects, scope, CATEGORY_PLAN, payload.get("sql"))
            + risk_items(payload.get("findings"), objects, scope) + udfcond.items(plan, objects, scope, SKILL)
            + _session_items(session, scope) + _history_items(payload.get("history"))
            + execution_items(payload.get("executions"), objects, scope)
            + key_node_items(plan, objects, scope)
            + note_items(payload.get("notes"), objects, scope) + node_items(plan, scope))
