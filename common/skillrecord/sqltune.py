"""gaussdb-sqltune 的 --format json → 台账条目(计划解析与风险提示的转换复用 explain.py)。

调优结果(有 evidence 段)记这几样:
- 执行计划:计划性质、根节点估算总代价 / 行数(ANALYZE 了再记实际),口径是「此刻现做的 EXPLAIN」;
- 计划风险与根因规则的提示逐条(warn / info 记 2 / 1),对象先取提示里的表;
- 索引验证(hypopg 虚拟索引):每个候选的原代价、加虚拟索引后代价、代价比(原/后)、计划是否用上,最多 VERIFY_LIMIT 个;
- 统计前提(要先 ANALYZE 的表)、限制说明、运行态计划(会话 N);
- 统计收集时刻(v1.7.3 rc8):这条语句用到的表最近一次自动 / 手工 ANALYZE 的时刻(pg_stat_user_tables 只留最近一次),
  落在计划变化的那一小时内、或在变化前后两份计划之间时,摘要写明是哪一次变化(小时粒度,先后取不到);变化前按同一计划指纹
  在语句历史里最后记下的那一小时算(rc9);
- 现状与趋势:自统计清零以来的累计值(不对应此刻,只作背景,confirmed=False)、突然变慢 / 持续变慢(口径照报告写起点那一段的
  快照区间,没记快照时刻时退回小时 / 时段;耗时与倍数按报告正文取 1 位小数)、计划变化(脚本判定的那个小时)。
逐行明细(--dims):表统计、现有索引、列统计、相关参数、按小时趋势、执行历史（按小时）、计划节点。
没有计划的几种输出(存储过程转交、系统 SQL、语句仍在执行、写语句不取计划)记一条「未取到计划」,写语句那种照样记趋势。
数字是 JSON 原值,不换算(变慢的耗时与倍数例外,见上);对象是 sql_id、schema.table、「会话 N」,都没有写「实例」;连接名(conn)不进台账。
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

from .. import plankind
from . import analyze_moment
from . import explain as ex
from . import udfcond
from .base import (INSTANCE, RecordError, Scope, TableSpec, at_scope, is_blank, limit_lines, table_items, truncate,
                   window_scope)

SKILL = "gaussdb-sqltune"
VERIFY_LIMIT = 3
CHANGE_LIMIT = 3
LIMIT_LINES = 3
CATEGORY_VERIFY = "索引验证"
CATEGORY_STATS = "统计前提"
CATEGORY_LIMITS = "限制说明"
CATEGORY_RUNTIME = "运行态计划"
CATEGORY_CUM = "语句累计统计"
CATEGORY_JUMP = "突然变慢"
CATEGORY_SHIFT = "持续变慢"
CATEGORY_CHANGE = "计划变化"
CATEGORY_ANALYZE = "统计收集时刻"
ANALYZE_SCOPE = Scope("此刻（pg_stat_user_tables 只留最近一次收集的时刻）")
VERIFY_SCOPE = Scope("此刻（hypopg 虚拟索引下的 EXPLAIN 估算，未建真索引）")
# 累计值不对应此刻或所问时段:只作背景,条目 confirmed=False(与 slowsql / procinfo / topsql 累计榜同一处理)
CUM_SCOPE = Scope("累计（自统计清零以来的累计值，不对应此刻 / 所问时段，只作背景；输出里没有取数时刻）")
HOURLY_SCOPE = Scope("按小时（小时取不到完整时刻）")         # 按小时明细的兜底口径(小时格式不对时)
CUM_FIELDS = (("calls", "执行次数"), ("avg_ms", "平均耗时(ms)"), ("max_ms", "最大耗时(ms)"),
              ("total_ms", "总耗时(ms)"), ("cpu_ms", "CPU 时间(ms)"), ("io_ms", "IO 时间(ms)"))
VERIFY_FIELDS = (("orig_cost", "原计划代价"), ("hypo_cost", "加虚拟索引后代价"),
                 ("speedup", "代价比(原/加索引后)"), ("used", "计划用上虚拟索引"))
JUMP_FIELDS = (("avg_ms", "这一段平均耗时(ms)"), ("baseline_ms", "此前基线中位数(ms)"), ("ratio", "倍数"))
SHIFT_FIELDS = JUMP_FIELDS[1:] + (("avg_ms", "这段加权平均耗时(ms)"), ("hours", "持续小时数"), ("ongoing", "仍在持续"))
TREND_DIGITS = 1                     # 变慢的耗时(ms)与倍数取几位小数:与报告正文一致(sqltrendmd 写 %.1f ms、%.1f 倍)
_TREND_ROUND = ("avg_ms", "baseline_ms", "ratio")
# 逐行明细:(维度名, 列名, 取值 → 行, TableSpec)
_DETAIL = (
    ("表统计", ("表", "目录页数(relpages)", "目录行数(reltuples)", "当前页数", "大小(MB)"),
     lambda t: ["%s.%s" % (t.get("schema"), t.get("name")), t.get("pages"), t.get("tuples"), t.get("cur_pages"),
                t.get("size_mb")], TableSpec(keys=("表",))),
    ("现有索引", ("索引", "表", "页数", "条目数", "定义"),
     lambda i: [i.get("name"), i.get("table"), i.get("pages"), i.get("tuples"), i.get("definition")],
     TableSpec(keys=("索引",), texts=("表", "定义"))),
    ("列统计", ("列", "n_distinct", "null_frac", "correlation"),
     lambda c: ["%s.%s" % (c.get("table"), c.get("column")), c.get("n_distinct"), c.get("null_frac"),
                c.get("correlation")], TableSpec(keys=("列",))),
    ("相关参数", ("参数", "值"),
     lambda g: ["%s(%s)" % (g.get("name"), g.get("unit")) if g.get("unit") else g.get("name"), g.get("setting")],
     TableSpec(kv=True)),
)
_DETAIL_KEYS = ("tables", "indexes", "columns", "gucs")


def _objects(payload: Mapping[str, Any]) -> List[str]:
    return [str(payload["sql_id"])] if not is_blank(payload.get("sql_id")) else [INSTANCE]


def _tables(evidence: Mapping[str, Any]) -> List[str]:
    return ["%s.%s" % (t.get("schema"), t.get("name")) for t in evidence.get("tables") or [] if isinstance(t, Mapping)]


def _detail_items(evidence: Mapping[str, Any], scope: Scope) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for key, (name, headers, to_row, spec) in zip(_DETAIL_KEYS, _DETAIL):
        rows = [to_row(r) for r in evidence.get(key) or [] if isinstance(r, Mapping)]
        out += table_items({"dimension": name, "headers": list(headers), "rows": rows}, spec, scope, SKILL)
    return out


def _fields(data: Mapping[str, Any], fields: Sequence[Tuple[str, str]], category: str, objects: Sequence[str],
            scope: Scope, extra: str = "", qual: str = "") -> List[Dict[str, Any]]:
    return [ex.note(category, "%s（%s）" % (metric, qual) if qual else metric, data[key], objects, scope, SKILL, extra)
            for key, metric in fields if not is_blank(data.get(key))]


def _verify_items(payload: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for c in [c for c in payload.get("verified_indexes") or [] if isinstance(c, Mapping)][:VERIFY_LIMIT]:
        table = "%s.%s" % (c.get("schema"), c.get("table"))
        extra = "（DDL：%s）" % truncate(c["ddl"]) if not is_blank(c.get("ddl")) else ""
        out += _fields(c, VERIFY_FIELDS, CATEGORY_VERIFY, [table] + list(objects), VERIFY_SCOPE, extra,
                       "索引列 %s" % c.get("columns"))
    note = payload.get("index_verify_note")
    return out + ([ex.note(CATEGORY_VERIFY, "说明", truncate(note, 120), objects, VERIFY_SCOPE, SKILL)]
                  if not is_blank(note) else [])


def _stats_items(text: Any, tables: Sequence[str], objects: Sequence[str], scope: Scope) -> List[Dict[str, Any]]:
    if is_blank(text):
        return []
    named = [t for t in tables if ex.table_named(str(text), [t])]
    return [ex.note(CATEGORY_STATS, "需先 ANALYZE", truncate(text, 120), named or objects, scope, SKILL)]


def _limit_items(text: Any, objects: Sequence[str], scope: Scope) -> List[Dict[str, Any]]:
    return ex.note_items(limit_lines(text)[:LIMIT_LINES], objects, scope, CATEGORY_LIMITS, SKILL)


def _runtime_items(payload: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    pid, plan = payload.get("runtime_plan_pid"), str(payload.get("runtime_plan") or "")
    who = (["会话 %s" % pid] if pid else []) + list(objects)
    scope = Scope(ex.NOW_LABELS[plankind.RUNTIME_NOW])
    out = (ex.plan_block(plan, plankind.TEXT[plankind.RUNTIME_NOW], "", who, scope, CATEGORY_RUNTIME, skill=SKILL)
           if pid and plan.strip() else [])
    return out + ex.note_items([payload.get("runtime_note")], who, scope, CATEGORY_RUNTIME, SKILL)


def _hour_scope(hour: Any) -> Scope:
    return at_scope(str(hour or ""), "%s 那一小时" % hour) or Scope("%s 那一小时" % hour)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _shown(data: Mapping[str, Any]) -> Dict[str, Any]:
    """突然 / 持续变慢的耗时与倍数按报告正文的精度取整(返回新字典);不是数的照旧。倍数像报告一样用原始耗时重算:
    JSON 里的 ratio 已取 2 位小数,再取 1 位会和报告差 0.1(两次取整)。"""
    avg, base = data.get("avg_ms"), data.get("baseline_ms")
    raw = avg / base if _number(avg) and _number(base) and base else data.get("ratio")

    def fix(key: str, value: Any) -> Any:
        value = raw if key == "ratio" else value
        return round(float(value), TREND_DIGITS) if key in _TREND_ROUND and _number(value) else value
    return {k: fix(k, v) for k, v in data.items()}


def _point(trend: Mapping[str, Any], hour: Any) -> Mapping[str, Any]:
    """trend.points 里小时标为 hour 的那一点;没有返回空。"""
    return next((p for p in trend.get("points") or [] if isinstance(p, Mapping) and p.get("hour") == hour), {})


def _onset(trend: Mapping[str, Any], hour: Any) -> str:
    """变慢起点照报告写快照区间(与 sqltrend.onset_span 同一写法);没记快照时刻返回空。小时标按结束快照取整,
    写「HH:00 那一小时」会被读成 HH:00 才开始变慢,实际起点可能早将近一小时。"""
    p = _point(trend, hour)
    return "变慢始于快照 %s 到快照 %s 之间" % (p["since"], p["until"]) if p.get("since") and p.get("until") else ""


def _relabel(scope: Scope, label: str) -> Scope:
    """只换说法,ts / begin / end 不动(台账按时刻比对评估窗口的行为不变);label 为空时原样返回。"""
    return Scope(label, ts=scope.ts, begin=scope.begin, end=scope.end) if label else scope


def _jump_scope(trend: Mapping[str, Any], jump: Mapping[str, Any]) -> Scope:
    return _relabel(_hour_scope(jump.get("hour")), _onset(trend, jump.get("hour")))


def _shift_scope(trend: Mapping[str, Any], shift: Mapping[str, Any]) -> Scope:
    base = window_scope(shift.get("hour"), shift.get("last_hour"), "持续变慢时段")
    onset = _onset(trend, shift.get("hour"))
    if not onset:
        return base
    until = _point(trend, shift.get("last_hour")).get("until")
    tail = "到最近一小时仍未回落" if shift.get("ongoing") else "%s 之后回落" % (
        "快照 %s" % until if until else shift.get("last_hour"))
    return _relabel(base, "%s，%s" % (onset, tail))


CHANGE_SIDES = (("after_plan", "hour", "变化后"), ("before_plan", "before_hour", "变化前"))


def _change_misestimates(ch: Mapping[str, Any], objects: Sequence[str], sql: Any) -> List[Dict[str, Any]]:
    """计划变化前后两份计划(语句历史里实际执行过的,带实际行数)各自估算与实际差得多的节点(v1.7.3 rc6):
    原来只记变化所在的小时,「变化后估 N 行、实际 M 行」只在报告正文里,台账里没有。"""
    out: List[Dict[str, Any]] = []
    for plan_key, hour_key, side in CHANGE_SIDES:
        if is_blank(ch.get(plan_key)):
            continue
        out += ex.misestimate_items(ch[plan_key], objects, _hour_scope(ch.get(hour_key)), SKILL,
                                    "%s（%s的计划）" % (CATEGORY_CHANGE, side), sql)
    return out


def _analyze_items(evidence: Mapping[str, Any], trend: Any, objects: Sequence[str]) -> List[Dict[str, Any]]:
    """这条语句用到的表最近一次自动 / 手工 ANALYZE 的时刻(从未收集过的不记);口径是收集那一刻(analyze_moment.py)。"""
    # 变化前按同一计划指纹在语句历史里最后记下的那一小时算(v1.7.3 rc9,analyze_moment.old_until)
    changes = analyze_moment.spans((trend.get("changes") or [])[:CHANGE_LIMIT], trend.get("history") or []) \
        if isinstance(trend, Mapping) else []
    out: List[Dict[str, Any]] = []
    for row in [r for r in evidence.get("freshness") or [] if isinstance(r, Mapping)]:
        table = "%s.%s" % (row.get("schema"), row.get("table"))
        for key, metric in analyze_moment.FIELDS:
            ts = analyze_moment.collected(row.get(key))
            if ts:
                out.append(ex.note(CATEGORY_ANALYZE, metric, ts, [table] + list(objects), at_scope(ts) or ANALYZE_SCOPE,
                                   SKILL, analyze_moment.relation(ts, changes)))
    return out


def _trend_items(trend: Any, objects: Sequence[str], sql: Any = "") -> List[Dict[str, Any]]:
    if not isinstance(trend, Mapping):
        return []
    out: List[Dict[str, Any]] = []
    if isinstance(trend.get("stats"), Mapping):
        out += [dict(i, confirmed=False) for i in _fields(trend["stats"], CUM_FIELDS, CATEGORY_CUM, objects, CUM_SCOPE)]
    jump = trend.get("jump")
    if isinstance(jump, Mapping):
        out += _fields(_shown(jump), JUMP_FIELDS, CATEGORY_JUMP, objects, _jump_scope(trend, jump))
    shift = trend.get("shift")
    if isinstance(shift, Mapping):
        out += _fields(_shown(shift), SHIFT_FIELDS, CATEGORY_SHIFT, objects, _shift_scope(trend, shift))
    for ch in [c for c in trend.get("changes") or [] if isinstance(c, Mapping)][:CHANGE_LIMIT]:
        out += _fields(ch, (("hour", "计划变化所在小时"), ("before_hour", "变化前那份计划所在小时")),
                       CATEGORY_CHANGE, objects, _hour_scope(ch.get("hour")))
        out += _change_misestimates(ch, objects, sql)
    return out + _trend_detail(trend, objects)


def _trend_detail(trend: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    sid = objects[0]
    points = [[sid, p.get("hour"), p.get("calls"), p.get("total_ms")]
              for p in trend.get("points") or [] if isinstance(p, Mapping)]
    hist = [[sid, h.get("hour"), h.get("runs"), h.get("avg_ms"), h.get("max_ms"), h.get("plan_sig")]
            for h in trend.get("history") or [] if isinstance(h, Mapping)]
    row_scope = lambda row: _hour_scope(row.get("小时"))                       # noqa: E731
    return (table_items({"dimension": "按小时趋势", "headers": ["sql_id", "小时", "执行次数", "总耗时(ms)"], "rows": points},
                        TableSpec(keys=("sql_id",), texts=("小时",), rank_by="总耗时(ms)"), HOURLY_SCOPE, SKILL, row_scope)
            + table_items({"dimension": "执行历史（按小时）",
                           "headers": ["sql_id", "小时", "执行次数", "平均耗时(ms)", "最大耗时(ms)", "计划指纹"], "rows": hist},
                          TableSpec(keys=("sql_id",), texts=("小时", "计划指纹")), HOURLY_SCOPE, SKILL, row_scope))


def _no_plan(payload: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    """没有计划的几种输出:记一条「未取到计划」,数值是技能的原话 / 原值。"""
    if payload.get("routed_to"):
        who = [str(payload["procedure"])] if not is_blank(payload.get("procedure")) else []
        return [ex.note(ex.CATEGORY_PLAN, ex.NO_PLAN_METRIC, "改用 %s" % payload["routed_to"], who + list(objects),
                        ex.NO_PLAN_SCOPE, SKILL, "（语句调用的是存储过程）")]
    if payload.get("skipped"):
        objs = [str(o) for o in payload.get("system_objects") or []][:3] or list(objects)
        return [ex.note(ex.CATEGORY_PLAN, ex.NO_PLAN_METRIC, payload.get("reason") or "skipped", objs, ex.NO_PLAN_SCOPE, SKILL)]
    if payload.get("status") == "running":
        who = list(objects) + (["会话 %s" % payload["pid"]] if not is_blank(payload.get("pid")) else [])
        return [ex.note(ex.CATEGORY_PLAN, ex.NO_PLAN_METRIC, truncate(payload.get("note") or "running", 120), who,
                        ex.NO_PLAN_SCOPE, SKILL)]
    extra = "（%s）" % truncate(payload["next_step"]) if not is_blank(payload.get("next_step")) else ""
    return [ex.note(ex.CATEGORY_PLAN, ex.NO_PLAN_METRIC, truncate(payload.get("reason") or payload.get("plan_skipped"), 120),
                    objects, ex.NO_PLAN_SCOPE, SKILL, extra)] + _trend_items(payload.get("trend"), objects,
                                                                             payload.get("original_sql"))


def _tuned(payload: Mapping[str, Any], objects: Sequence[str]) -> List[Dict[str, Any]]:
    ev = payload["evidence"]
    tables, kind = _tables(ev), plankind.of_explain(bool(ev.get("analyzed")))
    scope = Scope(ex.NOW_LABELS[kind])
    plan = ev.get("plan")
    return (ex.plan_block(plan, plankind.TEXT[kind], payload.get("source"), objects, scope, ex.CATEGORY_PLAN,
                          payload.get("original_sql"), SKILL)
            + ex.risk_items(ev.get("findings"), objects, scope, SKILL, tables) + udfcond.items(plan, objects, scope, SKILL)
            + _verify_items(payload, objects) + _stats_items(payload.get("stats_prerequisite"), tables, objects, scope)
            + _limit_items(payload.get("limits"), objects, scope) + _runtime_items(payload, objects)
            + _trend_items(payload.get("trend"), objects, payload.get("original_sql"))
            + _analyze_items(ev, payload.get("trend"), objects) + _detail_items(ev, scope)
            + ex.node_items(plan, scope, SKILL, tables))


def convert(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise RecordError("gaussdb-sqltune 的输出不是 JSON 对象")
    objects = _objects(payload)
    if isinstance(payload.get("evidence"), Mapping):
        return _tuned(payload, objects)
    if any(payload.get(k) for k in ("routed_to", "skipped", "plan_skipped")) or payload.get("status") == "running":
        return _no_plan(payload, objects)
    raise RecordError("gaussdb-sqltune 的输出缺 evidence,也不是转交 / 跳过 / 执行中的形状")
