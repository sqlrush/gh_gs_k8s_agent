"""正在进行的 VACUUM:autovacuum worker 此刻在清哪些表;持有事务号的会话里,哪些只是在做 lazy VACUUM。纯函数。

1.6.2,两件事:
  · 表正被 autovacuum worker 清理时,「autovacuum 没追上」(R1)不成立 —— 它正在追。照报 R1 会把例行清理说成问题,
    诱导人另起一条手工 VACUUM。
  · lazy VACUUM(包括 autovacuum worker 做的清理)带着「正在 VACUUM」的标记,别的 VACUUM 计算回收下限时会跳过它,
    它持有的事务号不挡死元组回收。把它列成「回收阻塞源」,R4 就会每张表都命中、失去区分度,还会把人引去处理它。
    VACUUM FULL、带 ANALYZE 的(分析阶段要拿快照)不在此列,照旧算。
只看语句开头(pg_stat_activity.query),不解析整条 SQL。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Dict, Mapping, Optional

from common.grmp.values import as_float, is_null

RUNNING_KEY = "autovacuum_running_s"      # 风险表的行上:这张表正被 autovacuum worker 清理了多少秒

# autovacuum worker 的语句形如「autovacuum: VACUUM [ANALYZE] <schema.table> [(to prevent wraparound)]」;只认 VACUUM,
# 只做 ANALYZE 的不回收死元组
_WORKER_VACUUM = re.compile(r"^\s*autovacuum:\s*VACUUM\b(?:\s+ANALYZE\b)?\s+(?P<name>\S+)", re.I)
_LAZY = re.compile(r"^\s*(?:autovacuum:\s*)?VACUUM\b", re.I)
_NOT_LAZY = re.compile(r"\b(?:FULL|ANALYZE|ANALYSE)\b", re.I)


def _norm(name: str) -> str:
    return ".".join(p.strip().strip('"').lower() for p in str(name).split("."))


def worker_table(query) -> Optional[str]:
    """autovacuum worker 在 VACUUM 的表(规范化的 schema.table);只做 ANALYZE 或认不出时 None。"""
    m = _WORKER_VACUUM.match(str(query or ""))
    return _norm(m.group("name")) if m else None


def find_row(rows, name: str, schema_key: str = "schema", table_key: str = "table"):
    """在表行里找 name(schema.table,语句里没写 schema 时按表名)对应的那一行;找不到 None。"""
    for row in rows or ():
        bare = _norm(str(row.get(table_key) or ""))
        if name in ("%s.%s" % (_norm(str(row.get(schema_key) or "")), bare), bare):
            return row
    return None


def vacuuming(workers) -> Dict[str, float]:
    """autovacuum worker 此刻在清的表 → 已运行秒数(同一张表有多个 worker 取最长;秒数取不到记 0)。"""
    out: Dict[str, float] = {}
    for w in workers or ():
        m = _WORKER_VACUUM.match(str(w.get("query") or ""))
        if not m:
            continue
        age = w.get("xact_age_s")
        secs = 0.0 if is_null(age) else as_float(age)
        name = _norm(m.group("name"))
        out[name] = max(secs, out.get(name, 0.0))
    return out


def running_on(table: Mapping, running: Mapping[str, float]) -> Optional[float]:
    """这张表是不是正被 autovacuum worker 清理(先按 schema.table 对,语句里没写 schema 时按表名对)。"""
    bare = _norm(str(table.get("table") or ""))
    full = "%s.%s" % (_norm(str(table.get("schema") or "")), bare)
    if full in running:
        return running[full]
    return running.get(bare)


def mark(table: Mapping, running: Mapping[str, float]) -> dict:
    """返回带上 RUNNING_KEY 的新行(不改原行);不在清理中的原样复制。"""
    secs = running_on(table, running)
    return dict(table) if secs is None else dict(table, **{RUNNING_KEY: secs})


def is_lazy_vacuum(query) -> bool:
    """语句是不是 lazy VACUUM(含 autovacuum worker 的清理):不挡别的 VACUUM 回收死元组。"""
    q = str(query or "")
    return bool(_LAZY.match(q)) and not _NOT_LAZY.search(q)


def _blocked_since_last(table: Mapping, blocker_age_s) -> bool:
    """阻塞源比这张表上次 autovacuum 还老(或说不清)时 True:上次清理以来的死元组基本都在它之后,这一轮回收不了。"""
    last = table.get("last_autovacuum_age_s")
    if blocker_age_s is None or is_null(last):
        return True
    return as_float(blocker_age_s) >= as_float(last)


def running_note(table: Mapping, blocked: bool = False, blocker_age_s: Optional[float] = None) -> str:
    """表正被 autovacuum 清理时的一句提示。blocked:有回收阻塞源(R4),这一轮回收不了阻塞源开始以来的死元组 ——
    阻塞源比上次清理还老(或年龄说不清)时,跑完也降不下来、一轮接一轮空跑,要先处理阻塞源;阻塞源才开始不久时,
    更早那批照常回收,会回落一部分。blocker_age_s:最老阻塞源已持续的秒数,说不清为 None(按前一种说)。"""
    secs = table.get(RUNNING_KEY)
    if secs is None:
        return ""
    head = "这张表此刻正被 autovacuum 清理（已运行 %.0f 秒）" % as_float(secs)
    if blocked and _blocked_since_last(table, blocker_age_s):
        return (head + "，但回收阻塞源比它上次清理还老 —— 上次清理以来的死元组基本都在阻塞源之后，这一轮回收不了，"
                "跑完死元组也降不下来（一轮接一轮空跑）；先处理阻塞源，它还在时另起手工 VACUUM 同样回收不了；"
                "它结束后这一轮也清不掉（能回收到哪儿在这一轮开始时就定下了），要等下一轮清理才见效。")   # (v1.7.2 rc9)
    if blocked:
        return (head + "，回收阻塞源才持续约 %.0f 秒：这一轮能回收它开始之前产生的死元组，它开始以来这一段回收不了 —— "
                "死元组会回落一部分；不要另起手工 VACUUM，阻塞源结束后下一轮再清干净。" % as_float(blocker_age_s))
    return head + "，死元组会随它跑完回落 —— 先等它跑完再看，不要另起手工 VACUUM。"
