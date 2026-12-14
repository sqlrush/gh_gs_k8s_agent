#!/usr/bin/env python3
"""slowsql — list statements slower than a threshold (avg ms).

Port of internal/probe/slowsql.go + internal/cli/slowsql.go. Reads
dbe_perf.statement aggregates; slowest first. cpu_sec is captured (JSON) to
expose the DB-time trap (slow-but-low-CPU = contention, not CPU-bound work).

Usage:
    slowsql.py -c <conn> [--threshold 1000] [--limit 20] [--from 'YYYY-MM-DD HH:MM'] [--to 'YYYY-MM-DD HH:MM']
               [--format json]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Optional
import os
import csv

_HERE = pathlib.Path(__file__).resolve()
ROOT_DIR = _HERE.parents[3]
sys.path.insert(0, str(_HERE.parent))  # sibling modules
for _anc in _HERE.parents:  # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

for parent in _HERE.parents:
    if (parent / "common" / "sql.py").exists():
        sys.path.insert(0, str(parent))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import dbclock  # noqa: E402  —— 默认起点按库钟点往前推(登录时记下的偏移,不新增调用)
from common import syssql  # noqa: E402
from common import timewin  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_bool, as_float, as_int  # noqa: E402
import render  # noqa: E402

SLOWSQL_MAX_ROWS = 20
# slowsql.slow_sql 在 SQL 里把正文截到 180 字(LEFT(…, 180)):够不到 FROM 的长语句要按 sql_id 补全文才能判
QUERY_SQL_CHARS = 180


@dataclass(frozen=True)
class StmtRow:
    sql_id: str
    query: str
    calls: int
    avg_ms: float
    total_sec: float
    cpu_sec: float
    rows: int


# 脚本 scripts/registry/slowsql/slow_sql.yaml 的 SELECT 列序。
# 下游按 r[0]..r[6] 取值，两者必须对齐。
SLOW_SQL_COLUMNS = (
    "unique_sql_id", "query", "calls", "avg_ms", "total_sec", "cpu_sec", "rows",
)

SLOW_SQL_SCRIPT = "slowsql.slow_sql"


def fetch_rows(runner, threshold_ms: int, limit: int, begin_time: str) -> list[tuple]:
    """经统一入口取数，摊成位置元组。

    按**逻辑名**调用而不是脚本 ID：ID 是环境相关数据，硬编码后换环境
    仍然存在但指向另一条脚本，表现为执行成功、结果无关、不报错。

    两条路径（中间件 / 直连）返回的都是全字符串化的行字典，所以这里
    直接用 r[col] 而不是 r.get(col)：脚本 SELECT 列变了而这里没跟上时
    要当场 KeyError，用 get 兜底会让缺失列静默变成 None，报错点被推迟到
    格式化环节，排查方向被带偏。
    """
    return [
        tuple(row[col] for col in SLOW_SQL_COLUMNS) + (row.get("user_name") or "",)   # 账号是可选列:老白名单没有
        for row in runner.run(
            SLOW_SQL_SCRIPT,
            {
                "threshold_ms": int(threshold_ms),
                "limit": int(limit),
                "begin_time": str(begin_time),
            },
        )
    ]


def slow_sql(runner, threshold_ms: int, limit: int, begin_time: str, export: bool,
             include_system: bool = False) -> list[StmtRow]:
    return slow_sql_screened(runner, threshold_ms, limit, begin_time, export, include_system)[0]


FALLBACK_SCRIPT = "topsql.top_sql"
FALLBACK_ORDER = "total_elapse_time/NULLIF(n_calls,0) DESC"     # 与 gaussdb-topsql 的 --by avg 同一个受控排序表达式
FALLBACK_SQL_CHARS = 80                                          # topsql.top_sql 的正文截到 80 字(慢 SQL 脚本是 180)


def fetch_rows_via_top_sql(runner, threshold_ms: int, limit: int) -> list[tuple]:
    """慢 SQL 脚本执行失败时的退路:Top SQL 那条脚本按平均耗时取,在这里按阈值筛,摊成与 fetch_rows 相同的元组。

    2026-11-08 本行:同一条 slowsql.slow_sql 在一台实例上正常、在另一台上中间件回 HTTP 400(原始报错被中间件吞掉,
    原因待查)。两条脚本读的是同一个视图,只要 Top SQL 能跑,慢 SQL 就不该整个不可用。没有「开始时间」筛选 ——
    Top SQL 那条没有这个条件,报告里写明。
    """
    rows = runner.run(FALLBACK_SCRIPT, {"order": FALLBACK_ORDER, "limit": int(limit)})
    return [(r["unique_sql_id"], r["query"], r["calls"], r["avg_ms"], r["total_sec"], r.get("cpu_sec") or "",
             r["rows"], r.get("user_name") or "")
            for r in rows if as_float(r.get("avg_ms")) > threshold_ms]


def slow_sql_report(runner, threshold_ms: int, limit: int, begin_time: str, export: bool,
                    include_system: bool = False) -> tuple[list[StmtRow], "syssql.Screening", str]:
    """(慢 SQL 行, 排除内核系统 SQL 的结果, 走了退路时的说明)。"""
    want = limit if include_system else limit + syssql.SCREEN_MARGIN
    fallback = ""
    try:
        fetched = fetch_rows(runner, threshold_ms, want, begin_time)
    except access.QueryError as exc:
        try:
            fetched = fetch_rows_via_top_sql(runner, threshold_ms, want)
        except access.QueryError:
            raise exc from None                  # 退路也走不通:报慢 SQL 脚本自己的错
        fallback = ("慢 SQL 脚本执行失败(%s),已改用 Top SQL 脚本按平均耗时取、按阈值 %d ms 筛;"
                    "这条退路没有「开始时间」筛选,列的是统计重置以来的累计情况"
                    % (str(exc).strip().splitlines()[0][:120] if str(exc).strip() else type(exc).__name__, threshold_ms))
    rows, screening = _screened(runner, fetched, limit, export, include_system,
                                FALLBACK_SQL_CHARS if fallback else QUERY_SQL_CHARS)
    return rows, screening, fallback


def slow_sql_screened(runner, threshold_ms: int, limit: int, begin_time: str, export: bool,
                      include_system: bool = False) -> tuple[list[StmtRow], "syssql.Screening"]:
    """(慢 SQL 行, 排除内核系统 SQL 的结果)。"""
    return slow_sql_report(runner, threshold_ms, limit, begin_time, export, include_system)[:2]


def _screened(runner, fetched: list, limit: int, export: bool, include_system: bool, shown_chars: int):
    """2026-10-22 本行要求:慢 SQL 定位排除 GaussDB 自己的系统 SQL(WDR 快照、监控采集、诊断工具查系统视图),
    报告里写明排除了几条。include_system=True(--include-system)原样保留。"""
    if include_system:
        screening = syssql.keep_all(fetched)
    else:
        screening = syssql.screen(fetched, want=limit, sql_id=lambda r: r[0], text=lambda r: r[1], user=lambda r: r[7] if len(r) > 7 else "",
                                  shown_chars=shown_chars, full_text=syssql.full_text_lookup(runner),
                                  seconds=lambda r: as_float(r[4]), cache=syssql.verdict_cache())
    return _summarize(screening.kept, export), screening


def _summarize(rows: list[tuple], export: bool) -> list[StmtRow]:
    """排除之后的行 → 展示行;按需导出 CSV。

    展示条数就是 --limit(行在取数与排除系统 SQL 时已按它截好)。原先这里再按 min(…, 5) 截一刀:
    --limit 大于 20 或带 --export 时报告只剩 5 条、CSV 却是全量(2026-11-08 本行报告 Bug 4,早期调试遗留)。
    """
    shown = [StmtRow(r[0], r[1], as_int(r[2]), as_float(r[3]), as_float(r[4]), as_float(r[5]), as_int(r[6]))
             for r in rows]
    if export:
        _export_csv(rows)
    return shown


def _export_csv(rows: list[tuple]) -> None:
    """全量写 CSV(与报告里的行一致)。G_EXPORT_DIR 不设时写到安装根下的 tmp/csv。"""
    headers = ['unique_sql_id', 'query', 'calls', 'avg_ms', 'total_sec', 'cpu_sec', 'rows']
    # **G_EXPORT_DIR 必须先转成 Path。** os.environ.get 给的是 str,而后面还要 `/ "csv"` ——
    # str / str 直接 TypeError,也就是说这个环境变量一旦设置,导出必崩。实测确认过。
    g_export_dir = os.environ.get('G_EXPORT_DIR')
    base = pathlib.Path(g_export_dir) if g_export_dir else _HERE.parents[3] / "tmp"
    csv_dir = base / "csv"
    try:
        csv_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # 建不出目录就**不要往下走**:原先只 print 一句再继续 open(),报出来的是「No such file or directory」,
        # 看着像取数失败,而真正的原因(目录建不了)已经被冲到几十行之前去了。
        print(f"导出目录 {csv_dir} 建不出来：{e}；本次不导出 CSV。", file=sys.stderr)
        return
    csv_filename = csv_dir / f"slow_sql_export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    with open(csv_filename, 'w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for r in rows:
            writer.writerow([r[0], r[1], r[2], r[3], r[4], r[5], r[6]])
    print(f"数据已导出到: {csv_filename} (共 {len(rows)} 行)")


# 2026-12-01 v1.5.5(噪音报告 N6):榜上有标记的条目在「计划」列写明取计划怎么走(common/syssql.plan_hint);
# 页脚原来一律请人「看 sql_id 的执行计划」,对归一化文本 / 非查询语句那几条正是撞错的入口,改成「有标记的按标记走」。
PLAN_COL = "计划"
_FOOT = "\n> QUERY 只截到 100 字。要看某条的全文或执行计划，直接说「看 sql_id <SQL_ID> 的执行计划」%s。\n"
_FOOT_MARKED = "(「计划」列有标记的按标记走)"


def stmt_table(title: str, rows: list[StmtRow]) -> str:
    if not rows:
        return (f"## {title}\n\nNo matching statements. "
                f"Check `enable_stmt_track` / lower --threshold.\n")
    hints = [syssql.PLAN_HINT_TEXT.get(syssql.plan_hint(r.query), "") for r in rows]
    marked = any(hints)
    body = [[str(i + 1), r.sql_id, str(r.calls), f"{r.avg_ms:.2f}", f"{r.total_sec:.2f}", str(r.rows)]
            + ([hint] if marked else []) + [render.truncate(r.query, 100)]
            for i, (r, hint) in enumerate(zip(rows, hints))]
    head = ["#", "SQL_ID", "CALLS", "AVG_MS", "TOTAL_S", "ROWS"] + ([PLAN_COL] if marked else []) + ["QUERY"]
    return "## " + title + "\n\n" + render.table(head, body) + _FOOT % (_FOOT_MARKED if marked else "")


def rows_json(rows: list[StmtRow]) -> list[dict]:
    """--format json 的行:原有字段一个不少,追加 plan_hint / plan_hint_text(2026-12-01 v1.5.5 N6,只增不减)。"""
    return [dict(r.__dict__, **syssql.plan_hint_fields(r.query)) for r in rows]


# ---- 时段参数:与 gaussdb-lockwait / gaussdb-topsql 同名同格式(--from / --to)------------------------------------
# --begin_time 是原来的名字,保留为 --from 的别名(老命令照跑)。白名单脚本 slowsql.slow_sql 只有起点参数(按语句的
# last_updated 筛),取回的行是统计重置以来的累计值、没有逐次执行时间 —— --to 筛不了行:照常出榜,如实说明没用上。
SPAN_FMT = "%Y-%m-%d %H:%M:%S"            # 白名单 DateTime 参数只认这一种
SPAN_METAVAR = "'YYYY-MM-DD HH:MM'"
DEFAULT_LOOKBACK_DAYS = 7
TO_UNUSED_NOTE = ("慢 SQL 取自累计视图 dbe_perf.statement:只能筛出最近一次执行不早于 %s 的语句,每条的次数与耗时是"
                  "统计重置以来的累计值,没有逐次执行时间,结束时间 %s 用不上(榜上的数可能含这之后的执行)。"
                  "要看这段时间内的增量,用 gaussdb-topsql --from '%s' --to '%s'。")


def resolve_span(from_text: str, to_text: str, now: Optional[datetime] = None) -> tuple[str, str]:
    """(--from, --to) → (起点, 终点或空串),都是 SPAN_FMT。--from 不给 = DEFAULT_LOOKBACK_DAYS 天前。
    格式不对、起点晚于终点抛 ValueError(调用方报错、退出码 2)。"""
    if from_text:
        begin = timewin.parse_time(from_text, "--from")
    else:
        begin = (now or datetime.now()) - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    end = timewin.parse_time(to_text, "--to") if to_text else None
    if end is not None and begin > end:
        if not from_text:
            raise ValueError("--to %s 早于默认起点(%d 天前,%s);要看更早的时段,同时给 --from"
                             % (end.strftime(SPAN_FMT), DEFAULT_LOOKBACK_DAYS, begin.strftime(SPAN_FMT)))
        raise ValueError("开始时间 --from %s 晚于结束时间 --to %s" % (begin.strftime(SPAN_FMT), end.strftime(SPAN_FMT)))
    return begin.strftime(SPAN_FMT), end.strftime(SPAN_FMT) if end is not None else ""


def default_now(conn_name: str = "") -> datetime:
    """不给 --from 时默认起点的「此刻」:按登录时记下的库钟点偏移推算数据库的钟点(common/dbclock,不新增调用)。
    容器与数据库常不在同一时区,拿容器时钟往前推 N 天,起点会差出时区那几个小时。档案里没有偏移时退回本机时间。"""
    instance = None
    if conn_name:
        try:
            from common import config  # noqa: PLC0415
            instance = config.resolve(conn_name)
        except Exception:  # noqa: BLE001 —— 解析不了就按本次会话那台找档案,再不行退回本机时间
            instance = None
    return dbclock.db_now(instance)[0]


def span_note(begin: str, end: str) -> str:
    """给了 --to 时要说的一句(没给就空串)。"""
    return TO_UNUSED_NOTE % (begin, end, begin, end) if end else ""


def build_parser() -> argparse.ArgumentParser:
    """参数解析器单独拆出来，好让测试能直接检验它。

    原先它长在 main() 里，于是 test_export_flag_rejects_the_bool_string_trap
    只能 skip —— 一个**结构上永远跑不起来**的守卫。那比没有守卫更糟：
    它在测试报告里显示成「跳过」，看着像覆盖，实际上就算有人把 --export
    改成 type=bool，它也不会red。
    """
    ap = argparse.ArgumentParser(prog="slowsql.py",
                                 description="List statements slower than --threshold (avg ms)")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--threshold", type=int, default=1000, help="avg elapsed threshold (ms)")
    ap.add_argument("--limit", type=int, default=20, help="max rows")
    ap.add_argument("--from", "--begin_time", dest="from_", default="", metavar=SPAN_METAVAR,
                    help="起点(数据库所在时区,可带秒):只列最近一次执行不早于它的语句;不给 = %d 天前。"
                         "--begin_time 是旧名字,同一个参数" % DEFAULT_LOOKBACK_DAYS)
    ap.add_argument("--to", default="", metavar=SPAN_METAVAR,
                    help="终点(与 gaussdb-topsql 同名);累计视图没有逐次执行时间,筛不了,输出里会写明。"
                         "要某段时间内的增量用 gaussdb-topsql --from/--to")
    # 不用 type=bool：那就是 bool(str)，非空字符串一律为真，于是
    # `--export false` 反而打开了导出。与 bool("f") 是同一个坑。
    ap.add_argument("--export", action="store_true",
                    help="即使行数不多也导出 CSV")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--include-system", action="store_true",
                    help="不排除内核系统 SQL(默认排除只访问系统表 / 系统视图 / 系统函数的语句,并写明排除了几条)")
    # 仅直连路径生效：GRMP 协议没有超时字段，走中间件时超时由服务端决定
    ap.add_argument("--timeout", type=int, default=None)
    return ap


def _emit(args, rows: list[StmtRow], screening: "syssql.Screening", fallback: str, span: str) -> None:
    """出榜与榜后的说明。span = --to 没用上的那一句(没给 --to 是空串),单独一行,要转告用户。"""
    note = ";".join(n for n in (fallback, screening.note()) if n)
    # 2026-12-01 v1.5.5(现场反馈第 2 项):被排除的审计日志查询合计耗时大时,末尾那行之外单独一句(要转告用户)
    audit = screening.audit_note()
    if args.format == "json":
        print(json.dumps(rows_json(rows), ensure_ascii=False, indent=2))   # stdout 仍是行列表,每行只加字段
        tail = [n for n in (note, span, audit) if n]
        if tail:
            # 2026-12-01 v1.5.5(N5):说明要排在榜单之后。stdout 接到管道时有缓冲、stderr 没有,
            # 不先冲掉 stdout,合并输出里这句会跑到 JSON 前面去(现场看到的「放在榜首」就是这样来的)。
            sys.stdout.flush()
            print("\n".join(tail), file=sys.stderr)
    elif screening.all_excluded():
        print("## Slow SQL\n\n%s。\n" % screening.all_excluded_text(
            args.limit + syssql.SCREEN_MARGIN, "平均耗时超过 %d ms 的" % args.threshold))
        # 榜是空的,「另有 N 条系统 SQL 未列入」那句不再重复;走了退路的说明、时段那句、审计那一句照样要有
        for line in (fallback, span, audit):
            if line:
                print("> %s\n" % line)
    else:
        print(stmt_table("Slow SQL", rows), end="")
        tail = [line for line in (note, span, audit) if line]
        if tail:                  # 一句一个引用块:排除口径(不转述)与时段、审计那几句(要转述)分开
            print("\n" + "\n".join("> %s\n" % line for line in tail))


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cli.apply_session_arg(args)                             # 先选中会话:默认起点要按那台实例的库钟点推
    try:                                                    # 时间写错不连库,退出码 2(与连接配置错同一档)
        begin, end = resolve_span(args.from_, args.to, None if args.from_ else default_now(args.conn))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        runner = access.for_conn(args.conn, timeout=args.timeout)
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        rows, screening, fallback = slow_sql_report(runner, args.threshold, args.limit, begin,
                                                     args.export, args.include_system)
        _emit(args, rows, screening, fallback, span_note(begin, end))
        return 0
    except (ValueError, KeyError, common.DBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # 渲染/协议层的失败也要清楚地报出来
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
