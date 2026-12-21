"""计划证据里的关键事实写进台账(1.6.2):趋势、运行态计划、统计信息陈旧。

起因:台账里 sqltune 的条目原先只有估算计划和索引目录。Trend 已经算出「突然变慢 / 持续变慢」、
运行态计划已经取到、限制说明里已经请 DBA ANALYZE,这些都停在报告正文里,首诊的处置候选与 render
的证据门核「时间吻合 / 量级贡献」时没有实测可引。这里把它们换成台账能用的句子与条目:
  - 语句编号、趋势、运行态计划接在计划证据(metric=observed_plan)的摘要后面;
  - 统计信息陈旧单列一条(metric=stale_stats):表、统计行数(reltuples)、实时行数、计划里按几行估,
    便于首诊据此给「收集统计信息」的处置。
  - (v1.7.3 rc8)计划变化(语句历史里实际执行过的计划,变化前后的节点)、这条语句用到的表最近一次 ANALYZE 的时刻
    (与计划变化的小时对照,common/skillrecord/analyze_moment.py)、通用计划遇上倾斜列的估算(genericskew)也接在计划证据
    后面:plan-branch 只写这一条计划证据,原先这三样只在 sqltune 报告正文里,台账里引不到。带绑定参数占位的计划
    与现做 EXPLAIN 连接方式不同时,再接一句两者之差(bindcontrast.py)。
  - (v1.7.3 rc9)对得上某次计划变化的统计收集时刻写成这次换计划的触发,与换计划同一句,不再另起一句;收集时刻按变化前
    的计划(同一指纹)最后记下的小时比;计划变化那句末尾写明别的时段没有换计划的读数,问到时只能写成推测。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import List, Optional, Tuple

import bindcontrast
import genericskew
import sqlinflight
from sqltrend import end_text, onset_span
from common import statsrows
from common.skillrecord import analyze_moment
from common.evidence.ledger import EvidenceItem

STALE_SOURCE = "sqltune.plan"     # 与计划证据同一来源(台账的引用核对认这个来源),靠 metric 区分
STALE_METRIC = "stale_stats"
RUNTIME_MAX = 2000              # 运行态计划进摘要最多这么多字
CHANGES_SHOWN = 2               # 计划变化最多写最近几次
# 统计行数少估的判定与 sqltune 新鲜度、gaussdb-health 同一套(common/statsrows.py);这里只给台账的括注
_ROWS_NOTE = {
    statsrows.KIND_ZERO: "(统计记成 0 行,优化器按极少行数估,计划会严重偏离;ANALYZE 时数据尚未可见,不是之后长大了)",
    statsrows.KIND_UNDER: "(统计行数远少于实际,优化器少估行数,计划会偏离)",
}


def trend_sentence(trend) -> str:
    """Trend 的判定结果 → 一句实测;没有突然 / 持续变慢时空串。"""
    parts = []
    jump = getattr(trend, "jump", None)
    if jump is not None:
        parts.append("突然变慢:始于%s,这一段平均 %.1f ms,是此前 24 小时中位数 %.1f ms 的 %.1f 倍"
                     % (onset_span(trend, jump.hour), jump.avg_ms, jump.baseline_ms, jump.ratio))
    shift = getattr(trend, "shift", None)
    if shift is not None:
        parts.append("持续变慢:始于%s,从这一段起连续 %d 个有执行的小时平均 %.1f ms,是起点前中位数 %.1f ms 的 %.1f 倍,%s"
                     % (onset_span(trend, shift.hour), shift.hours, shift.avg_ms, shift.baseline_ms, shift.ratio,
                        "到最近一小时仍未回落" if shift.ongoing else "%s 之后回落" % end_text(trend, shift.last_hour)))
    return ("趋势(实测,WDR 快照相减):" + ";".join(parts)) if parts else ""


CHANGE_TEXT = "%s 那一小时起换了计划,变化前(%s)是 %s,变化后是 %s"
# 变化前那份计划的正文只在指纹变了的那一小时记一次(sqltrend.plan_changes 的 before_hour),之后同一指纹的小时不带正文。
# 同一指纹最后记下的小时晚于它时写明,统计收集时刻也按它比(v1.7.3 rc9):按带正文的那一小时比,旧计划还在跑的
# 那几天里的收集会被说成在两份计划之间
OLD_UNTIL = ",变化前的计划一直记到 %s 那一小时"
# 统计收集时刻与某次计划变化对得上(analyze_moment.relation)时,写成这次换计划的触发、与换计划同一句(v1.7.3 rc9):
# 原先另起一句「统计收集时刻」,回答写了换计划、漏了触发的时刻。在两份计划之间的先后确定;落在变化那一小时内的
# 小时粒度先后取不到,照写
TRIGGER_AFTER = "%s 更新统计信息后"
TRIGGER_SAME_HOUR = "%s 更新统计信息的同一小时里(先后取不到)"
# 问到别的时段(「之前那次也一样吗」)(v1.7.3 rc9):语句历史里的换计划都写在这一句时,别的时段没有换计划的读数
COVERAGE = ";语句历史里换计划的只有上面这些,问到别的时段只能写「那段没取到换计划的读数,只能推测是同一机制」"


def moments(tr) -> Tuple[Tuple[str, str], ...]:
    """这条语句用到的表最近一次自动 / 手工 ANALYZE → ((时刻, 「模式.表 最近一次自动 ANALYZE」), ...);从未收集过的不列。"""
    return tuple((ts, "%s.%s %s" % (f.schema, f.table, label))
                 for f in getattr(getattr(tr, "evidence", None), "freshness", ()) or ()
                 for key, label in analyze_moment.FIELDS if (ts := analyze_moment.collected(getattr(f, key, ""))))


def old_until(trend, change) -> str:
    """变化前的计划(同一计划指纹)在语句历史里最后记下的那一小时(analyze_moment.old_until)。"""
    return analyze_moment.old_until(getattr(trend, "history", ()) or (), change.hour, change.before_hour)


def spans(trend, changes) -> List[Tuple[str, str]]:
    """[(变化所在小时, 变化前的计划最后记下的小时)],给 analyze_moment.relation 比。"""
    return analyze_moment.spans(changes, getattr(trend, "history", ()) or ())


def _trigger(ts: str, what: str, span: Tuple[str, str]) -> str:
    """一个统计收集时刻作这次换计划的触发;与这次变化对不上时空串。"""
    rel = analyze_moment.relation(ts, [span])
    if not rel:
        return ""
    pattern = TRIGGER_SAME_HOUR if rel == analyze_moment.IN_CHANGE_HOUR % span else TRIGGER_AFTER
    return pattern % ("%s %s" % (ts, what))


def _change_part(trend, change, found) -> str:
    span = (change.hour, old_until(trend, change))
    lead = "、".join(t for ts, what in found if (t := _trigger(ts, what, span)))
    return (lead + "," if lead else "") + CHANGE_TEXT % (
        change.hour, change.before_hour, " / ".join(sqlinflight.nodes(change.before_plan)[:sqlinflight.NODES_MAX]),
        " / ".join(sqlinflight.nodes(change.after_plan)[:sqlinflight.NODES_MAX])) + (
        OLD_UNTIL % span[1] if span[1] != change.before_hour else "")


def change_sentence(trend, found=()) -> str:
    """计划变化(语句历史里实际执行过的计划,按节点结构比出的)→ 一句实测,对得上的统计收集时刻写成触发;没有变化时空串。"""
    every = tuple(getattr(trend, "changes", ()) or ())
    changes = every[-CHANGES_SHOWN:]
    parts = [_change_part(trend, c, found) for c in changes]
    whole = COVERAGE if len(every) <= CHANGES_SHOWN else ""
    return (analyze_moment.CHANGE_HEAD + ";".join(parts) + misestimate_clause(changes) + whole) if parts else ""


# 变化后那份计划(语句历史里带实际行数)里少估最严重的扫描节点(v1.7.3 rc8):plan-branch 的计划证据原先只有节点名,
# 「估算几行、实际几行、少估几倍」只在 record 那一路有;口径同首诊换计划的估算偏差(window_sql.misestimate)
MISEST_TEXT = ";变化后计划里少估最严重的扫描节点:%s 估算 %d 行、实际 %d 行,少估 %.1f 倍"


def misestimate_clause(changes) -> str:
    """最近一次变化之后那份计划里少估最严重的扫描;计划里没有实际行数或都没少估时空串。"""
    from common.triage import window_sql     # 用到时才引入,不让 sqltune 单独运行时加载首诊整包
    hit = window_sql.misestimate(getattr(changes[-1], "after_plan", "")) if changes else None
    return MISEST_TEXT % (hit[0], hit[1], hit[2], hit[2] / max(hit[1], 1)) if hit else ""


def analyze_sentence(tr) -> str:
    """这条语句用到的表最近一次自动 / 手工 ANALYZE 的时刻,与计划变化的小时对照;已在计划变化里写成触发的不重复;
    一张都没有可写的时空串。"""
    trend = getattr(tr, "trend", None)
    every = tuple(getattr(trend, "changes", ()) or ())
    known, told = spans(trend, every), spans(trend, every[-CHANGES_SHOWN:])
    bits = ["%s %s%s" % (what, ts, analyze_moment.relation(ts, known))
            for ts, what in moments(tr) if not analyze_moment.relation(ts, told)]
    return (analyze_moment.ANALYZE_HEAD + ";".join(bits)) if bits else ""


def skew_sentence(tr) -> str:
    """通用计划遇上倾斜列的估算(按列统计算的,genericskew);没有时空串。"""
    found = [f.detail for f in getattr(getattr(tr, "evidence", None), "findings", ()) or ()
             if getattr(f, "kind", "") == genericskew.KIND]
    return (analyze_moment.SKEW_HEAD + ";".join(found)) if found else ""


def runtime_sentence(tr) -> str:
    plan = (getattr(tr, "runtime_plan", "") or "").strip()
    if not plan or sqlinflight.foreign(tr):         # 取到的是别的语句的计划:不记成这条语句的实测
        return ""
    body = plan if len(plan) <= RUNTIME_MAX else plan[:RUNTIME_MAX] + "…(更长,见 sqltune 输出)"
    return "运行态计划(pid=%s,语句正在执行时取的):%s" % (getattr(tr, "runtime_plan_pid", 0), body)


def sql_id_of(tr) -> str:
    """按语句编号调优(或按文本找到了唯一编号)时的 unique_sql_id;没有或不是整数时给空。"""
    sql_id = str(getattr(tr, "sql_id", "") or "").strip()
    return sql_id if re.fullmatch(r"-?\d+", sql_id) else ""


UNCHECKED_NOTE = "(按语句统计里正文的前段对上,全文未核对)"


def id_sentence(tr) -> str:
    """计划证据写明本次语句的编号(1.6.2):原先只写 SQL 正文,首诊用编号点名同一条语句时,
    写作素材把这个编号当成未采用的对象列进「正文禁提」,正文就讲不出用户要找的语句号。"""
    sql_id = sql_id_of(tr)
    if not sql_id:
        return ""
    # 按文本调优、编号只按语句统计正文前段唯一对上(全文没核对,sqlidfind 的 checked=False)时照写编号,但注明未核对
    cands = getattr(getattr(tr, "id_lookup", None), "candidates", ()) or ()
    unchecked = any(str(getattr(c, "sql_id", "")) == sql_id and getattr(c, "checked", True) is False for c in cands)
    return "本次语句的编号(unique_sql_id):%s%s" % (sql_id, UNCHECKED_NOTE if unchecked else "")


def _lost_owner(entry_sql_id, sql_id: str) -> str:
    """历史计划是哪条语句的:本条 → 「这条语句」;已知本条编号而对不上 → 「同表另一条语句」;本条编号未知 → 「语句」。"""
    if not sql_id:
        return "语句"
    return "这条语句" if str(entry_sql_id).strip() == sql_id else "同表另一条语句"


def lost_sentence(trend, sql_id: str = "") -> str:
    lost = getattr(trend, "lost", ()) or ()
    if not lost:
        return ""
    return "历史计划用过、现在索引目录里没有的索引(实测):" + ";".join(
        "%s(表 %s,%s %s 在 %s 用过)" % (x.name, x.table, _lost_owner(x.sql_id, sql_id), x.sql_id, x.hour)
        for x in lost)


def with_facts(summary: str, tr) -> str:
    """计划证据摘要后面接上语句编号、趋势、计划变化、统计收集时刻、通用计划估算、消失的索引与运行态计划
    (都在「已核对索引目录」之后,不影响按计划段识别算子)。"""
    trend = getattr(tr, "trend", None)
    extra = [s for s in (id_sentence(tr), trend_sentence(trend), change_sentence(trend, moments(tr)),
                         analyze_sentence(tr), skew_sentence(tr), bindcontrast.ledger_sentence(tr),
                         sqlinflight.ledger_sentence(trend), lost_sentence(trend, sql_id_of(tr)),
                         runtime_sentence(tr)) if s]
    return "。".join([summary] + extra) if extra else summary


def _stale_tables(tr) -> Tuple[str, ...]:
    for item in getattr(tr, "limits", ()) or ():
        if isinstance(item, tuple) and item[0] == "stale_stats":
            return tuple(t for t in str(item[1].get("tables", "")).split("、") if t)
    return ()


def _plan_rows(plan: str, table: str) -> Optional[int]:
    m = re.search(r"Scan(?: Backward)?(?: using \S+)? on (?:\S+\.)?%s\b[^(\n]*\(cost=[\d.]+\.\.[\d.]+ rows=(\d+)"
                  % re.escape(table), plan or "")
    return int(m.group(1)) if m else None


def _stale_line(ev, qualified: str) -> str:
    name = qualified.split(".")[-1]
    info = next((t for t in ev.tables if t.name == name), None)
    fresh = next((f for f in getattr(ev, "freshness", ()) if f.table == name), None)
    if info is None:
        return "%s 统计信息陈旧" % qualified
    line = "%s 统计行数(reltuples)%d" % (qualified, info.tuples)
    if fresh is not None:
        line += ",实时行数(n_live_tup)%d,上次 ANALYZE %s" % (fresh.live_tuples, fresh.last_analyze or "未知")
    rows = _plan_rows(ev.plan, name)
    if rows is not None:
        line += ",计划里这张表按 %d 行估" % rows
    if fresh is not None:
        line += _ROWS_NOTE.get(statsrows.kind(info.tuples, fresh.live_tuples), "")
    return line


def stale_items(tr, ts: str) -> Tuple[EvidenceItem, ...]:
    """统计信息陈旧 → 单列一条台账证据;没有陈旧的表时空元组。"""
    tables = _stale_tables(tr)
    if not tables:
        return ()
    summary = "统计信息陈旧(sqltune 核对 pg_class 与 pg_stat 的实测):" + ";".join(
        _stale_line(tr.evidence, t) for t in tables) + "。收集统计信息(ANALYZE)由 DBA 在低峰人工执行。"
    return (EvidenceItem(id="", source=STALE_SOURCE, category="sql", summary=summary, metric=STALE_METRIC,
                         objects=tables, ts=ts),)
