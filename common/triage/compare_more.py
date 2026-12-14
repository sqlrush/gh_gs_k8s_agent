"""时段对比(diagnose.py compare)补的两样:基线窗口里没有的语句、两个窗口的解析 / 计划耗时(1.6.2)。

**为什么要有。** diag.sql_baseline_compare 按「增量」排、基线里没有的语句(没有增量)排在最后再截前 N 条:
基线窗口里还没有、这一窗口耗时最多的语句(比如上周之后才上线的)被截掉;窗口中途才出现的语句(起点快照里还没有)
整条不进对比。问「比平时多了什么」时恰恰漏掉新上的那条。对比也不看时间模型:常量拼进语句、每次都要重新解析时,
解析 / 计划耗时暴涨在语句排行里看不出来。

**基线里没有的语句。** 与 gaussdb-wdr、gaussdb-topsql 同一规则取累计值(topsql.snap_statement):故障窗口终点取前
END_TOP 条,起点与基线窗口终点按 PROBE_WIDTH 取宽。窗口内的量 = 终点 − 起点;起点没截断(返回行数不到取数宽度)
时起点里查不到 = 那一刻还没有这条语句、按零算,截断了就不判。基线窗口终点里查不到(同样要没截断)= 基线窗口里
没有这条语句。按窗口内耗时取最大的几条;事务控制(COMMIT 等)与运维语句不列。

**解析 / 计划耗时。** 两个窗口各取一次 waitevent.instance_time(与 gaussdb-waitevent 同一条脚本),
算 PARSE_TIME + REWRITE_TIME + PLAN_TIME 占 DB_TIME 的比例(口径同 parse_time.shares)。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..evidence.ledger import EvidenceItem
from ..grmp.safe_call import safe_run
from . import parse_time
from .sql_delta import is_maintenance_sql, is_txn_control

SNAP_SCRIPT = "topsql.snap_statement"
TIME_SCRIPT = parse_time.INSTANCE_SCRIPT
END_TOP = 500                 # 与 topsql 时间段榜终点同一宽度
PROBE_WIDTH = 5000
NEW_MAX = 2
NEW_MIN_SHARE_PCT = 5.0       # 占故障段数据库总耗时不到这么多的新语句不列(取不到总耗时时照列)
NEW_SOURCE = "compare.new_sql"
PARSE_SOURCE = "compare.parse_time"
JOB_KEYS = ("new_end", "new_begin", "new_base", "cur_time", "base_time")


def jobs(runner: Any, cur_b: int, cur_e: int, base_b: int, base_e: int) -> Dict[str, Callable[[], Any]]:
    return {
        "new_end": lambda: safe_run(runner, SNAP_SCRIPT, {"snap": cur_e, "limit": END_TOP}),
        "new_begin": lambda: safe_run(runner, SNAP_SCRIPT, {"snap": cur_b, "limit": PROBE_WIDTH}),
        "new_base": lambda: safe_run(runner, SNAP_SCRIPT, {"snap": base_e, "limit": PROBE_WIDTH}),
        "cur_time": lambda: safe_run(runner, TIME_SCRIPT, {"b": cur_b, "e": cur_e}),
        "base_time": lambda: safe_run(runner, TIME_SCRIPT, {"b": base_b, "e": base_e}),
    }


def _num(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _by_id(rows: Optional[Sequence[Mapping[str, Any]]]) -> Optional[Dict[str, Mapping[str, Any]]]:
    """取数宽度内的累计值;没取到或截断了(查不到说明不了什么)为 None。"""
    if rows is None or len(rows) >= PROBE_WIDTH:
        return None
    return {str(r.get("unique_sql_id") or ""): r for r in rows}


def _window(end: Mapping[str, Any], begin: Optional[Mapping[str, Any]], key: str) -> Optional[float]:
    last = _num(end.get(key))
    first = _num(begin.get(key)) if begin is not None else 0.0
    return None if last is None or first is None else last - first


def new_statements(end_rows: Sequence[Mapping[str, Any]], begin_rows: Optional[Sequence[Mapping[str, Any]]],
                   base_rows: Optional[Sequence[Mapping[str, Any]]], listed: Sequence[str] = (),
                   cur_db_ms: Optional[float] = None) -> Tuple[Dict[str, Any], ...]:
    """基线窗口里没有、这一窗口耗时最多的语句(最多 NEW_MAX 条)。起点或基线终点没取到 / 截断了:不判。"""
    begin, base = _by_id(begin_rows), _by_id(base_rows)
    if begin is None or base is None:
        return ()
    found = []
    for row in end_rows or ():
        sid, query = str(row.get("unique_sql_id") or ""), str(row.get("query") or "")
        if not sid or sid in base or sid in listed:
            continue
        start = begin.get(sid)
        total, calls = _window(row, start, "total_sec"), _window(row, start, "calls")
        if not total or total <= 0 or not calls or calls <= 0:
            continue
        if is_maintenance_sql(query) or is_txn_control(query, total * 1000.0 / calls, calls):
            continue
        share = round(total * 1000.0 * 100.0 / cur_db_ms, 1) if cur_db_ms else None
        if share is not None and share < NEW_MIN_SHARE_PCT:
            continue
        found.append({"sql_id": sid, "calls": int(calls), "total_sec": round(total, 1),
                      "cpu_sec": _window(row, start, "cpu_sec"), "share_pct": share, "fresh": start is None,
                      "query": " ".join(query.split())})
    found.sort(key=lambda f: (-f["total_sec"], f["sql_id"]))
    return tuple(found[:NEW_MAX])


def new_sql_text(item: Mapping[str, Any]) -> str:
    cpu = "（CPU %.0f 秒）" % item["cpu_sec"] if item.get("cpu_sec") is not None else ""
    share = "，占故障段数据库总耗时 %.1f%%" % item["share_pct"] if item.get("share_pct") is not None else ""
    fresh = "；故障窗口起点快照里还没有它，是窗口内新出现的" if item.get("fresh") else ""
    return ("sql_id=%s：〔基线窗口里没有〕这一窗口执行 %d 次、累计 %.1f 秒%s%s%s；语句 %s"
            % (item["sql_id"], item["calls"], item["total_sec"], cpu, share, fresh, item["query"][:80]))


def parse_line(cur: Optional[Tuple[float, float, float]], base: Optional[Tuple[float, float, float]]) -> str:
    """两窗口的解析 / 计划耗时对比一句;任一窗口取不到时为空。"""
    if cur is None or base is None:
        return ""
    return ("解析、重写、计划耗时：故障段 %.1f 秒（占数据库总耗时 %.1f%%）vs 基线段 %.1f 秒（%.1f%%）"
            % (cur[0], cur[2], base[0], base[2]))


def _parse_risen(cur, base) -> bool:
    return (cur is not None and base is not None and cur[2] >= parse_time.SHARE_PCT
            and cur[2] >= parse_time.RISE_RATIO * max(base[2], 0.1))


def evidence(new_sqls: Sequence[Mapping[str, Any]], cur, base) -> List[EvidenceItem]:
    facts = [EvidenceItem(
        id="", source=NEW_SOURCE, kind="measured", category="sql", metric="sql_window_new", value=item["total_sec"],
        contribution_pct=item.get("share_pct"), objects=(item["sql_id"],), summary=new_sql_text(item), confirmed=True)
        for item in new_sqls]
    if _parse_risen(cur, base):
        facts.append(EvidenceItem(
            id="", source=PARSE_SOURCE, kind="measured", category="time_model", metric=parse_time.METRIC,
            value=cur[2], baseline=base[2], summary=parse_line(cur, base) + "：语句每次执行都在重新解析、生成计划，解析耗时推高 CPU",
            confirmed=True))
    return facts
