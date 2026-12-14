"""计划证据里的关键事实写进台账(1.6.2):趋势、运行态计划、统计信息陈旧。

起因:台账里 sqltune 的条目原先只有估算计划和索引目录。Trend 已经算出「突然变慢 / 持续变慢」、
运行态计划已经取到、限制说明里已经请 DBA ANALYZE,这些都停在报告正文里,首诊的处置候选与 render
的证据门核「时间吻合 / 量级贡献」时没有实测可引。这里把它们换成台账能用的句子与条目:
  - 语句编号、趋势、运行态计划接在计划证据(metric=observed_plan)的摘要后面;
  - 统计信息陈旧单列一条(metric=stale_stats):表、统计行数(reltuples)、实时行数、计划里按几行估,
    便于首诊据此给「收集统计信息」的处置。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Optional, Tuple

import sqlinflight
from sqltrend import end_text, onset_span
from common import statsrows
from common.evidence.ledger import EvidenceItem

STALE_SOURCE = "sqltune.plan"     # 与计划证据同一来源(台账的引用核对认这个来源),靠 metric 区分
STALE_METRIC = "stale_stats"
RUNTIME_MAX = 2000              # 运行态计划进摘要最多这么多字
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
    """计划证据摘要后面接上语句编号、趋势、消失的索引与运行态计划(都在「已核对索引目录」之后,不影响按计划段识别算子)。"""
    trend = getattr(tr, "trend", None)
    extra = [s for s in (id_sentence(tr), trend_sentence(trend), sqlinflight.ledger_sentence(trend),
                         lost_sentence(trend, sql_id_of(tr)), runtime_sentence(tr)) if s]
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
