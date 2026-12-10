"""历史计划用过、现在索引目录里没有的索引(1.6.2):把「删了索引」直接对出来。

起因:索引被删以后,对象目录只记现存对象,变更记录里看不到它;这条语句自己又往往在删之前跑得快、没进执行历史
(只记慢执行),「计划变没变」比不出来。可同一张表上别的语句的历史计划里还留着「Index Scan using <名> on <表>」。
把这些索引名和现在的索引清单一比,历史上用过、现在查不到的,就是被删(或改名)的索引。

只在 Trend 判出了变慢起点时才查(这时才需要回答「是不是删了索引」),不新增取数脚本:
  health.slow_sql       语句清单(按文本里出现的表名挑同表的语句,最多 MAX_PEERS 条)
  sqltune.exec_history  这些语句近 N 天的历史计划(计划只在变化时给出)
取不到只写进说明,不影响调优主流程。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass
from typing import Iterable, List, Sequence, Tuple

LIST_SCRIPT = "health.slow_sql"
HISTORY_SCRIPT = "sqltune.exec_history"
ALL_STATEMENTS_MS = -1
LIST_LIMIT = 1000
MAX_PEERS = 5
_USING_RE = re.compile(r"\bIndex(?: Only)? Scan(?: Backward)? using (\S+) on (?:\S+\.)?(\S+)")


@dataclass(frozen=True)
class LostIndex:
    name: str
    table: str
    sql_id: str          # 哪条语句的历史计划里用过
    hour: str            # 那份计划记在哪个小时


def used_indexes(plan: str) -> List[Tuple[str, str]]:
    """计划文本里 Index Scan / Index Only Scan 用到的 (索引名, 表名),都小写。"""
    return [(m.group(1).strip('"').lower(), m.group(2).strip('"').lower()) for m in _USING_RE.finditer(plan or "")]


def _mentions(query: str, tables: Iterable[str]) -> bool:
    low = (query or "").lower()
    return any(re.search(r"(?<![\w$])%s(?![\w$])" % re.escape(t), low) for t in tables)


def peers(rows: Sequence[dict], sql_id: str, tables: Sequence[str]) -> Tuple[str, ...]:
    """清单里文本提到这些表的其他语句(去重,保持清单顺序,最多 MAX_PEERS 条)。"""
    out: List[str] = []
    for r in rows:
        sid = str(r.get("unique_sql_id") or "").strip()
        if sid and sid != str(sql_id) and sid not in out and _mentions(str(r.get("query") or ""), tables):
            out.append(sid)
    return tuple(out[:MAX_PEERS])


def compare(history: Iterable[Tuple[str, str, str]], tables: Sequence[str],
            current: Iterable[str]) -> Tuple[LostIndex, ...]:
    """history:(sql_id, 小时, 计划)。计划里用在这些表上、现在清单里没有的索引,每个索引只报最近一次。"""
    names = {n.lower() for n in current}
    wanted = {t.lower() for t in tables}
    latest = {}
    for sid, hour, plan in history:
        for name, table in used_indexes(plan):
            if table in wanted and name not in names and hour >= latest.get(name, LostIndex("", "", "", "")).hour:
                latest = {**latest, name: LostIndex(name, table, sid, hour)}
    return tuple(sorted(latest.values(), key=lambda x: x.name))


def find(runner, sql_id: str, tables: Sequence[str], current: Sequence[str], own_history: Sequence = (),
         days: int = 7) -> Tuple[Tuple[LostIndex, ...], str]:
    """(找到的索引, 说明)。own_history 是这条语句自己的 HistHour(sqltrend 已取过,不重复取)。"""
    from sqltrend import _try, parse_history  # noqa: PLC0415 —— sqltrend 导入本模块,用时再取
    if not tables:
        return (), ""
    rows, err = _try(runner, LIST_SCRIPT, {"threshold_ms": ALL_STATEMENTS_MS, "limit": LIST_LIMIT})
    if err:
        return (), "同表其他语句的历史计划暂不可得(%s)。" % err
    history = [(str(sql_id), h.hour, h.plan) for h in own_history if h.plan]
    for sid in peers(rows or [], sql_id, tables):
        if not sid.lstrip("-").isdigit():
            continue
        hrows, herr = _try(runner, HISTORY_SCRIPT, {"sid": int(sid), "days": days})
        history += [(sid, h.hour, h.plan) for h in parse_history(hrows or []) if h.plan] if not herr else []
    return compare(history, tables, current), ""
