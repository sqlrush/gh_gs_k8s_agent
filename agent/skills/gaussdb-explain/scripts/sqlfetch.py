"""Resolve a unique_sql_id to SQL text (port of internal/probe/sqlfetch.go).

statement_history first (literal values), dbe_perf.statement as the normalized
fallback. The id is parsed as an integer and inlined (safe: int-validated).

openGauss caps the SQL text it retains in its stat views (track_activity_query_size,
default 1024 bytes). Long statements come back TRUNCATED — there is no way to
recover the missing tail from the database. looks_truncated() detects this so
callers degrade gracefully (ask for full text via --sql-stdin) instead of
EXPLAIN-ing a half statement and emitting a cryptic syntax error.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from dataclasses import dataclass

import pathlib
import sys

_HERE = pathlib.Path(__file__).resolve()

for parent in _HERE.parents:
    if (parent / "common" / "sql.py").exists():
        sys.path.insert(0, str(parent))
        break

from common import access, compat, search_path, sqlnotfound, sqlqualify  # noqa: E402
from common.sqlqualify import count_placeholders  # noqa: E402

# SQL 已迁到 scripts/registry/explain/ —— 两条路径共用同一份定义
HISTORY_SCRIPT = "explain.from_history"
STATEMENT_SCRIPT = "explain.from_statement"
PLAN_HISTORY_SCRIPT = "explain.plan_from_history"   # 文本归一化 / 截断时,取历史里的真实执行计划

# Tokens that cannot legitimately end a complete statement — if the stored text
# stops here, openGauss cut it off mid-statement.
_INCOMPLETE_TAIL = frozenset({
    "select", "from", "where", "and", "or", "in", "not", "join", "on", "by",
    "group", "order", "having", "union", "as", "exists", "between", "like",
    "limit", "offset", "case", "when", "then", "else",
})


@dataclass(frozen=True)
class FetchResult:
    sql_id: str
    sql: str
    schema: str
    source: str  # statement_history | statement
    normalized: bool
    placeholders: int
    truncated: bool = False
    truncated_reason: str = ""
    degraded_reason: str = ""   # statement_history 不可用时退到 statement 的原因（备机 / 权限 …）
    schema_source: str = ""     # schema 从哪来:statement_history(记录值)/ user_name(按 GaussDB 默认 "$user" 推测)


def looks_truncated(sql: str) -> tuple[bool, str]:
    """Detect SQL cut off by openGauss's stored-text cap. DB-free heuristics."""
    s = sql.strip()
    if not s:
        return False, ""
    # 1) Parenthesis balance, ignoring single-quoted string contents.
    depth, i, n = 0, 0, len(s)
    while i < n:
        c = s[i]
        if c == "'":
            i += 1
            while i < n:
                if s[i] == "'":
                    if i + 1 < n and s[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    if depth > 0:
        return True, f"{depth} 个未闭合的左括号"
    # 2) Ends mid-statement (trailing comma/open-paren or a dangling keyword).
    tail = s.rstrip(";").rstrip()
    if tail.endswith(("(", ",")):
        return True, f"结尾停在 '{tail[-1]}'"
    words = tail.split()
    if words and words[-1].lower() in _INCOMPLETE_TAIL:
        return True, f"结尾停在残词 '{words[-1]}'"
    return False, ""


def sql_fetch(runner, raw_id: str) -> FetchResult:
    """经统一入口取数。走中间件还是直连由连接的 driver 决定，这里不感知。"""
    try:
        sid = int(raw_id.strip())
    except ValueError as exc:
        raise ValueError(
            f"sql id {raw_id!r}: must be a (possibly negative) integer") from exc

    # 按列名取值而不是下标：列序变了会当场 KeyError，不会安静地把 schema 当 SQL
    rows, degraded = _history_rows(runner, HISTORY_SCRIPT, sid)
    if rows:
        schema, query = rows[0]["schema_name"], rows[0]["query"]
        source, schema_source = "statement_history", "statement_history"
    else:
        srows = runner.run(STATEMENT_SCRIPT, {"sid": sid})
        if not srows:
            # **「查不到」最常见的原因不是配置问题,而是这条语句已经不在统计里了。**
            # dbe_perf.statement 是**自上次清零以来**的累计视图:实例一重启就清空
            # (openGauss 5.0.3 实测重启后整个视图只剩 51 条,上午那些 sql_id 全没了);
            # statement_history 则会随时间把老语句挤出去。
            # 只报一句 "not found ... check enable_stmt_track" 会把人往配置方向带,
            # 而真正该做的是换一条路:手上已经有 SQL 文本(比如 WDR 报告的 SQL 附录、
            # 大盘的 sql_id 抽屉)时,直接用 --sql-stdin 传进来,不必再按 id 碰运气。
            # 原因与文本去处由 common/sqlnotfound 统一说明(重启时刻、WDR 存档里的全文)
            raise ValueError(sqlnotfound.message(runner, raw_id, degraded))
        # dbe_perf.statement 没有 schema_name 列;GaussDB 默认 search_path 是 "$user", public,
        # 应用的表多半就在与账号同名的 schema 下——拿 user_name 当推测值,来源标明是推测。
        schema = str(srows[0].get("user_name") or "").strip()
        query = srows[0]["query"]
        source, schema_source = "statement", ("user_name" if schema else "")

    n = count_placeholders(query, compat.is_mysql_like(runner))
    truncated, reason = looks_truncated(query)
    return FetchResult(sql_id=raw_id, sql=query, schema=schema or "",
                       source=source, normalized=n > 0, placeholders=n,
                       truncated=truncated, truncated_reason=reason,
                       degraded_reason=degraded, schema_source=schema_source if schema else "")


def _history_rows(runner, script: str, sid: int):
    """statement_history 查不了(备机上它是 unlogged 表读不到、没权限……)不是终点：
    退到 dbe_perf.statement 拿归一化文本，把原因带在结果里明写，而不是整条命令中断。"""
    import sys
    from common.grmp.errors import QueryError
    try:
        return runner.run(script, {"sid": sid}), ""
    except QueryError as exc:
        print(f"warning: statement_history 不可用，降级到 dbe_perf.statement（归一化文本）：{exc}",
              file=sys.stderr)
        return [], str(exc)


@dataclass(frozen=True)
class HistoryPlan:
    plan: str
    start_time: str
    db_time_ms: str
    rows: str
    schema: str
    sql_id: str = ""
    sql: str = ""
    database: str = ""
    elapsed_ms: str = ""
    seq_rows: str = ""
    random_rows: str = ""


def _history_row(row, sid):
    def field(key):
        value = row.get(key)
        return str(value) if value is not None else ""

    plan = field("query_plan").strip()
    if plan.startswith("Datanode Name:"):
        plan = plan.partition("\n")[2].strip()
    if not plan:
        return None
    return HistoryPlan(plan, field("start_time"), field("db_time_ms"), field("n_returned_rows"),
                       field("schema_name"), str(sid), field("query"), field("db_name"),
                       field("elapsed_ms"), field("n_tuples_returned"), field("n_tuples_fetched"))


def history_raw_rows(runner, sid: int):
    """返回 explain.plan_from_history 的全部原始行(最多 8 条)与失败说明,供多执行对照保留全部候选。"""
    try:
        rows = runner.run(PLAN_HISTORY_SCRIPT, {"sid": int(sid)})
    except access.QueryError as exc:
        return [], "取历史计划失败:%s" % exc
    if not rows:
        return [], "SQL 历史里没有记下这条的执行计划"
    return list(rows), ""


def _history_plans(runner, sid):
    rows, note = history_raw_rows(runner, sid)
    if note:
        return [], note
    plans = [plan for row in rows if (plan := _history_row(row, sid))]
    return plans, "" if plans else "SQL 历史里没有记下这条的执行计划"


def history_plan(runner, sid: int):
    plans, note = _history_plans(runner, sid)
    return (plans[0] if plans else None), note


def matching_history(runner, sql, database, schema="", mysql=False):
    """用累计统计的归一化 SQL 找编号；在同库同次历史中精确核对原文和字面值。"""
    if not database:
        return None, "缺少目标库名，无法核对历史执行。"
    if count_placeholders(sql, mysql):
        return None, "原 SQL 含占位符，无法核对这次执行的绑定值。"
    if "\\" in sql or re.search(r"\$(?:[a-zA-Z_]\w*)?\$", sql):
        return None, "原 SQL 含转义或美元引号，未核对历史字面值。"
    unqualified = sqlqualify.unqualified_tables(sql, mysql)
    if unqualified and not schema:
        return None, "表名未限定 schema，无法核对历史执行的对象。"
    target_path = search_path.split_search_path(schema)
    expected = sqlqualify.comparison_tokens(sql, mysql=mysql)
    shape = sqlqualify.comparison_tokens(sql, normalize_values=True, mysql=mysql)
    try:
        ranked = runner.run("topsql.top_sql", {"order": "n_calls DESC", "limit": 100})
    except access.QueryError as exc:
        return None, f"未取得业务语句编号：{exc}"
    matches, notes = [], []
    lookups = 0
    for row in ranked:
        preview = str(row.get("query") or "")
        candidate = sqlqualify.comparison_tokens(preview, normalize_values=True, mysql=mysql)
        # 榜中 SQL 最长 80 字，末标记可能被截断。这里只筛编号，后续始终核对历史全文。
        if not candidate or (candidate != shape and
                             not (len(preview) == 80 and len(candidate) > 1 and
                                  candidate[:-1] == shape[:len(candidate) - 1])):
            continue
        sid = str(row.get("unique_sql_id") or "")
        if not re.fullmatch(r"-?[0-9]+", sid):
            continue
        lookups += 1
        if lookups > 3:
            break
        plans, note = _history_plans(runner, sid)
        if note:
            notes.append(note)
        for plan in plans:
            if plan.database != database:
                continue
            if unqualified and [part.strip('"') for part in search_path.split_search_path(plan.schema)] != target_path:
                continue
            if sqlqualify.comparison_tokens(plan.sql, mysql=mysql) == expected:
                matches.append(plan)
                break
    if matches:
        return max(matches, key=lambda plan: plan.start_time), ""
    return None, (notes[0] if notes else "可读记录中未核对到同库、同一字面值的原 SQL 执行。")
