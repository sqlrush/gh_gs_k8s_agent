#!/usr/bin/env python3
"""topsql — top resource-consuming statements (no threshold).

Port of internal/probe/topsql.go + internal/cli/topsql.go. Ranks
dbe_perf.statement by a whitelisted sort key (--by).

Usage:
    topsql.py -c <conn> [--by time|avg|calls|reads|rows|cpu|self|self_avg|writes] [--limit 10] [--format json]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from dataclasses import dataclass
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/ (repo root or install dir)
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break
        
for parent in _HERE.parents:
    if (parent / "common" / "sql.py").exists():
        sys.path.insert(0, str(parent))
        break
        
# SQL 已迁到 scripts/registry/topsql/top_sql.yaml —— 两条路径共用同一份定义

import common  # noqa: E402
from common import access  # noqa: E402
from common.grmp import stale  # noqa: E402
from common import cli  # noqa: E402
from common import reports  # noqa: E402
from common import syscommit  # noqa: E402
from common import syssql  # noqa: E402
# 结果值全是字符串：bool("f") 是 True、int("3704.0") 会抛异常。
# 类型还原一律走这里，不用裸 int()/float()/bool()。
from common.grmp.values import as_bool, as_float, as_int  # noqa: E402
import delta as delta_mod  # noqa: E402
import render  # noqa: E402
import span as span_mod  # noqa: E402
import sqltables  # noqa: E402
import waits  # noqa: E402
from common import timewin  # noqa: E402

# Whitelisted --by values; ORDER BY clause is injected, so it MUST come from
# this map only (never from user input directly).
_SORT_COLS = {
    "time": "total_elapse_time DESC",
    "avg": "total_elapse_time/NULLIF(n_calls,0) DESC",
    "calls": "n_calls DESC",
    "reads": "n_blocks_hit + n_blocks_fetched DESC",
    "rows": "n_returned_rows DESC",
    # CPU 时间:只算 CPU,不含数据 IO 与等待。问「谁最吃 CPU」按它排 —— 不能用 self:那里含数据 IO,
    # 读冷数据的大报表 IO 占大头,按 self 会排第一,把真正吃 CPU 的语句盖住(1.6.1)。
    "cpu": "cpu_time DESC",
    # 自身耗时 = CPU + 数据 IO,不含等锁等等待(waits.py)。两列 2026-10-24 才进取数脚本,
    # 老白名单上按它排会报列不存在 —— top_sql() 里接住并说明。
    "self": "cpu_time + data_io_time DESC",
    "self_avg": "(cpu_time + data_io_time)/NULLIF(n_calls,0) DESC",
    # 写入行数(插入 + 更新 + 删除):xlog 涨得快、表上死元组多时追到是哪些 SQL 在大量写。2026-11-05 进取数脚本。
    "writes": "n_tuples_written DESC",
}
SORT_KEYS = ["time", "avg", "calls", "reads", "rows", "cpu", "self", "self_avg", "writes"]


@dataclass(frozen=True)
class StmtRow:
    sql_id: str
    query: str
    calls: int
    total_sec: float
    avg_ms: float
    rows: int
    # None = 取数脚本里没有这一列(本行还没重导白名单),不是 0 —— 当 0 会把每条都标成「全在等」
    cpu_sec: Optional[float] = None
    io_sec: Optional[float] = None
    rows_written: Optional[int] = None     # None = 老白名单没有这一列
    user: str = ""                         # 执行账号;空 = 老白名单没有这一列,或几个账号都跑过

    @property
    def self_sec(self) -> Optional[float]:
        return waits.self_sec(self.cpu_sec, self.io_sec)

    @property
    def wait_ratio(self) -> Optional[float]:
        return waits.wait_ratio(self.total_sec, self.self_sec)


TOP_SQL_SCRIPT = "topsql.top_sql"

# 脚本 SELECT 列表的列名。用名字取值而不是下标：列序变了会当场 KeyError，
# 而不是安静地把 avg_ms 当成 total_sec。
TOP_SQL_COLUMNS = (
    "unique_sql_id", "query", "calls", "total_sec", "avg_ms", "rows", "cpu_sec", "io_sec", "rows_written",
)


def top_sql(runner, by: str, limit: int) -> list[StmtRow]:
    """经统一入口取数。走中间件还是直连由连接的 driver 决定，这里不感知。"""
    order = _SORT_COLS.get(by)
    if order is None:
        raise ValueError(f"--by {by!r}: must be one of {SORT_KEYS}")
    # order 落在 ORDER BY 位，类型校验对标识符位无效 —— 取值只能来自
    # 上面那张白名单，绝不能直接来自用户输入。
    try:
        rows = runner.run(TOP_SQL_SCRIPT, {"order": order, "limit": int(limit)})
    except access.QueryError as exc:
        if by in waits.SELF_KEYS + waits.CPU_KEYS and ("cpu_time" in str(exc) or "data_io_time" in str(exc)):
            raise ValueError("按 CPU 时间 / 自身耗时排要用 2026-10-24 起的 topsql.top_sql(聚合里带 cpu_time / data_io_time);"
                             "这套白名单里还是旧版本,请先重新注册。改用 --by time / avg 仍可用。原始报错:%s"
                             % exc) from exc
        if by == "writes" and "n_tuples_written" in str(exc):
            raise ValueError("按写入行数排要用 2026-11-05 起的 topsql.top_sql(聚合里带写入行数);"
                             "这套白名单里还是旧版本,请先导入本版本的白名单增量。原始报错:%s" % exc) from exc
        raise
    return [
        StmtRow(r["unique_sql_id"], r["query"], as_int(r["calls"]),
                as_float(r["total_sec"]), as_float(r["avg_ms"]), as_int(r["rows"]),
                # 可选列用 get:老白名单没有它们,缺列要降级成「未知」,不能 KeyError
                as_float(r.get("cpu_sec"), None), as_float(r.get("io_sec"), None),
                as_int(r["rows_written"]) if r.get("rows_written") not in (None, "") else None,
                str(r.get("user_name") or ""))
        for r in rows
    ]


# 事务提交的平均耗时与调用次数:累计榜与窗口增量的行都有 avg_ms / calls,端点观测行没有(取不到 = 不算慢提交)
_COMMIT_CHECK = syscommit.CommitCheck(avg_ms=lambda r: getattr(r, "avg_ms", None),
                                      calls=lambda r: getattr(r, "calls", None))


def _screener(runner, include_system: bool, span_s: float = 0.0, lookup=None):
    """排行用的筛子:(排好序的行, 要几条) → Screening。include_system 时返回 None(不筛)。

    2026-10-22 本行要求:Top SQL 排除 GaussDB 自己的系统 SQL(WDR 快照、监控采集、诊断工具查系统视图),
    报告里写明排除了几条(common/syssql.py)。正文只有 80 字,长语句按 sql_id 补取全文再判。
    1.6.2:「另有 N 条系统 SQL」按取到的全部行数(count_all,不随 --limit 变);慢提交照常入榜(common/syscommit.py);
    时段榜带上窗口长度(span_s),审计那一句另按「平均几个会话在查审计」判。
    lookup:补全文用的 syssql.full_text_lookup;调用方传进来,补过的全文接着给「涉及的表」用(_tables)。
    """
    if include_system:
        return None
    lookup = syssql.full_text_lookup(runner) if lookup is None else lookup
    cache = syssql.verdict_cache()

    def run(rows, want):
        return syssql.screen(rows, want=want, sql_id=lambda r: r.sql_id, text=lambda r: r.query, user=lambda r: getattr(r, "user", ""),
                             shown_chars=QUERY_CHARS, full_text=lookup, seconds=lambda r: getattr(r, "total_sec", None),
                             cache=cache, count_all=True, commit=_COMMIT_CHECK, span_seconds=span_s)
    return run


def _tail_lines(system_sql: Optional[dict], rows=()) -> list:
    """榜单末尾的几行(各占一行,空的不出):
    ① 「另有 N 条系统 SQL 未列入(合计 X 秒)」(2026-12-01 v1.5.5 N5,口径见 syssql.Screening.footer,不转述);
    ② 被排除的审计日志查询合计耗时大时单独一句(2026-12-01 v1.5.5 现场反馈第 2 项,要转述;见 Screening.audit_note);
    ③ 慢提交照常入榜时说明它为什么在榜上(1.6.2,要转述;见 common/syscommit.py)。"""
    sysq = system_sql or {}
    promoted = set((sysq.get("commit") or {}).get("promoted") or ())
    labels = "、".join("#%d" % (i + 1) for i, r in enumerate(rows) if str(getattr(r, "sql_id", "")) in promoted)
    return [x for x in (sysq.get("note") or "", (sysq.get("audit") or {}).get("note") or "",
                        syscommit.promoted_note(labels)) if x]


def _screen_line(system_sql: Optional[dict], rows=()) -> str:
    return "".join("\n> %s\n" % line for line in _tail_lines(system_sql, rows))


def _note_after(system_sql: Optional[dict], rows=()) -> None:
    """--format json 时那几行走 stderr,而且要排在 JSON 之后(2026-12-01 v1.5.5 N5)。

    stdout 接到管道时有缓冲、stderr 没有:不先冲掉 stdout,合并输出里这句会跑到 JSON 前面去 ——
    现场看到的「排除说明放在榜首」就是这样来的。sql_id 清单在存档的 system_sql.excluded 里。
    """
    lines = _tail_lines(system_sql, rows)
    if lines:
        sys.stdout.flush()
        print("\n".join(lines), file=sys.stderr)


def _sample(runner, at: str) -> "delta_mod.Sample":
    """采一刻的累计值。**按累计耗时取宽一些**(SAMPLE_WIDTH),增量再在这批里算 ——
    累计榜靠后的语句完全可能是本窗口的冲高元凶。"""
    rows = runner.run(TOP_SQL_SCRIPT, {"order": _SORT_COLS["time"], "limit": delta_mod.SAMPLE_WIDTH})
    return delta_mod.from_rows(at, rows, delta_mod.SAMPLE_WIDTH)


def _now() -> str:
    """采样时刻,用**本容器的时钟**(UTC)。

    两次采样都由同一个进程打时间戳,所以相隔多久是准的 —— 这正是增量需要的。
    没有去查数据库的 now():白名单里没有「只返回当前时间」的脚本,而为了一个时间戳
    去加一条下发脚本、让本行重导,不值得。报告里会写明这是采样时刻。
    """
    return reports.utc_stamp()


def _stats_window(runner) -> str:
    """累计值到底覆盖了多长时间 —— 解释一切累计值的前提。

    这是「累计拉平」问题的另一半:就算不算增量,至少要告诉用户「这个榜是过去 23 天的总量」,
    他才知道十分钟的冲高会被摊成什么样。脚本 health.stats_window 早在白名单里。
    """
    try:
        rows = runner.run("health.stats_window", {})
        if not rows:
            return ""
        r = rows[0]
        reset, secs = str(r.get("stats_reset") or ""), as_float(r.get("window_seconds") or -1)
        if reset == "never" or secs < 0:
            return "累计值的起算时间未知(统计从未重置过)"
        if secs >= 86400:
            span = "%.1f 天" % (secs / 86400.0)
        elif secs >= 3600:
            span = "%.1f 小时" % (secs / 3600.0)
        else:
            span = "%d 秒" % int(secs)
        return "下表是**累计值**,自 %s 起算,已累计 %s" % (reset, span)
    except Exception:          # noqa: BLE001 —— 取不到不影响主结果
        return ""


# QUERY 列的长度。截断发生在 SQL 里(topsql.top_sql / snap_statement 的 LEFT(…, 80)),
# 这里只是写明它 —— 原先页脚写「100 字」,实际只有 80。
QUERY_CHARS = 80
_QUERY_FOOT = ("\n> QUERY 只截到 %d 字。要看某条的全文或执行计划，"
               "直接说「看 sql_id <SQL_ID> 的执行计划」。\n" % QUERY_CHARS)

# 2026-12-01 v1.5.5(噪音报告 N6):榜上有标记的条目在「计划」列写明取计划怎么走(common/syssql.plan_hint)——
# 归一化文本(带占位符)走 SQL 调优、非查询语句不取计划。整张榜都没有标记时不加这一列,页脚也照旧。
PLAN_COL = "计划"
_QUERY_FOOT_MARKED = _QUERY_FOOT.replace("执行计划」。", "执行计划」(「计划」列有标记的按标记走)。")


def _hints(rows) -> list:
    """每行「计划」列的字;rows 的每项要有 query。"""
    return [syssql.PLAN_HINT_TEXT.get(syssql.plan_hint(getattr(r, "query", "")), "") for r in rows]


def _hint_cols(hints: list, i: int) -> list:
    """第 i 行要插在 QUERY 前面的格子:整张榜都没有标记时是空列表(不加这一列)。"""
    return [hints[i]] if any(hints) else []


def _query_foot(hints: list, rows=(), tables=None) -> str:
    foot = _QUERY_FOOT_MARKED if any(hints) else _QUERY_FOOT
    if any(_table_tail(r, tables) for r in rows):
        foot += _TABLE_FOOT
    return foot


# 1.6.2:QUERY 截断的行在后面附「〔表：…〕」—— 长 SELECT 常断在 FROM 之后,看不到表名(见 sqltables.py)
_TABLE_FOOT = "\n> QUERY 截断的行，后面「〔表：…〕」是按 sql_id 取全文解析出的涉及表（取不到全文的不附）。\n"


def _tables(runner, rows, lookup=None) -> dict:
    """榜上每行涉及的表(sql_id → 表名元组;截断的行按全文解析)。lookup 复用排除系统 SQL 时补过的全文。"""
    if runner is None and lookup is None:
        return {}
    return sqltables.for_rows(rows, syssql.full_text_lookup(runner) if lookup is None else lookup, QUERY_CHARS)


def _table_tail(row, tables=None) -> str:
    query = str(getattr(row, "query", "") or "")
    if len(query) < QUERY_CHARS or not tables:
        return ""
    return sqltables.suffix(tables.get(str(getattr(row, "sql_id", "")), ()))


def _query_cell(row, tables=None) -> str:
    """QUERY 格:截到 QUERY_CHARS 字;截断了、又解析得出表时在后面附「〔表：…〕」。"""
    return render.truncate(str(row.query or ""), QUERY_CHARS) + _table_tail(row, tables)


def row_json(row_dict: dict, tables=None) -> dict:
    """JSON / 存档里的一行:原有字段一个不少,追加 plan_hint / plan_hint_text(只增不减);
    给了 tables(_tables 的结果)时再加 tables:涉及的表(截断的行按全文解析,取不到全文是空列表)。"""
    extra = {"tables": list(tables.get(str(row_dict.get("sql_id", "")), ()))} if tables is not None else {}
    return dict(row_dict, **syssql.plan_hint_fields(row_dict.get("query", "")), **extra)


_OBS_STATUS = {"participants_changed": "两端节点或执行用户不同", "participant_scope_unknown": "缺少节点或执行用户的计数",
               "end_only": "仅在终点榜可见", "counter_decreased": "累计计数倒退", "missing_counters": "缺少可比计数"}


def _observation_table(observations) -> str:
    if not observations:
        return ""
    body = [[r.sql_id, _OBS_STATUS[r.window_status], str(r.end_calls) if r.end_calls is not None else "未知",
             "%.2f" % r.end_total_sec if r.end_total_sec is not None else "未知",
             str(r.end_rows) if r.end_rows is not None else "未知",
             ("%d 组，%d 次，%.2f 秒" % (r.paired_participants, r.paired_calls, r.paired_total_sec)
              if r.paired_calls is not None else "—"), render.truncate(r.query, QUERY_CHARS)]
            for r in observations]
    return ("\n### 窗口增量未知的 SQL\n\n" +
            render.table(["SQL_ID", "端点情况", "末端累计调用", "末端累计耗时(s)", "末端累计返回行", "可比参与方的窗口增量", "QUERY"], body) + "\n")


def delta_table(title: str, res: "delta_mod.DeltaResult", by: str, banner: str = "", tables=None) -> str:
    """窗口内实测增量与端点受限的 SQL 分表呈现。banner:表格上方的醒目提示(窗口退回 / 增量未知,见 span.window_warning)。"""
    observations = _observation_table(res.endpoint_observations)
    lead = "## %s\n\n%s" % (title, banner + "\n" if banner else "")
    if not res.rows:
        return (lead + "可比端点中未见调用增加。%s\n" % res.note +
                observations + _screen_line(res.system_sql))
    hints = _hints(res.rows)
    body = [[str(i + 1), r.sql_id, str(r.calls), "%.2f" % r.avg_ms, "%.2f" % r.total_sec, waits.sec_cell(r.cpu_sec),
             waits.sec_cell(r.self_sec), waits.share_cell(waits.wait_ratio(r.total_sec, r.self_sec)),
             str(r.rows) if r.rows is not None else "未知", ("新" if r.is_new else "")] + _hint_cols(hints, i)
            + [_query_cell(r, tables)] for i, r in enumerate(res.rows)]
    head = (["#", "SQL_ID", "窗口内调用", "窗口内平均(ms)", "窗口内耗时(s)", "窗口内CPU(s)", "窗口内CPU+IO(s)",
             "等待占比", "窗口内返回行", "窗口内新出现"] + ([PLAN_COL] if any(hints) else []) + ["QUERY"])
    return (lead + render.table(head, body) +
            "\n" + res.note + "\n" + waits.board_note(res.rows, by) + _query_foot(hints, res.rows, tables) + observations
            + _screen_line(res.system_sql, res.rows))


def stmt_table(title: str, rows: list[StmtRow], by: str = "time", tables=None) -> str:
    if not rows:
        return (f"## {title}\n\nNo matching statements. "
                f"Check `enable_stmt_track` / lower --threshold.\n")
    # 等待占比 = 1 − (CPU + 数据 IO) / 总耗时:榜首被等锁语句占住时,读榜的人要一眼看出它不是自己慢(waits.py)
    writes = by == "writes"              # 按写入排时多一列写入行数(插入 + 更新 + 删除)
    hints = _hints(rows)
    body = [[str(i + 1), r.sql_id, str(r.calls), f"{r.avg_ms:.2f}", f"{r.total_sec:.2f}", waits.sec_cell(r.cpu_sec),
             waits.sec_cell(r.self_sec), waits.share_cell(r.wait_ratio),
             str(r.rows)] + ([("未知" if r.rows_written is None else str(r.rows_written))] if writes else [])
            + _hint_cols(hints, i) + [_query_cell(r, tables)]
            for i, r in enumerate(rows)]
    head = ["#", "SQL_ID", "CALLS", "AVG_MS", "TOTAL_S", "CPU_S", "CPU+IO_S", "等待占比", "ROWS"] + \
        (["写入行数"] if writes else []) + ([PLAN_COL] if any(hints) else []) + ["QUERY"]
    return ("## " + title + "\n\n" + render.table(head, body) +
            waits.board_note(rows, by) + _query_foot(hints, rows, tables))


def _leave_baseline(runner, conn_name: str) -> None:
    """累计榜跑完也留一份基线。

    **这是让「最近 10 分钟」真的能回看的前提。** 累计计数器没有历史,回看只能靠基线;
    而基线原先只在增量模式下才留 —— 于是用户第一次问「最近 10 分钟谁最耗时」时必然
    没有基线可用,只能现场采一小段,体验上像是功能不管用。累计榜本来就要取数,
    顺手多取一次宽采样留下基线,下一次就答得上了。

    失败完全静默:留不下基线不该影响这次的榜单(下次照样会再试)。
    """
    try:
        base_dir = reports.reports_dir()
        bpath = delta_mod.baseline_path(base_dir, reports.instance_key(conn_name))
        if bpath is None:
            return
        delta_mod.save_baseline(bpath, _sample(runner, _now()))
    except Exception:       # noqa: BLE001 —— 基线是锦上添花,任何失败都不能冒泡
        return


_BY_CN = {"time": "耗时", "avg": "平均耗时", "calls": "调用次数", "rows": "返回行数",
          "reads": "读块数", "cpu": "CPU 时间", "self": "自身耗时(CPU+数据IO)", "self_avg": "平均自身耗时(CPU+数据IO)",
          "writes": "写入行数"}

# 每个口径算的是什么 —— 写进榜单标题(1.6.1:self 曾被当成「实际消耗 CPU」,其实含数据 IO)
_BY_DEF = {"time": "耗时 = 执行时间合计，含 CPU、数据 IO 和各种等待",
           "avg": "平均耗时 = 总耗时 / 调用次数",
           "calls": "调用次数 = 执行了多少次",
           "rows": "返回行数 = 返回给客户端的行数",
           "reads": "读块数 = 命中缓存的块 + 读入的块（逻辑读）",
           "cpu": waits.CPU_DEF,
           "self": "自身耗时 = CPU + 数据 IO，不含等待",
           "self_avg": "平均自身耗时 = (CPU + 数据 IO) / 调用次数，不含等待",
           "writes": "写入行数 = 插入 + 更新 + 删除的行数"}


def by_meaning(by: str) -> str:
    return _BY_DEF.get(by, by)


def _cumulative_title(by: str) -> str:
    return "Top SQL by %s（%s）" % (by, by_meaning(by))


def _run_span(runner, args, conn_name: str) -> Optional[int]:
    """「某个时间段 / 最近 N 分钟」:选一个**包住**用户时间段的窗口,两端相减,并说清实际窗口。

    返回 None = 这条路走不了(取不到数据库时钟、或一个快照和采样都没有)——
    `--window` 退回老做法(自存基线 / 现场采一小段),`--from` 直接报错说明原因。
    """
    base_dir = reports.reports_dir()
    bpath = delta_mod.baseline_path(base_dir, reports.instance_key(conn_name))
    ck = span_mod.clock(runner)
    if ck is None:
        return None
    try:
        want_from, want_to = timewin.parse_span(args.from_, args.to, args.window, ck.db_now)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.by not in delta_mod.DELTA_SORT_KEYS:
        print("error: 时间段模式下 --by 只能是 %s(%s 的原始值取数脚本里没有,算不出增量)"
              % ("/".join(delta_mod.DELTA_SORT_KEYS), args.by), file=sys.stderr)
        return 2
    hist = delta_mod.load_history(bpath)
    relative = span_mod.is_relative(args.from_) or span_mod.is_relative(args.to)
    slack = span_mod.endpoint_slack(want_from, want_to, explicit=bool(args.from_), relative=relative)
    pl = span_mod.plan(runner, want_from, want_to, hist, ck, slack=slack, why=span_mod.slack_why(relative))
    if pl is None:
        return None
    cov = pl.coverage
    if cov.start is None:
        print("## Top SQL（时间段）\n\n口径：%s\n" % cov.note)
        return 0

    return _span_endpoints(runner, args, conn_name, bpath, (want_from, want_to), cov, pl.points)


def _span_endpoints(runner, args, conn_name, bpath, wanted, cov, points=()) -> int:
    live = {}

    def live_sample():
        if "s" not in live:
            live["s"] = _sample(runner, _now())
        return live["s"]

    try:
        before = span_mod.fetch(runner, cov.start, span_mod.START_WIDTH, live_sample)
        after = span_mod.fetch(runner, cov.end, delta_mod.SAMPLE_WIDTH, live_sample)
    except access.QueryError as exc:
        print("error: 取窗口端点失败:%s" % exc, file=sys.stderr)
        return 2
    lookup = syssql.full_text_lookup(runner)
    res = delta_mod.diff(before, after, cov.span_s, by=args.by, limit=args.limit,
                         screen=_screener(runner, args.include_system, cov.span_s, lookup))
    if "s" in live:                       # 此刻的采样留进历史,下次问「最近」能贴得更近
        delta_mod.save_baseline(bpath, live["s"])
    warning = span_mod.window_warning(cov, points, res.unknown_count, res.unknown_at_least,
                                      window_mode=bool(args.window))
    rerun = span_mod.rerun_hint(cov, points, window_mode=bool(args.window))
    return _publish_span(args, conn_name, wanted, cov, res, warning, rerun, _tables(runner, res.rows, lookup))


def _delta_data(res, tables=None) -> dict:
    return {"system_sql": res.system_sql,
            "rows": [row_json(r._asdict(), tables) for r in res.rows],
            "endpoint_observations": [row_json(r._asdict()) for r in res.endpoint_observations]}


def _publish_span(args, conn_name, wanted, cov, res, warning: str = "", rerun: str = "", tables=None) -> int:
    want_from, want_to = wanted
    note = cov.note + rerun                 # rerun:口径行末尾的重跑写法(span.rerun_hint),多数时候是空串
    payload = {"conn": conn_name, "by": args.by, "limit": args.limit, "mode": "span",
               "want_from": want_from.strftime("%Y-%m-%d %H:%M:%S"),
               "want_to": want_to.strftime("%Y-%m-%d %H:%M:%S"),
               "eval_from": cov.start.at.strftime("%Y-%m-%d %H:%M:%S"),
               "eval_to": cov.end.at.strftime("%Y-%m-%d %H:%M:%S"),
               "complete": cov.complete, "span_note": note,
               "window_warning": warning.strip(),
               # 存档索引按它筛时间段(common/reports._window_summary):报告的存档时间是「现在」,
               # 而它说的是另一段时间,不带这个字段,大盘按时间段筛时会找不到它。
               "window": {"begin_ts": cov.start.at.strftime("%Y-%m-%d %H:%M:%S"),
                          "end_ts": cov.end.at.strftime("%Y-%m-%d %H:%M:%S")},
               "window_s": int(cov.span_s), "reset": res.reset,
               **_delta_data(res, tables)}
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        title = "%s：%s" % (span_mod.title(cov, _BY_CN.get(args.by, args.by)), by_meaning(args.by))
        print(delta_table(title, res, args.by, banner=warning, tables=tables), end="")
        # 口径必须跟着表走:用户问的是 A–B,拿到的是 S–E,不说清楚他会把这张表
        # 当成 A–B 的答案(用户 2026-10-18 定的要求)。
        print("\n口径：%s\n" % note)
    saved = reports.archive("topsql", payload,
                            name="%s.%s.span" % (reports.utc_stamp(), args.by),
                            instance=conn_name, latest=False)
    reports.announce("topsql", saved, conn_name, by=args.by,
                     span=(cov.start.at.strftime("%Y-%m-%dT%H:%M"),
                           cov.end.at.strftime("%Y-%m-%dT%H:%M")))
    return 0


def _run_delta(runner, args, conn_name: str) -> int:
    """增量模式。两条路:现场采两次(--window)或与上次基线相减(--since-last)。

    **存档与累计模式分开**(name 带 `.delta`):大盘按维度页签取最近一份,如果增量报告覆盖了
    累计报告的文件名,历史曲线会把两种口径的数混在一条线上 —— 那种图比没有图更糟。
    """
    base_dir = reports.reports_dir()
    inst_key = reports.instance_key(conn_name)
    bpath = delta_mod.baseline_path(base_dir, inst_key)

    try:
        if args.live_sample:
            before, after, span, label, extra = _live_window(runner, args.live_sample)
        elif args.window:
            before, after, span, label, extra = _recent_window(runner, args.window, bpath)
        else:
            before, why = delta_mod.load_baseline(bpath)
            after = _sample(runner, _now())
            if before is None:
                delta_mod.save_baseline(bpath, after)
                print("无法给出增量:%s。\n已留下基线,下次用 `--since-last` 就能算出"
                      "「距上次」的增量;要立刻看最近一段时间,用 `--window 10m`。" % why)
                return 0
            span = max(0.0, _span_seconds(before.at, after.at))
            label, extra = "距上次采样(%s)" % (before.at or "未知时刻"), ""
        lookup = syssql.full_text_lookup(runner)
        res = delta_mod.diff(before, after, span, by=args.by, limit=args.limit,
                             screen=_screener(runner, args.include_system, span, lookup))
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    # 两刻都存进历史 —— 下次问「最近一段时间」时,靠前那一刻才是能回看的那一刻。
    # 只存 after 的话历史里永远只有「刚刚」,回看不了(实测过)。
    if before is not None and before.at != after.at:
        delta_mod.save_baseline(bpath, before)
    delta_mod.save_baseline(bpath, after)

    return _publish_delta(args, conn_name, before, after, label, extra, res, _tables(runner, res.rows, lookup))


def _live_window(runner, duration):
    span = delta_mod.parse_window(duration)
    if span > delta_mod.MAX_LIVE_EXPLICIT_S:
        raise ValueError("--live-sample 最多 %d 秒；要看更长的一段，先留下基线，之后用 --since-last。" %
                         delta_mod.MAX_LIVE_EXPLICIT_S)
    before = _sample(runner, _now())
    print("已采第一次样，等 %d 秒后再采一次 …" % span, file=sys.stderr)
    time.sleep(span)
    return before, _sample(runner, _now()), span, "现场采样 %s" % duration, ""


def _recent_window(runner, window, bpath):
    want, now_at = delta_mod.parse_window(window), _now()
    hist = delta_mod.load_history(bpath)
    cached, age = delta_mod.pick_baseline(hist, want, lambda s: _span_seconds(s.at, now_at) if s.at else None)
    src = delta_mod.choose_source(want, age)
    if src.kind == "baseline" and cached is not None:
        return cached, _sample(runner, now_at), src.span_s, "最近 %s" % delta_mod.human_span(src.span_s), src.note
    extra = src.note if hist else "还没有采样历史,这是第一次对这个实例取数。" + src.note
    before = _sample(runner, _now())
    print("无法回看，改为现场采 %d 秒 …" % int(src.wait_s), file=sys.stderr)
    time.sleep(src.wait_s)
    after = _sample(runner, _now())
    span = _span_seconds(before.at, after.at) or src.span_s
    return before, after, span, "现场采样 %s" % delta_mod.human_span(span), extra


def _publish_delta(args, conn_name, before, after, label, extra, res, tables=None) -> int:
    payload = {"conn": conn_name, "by": args.by, "limit": args.limit,
               "mode": "delta", "window_s": int(res.span_s), "reset": res.reset,
               "sampled_at": after.at, "baseline_at": before.at,
               "span_note": extra,          # 实际口径,大盘上也要看得到
               **_delta_data(res, tables)}
    if args.format == "json":
        print(json.dumps(payload["rows"] + payload["endpoint_observations"], ensure_ascii=False, indent=2))
        _note_after(res.system_sql, res.rows)
    else:
        print(delta_table("Top SQL（%s，按%s）：%s" % (label, _BY_CN.get(args.by, args.by), by_meaning(args.by)),
                          res, args.by, tables=tables), end="")
        # 口径说明要跟着表走 —— 用户问的是「最近 10 分钟」,拿到的可能是「最近 55 秒」,
        # 不说清楚他会把这张表当成那 10 分钟的答案。
        if extra:
            print("\n口径：%s\n" % extra)
    saved = reports.archive("topsql", payload,
                            name="%s.%s.delta" % (reports.utc_stamp(), args.by),
                            instance=conn_name, latest=False)
    reports.announce("topsql", saved, conn_name, by=args.by)
    return 0


def _span_seconds(a: str, b: str) -> float:
    """两个 utc_stamp(`YYYYMMDDTHHMMSSZ`)之间的秒数。解析不了就返回 0,由调用方照实呈现。"""
    import datetime as _dt
    fmt = "%Y%m%dT%H%M%SZ"
    try:
        return (_dt.datetime.strptime(b, fmt) - _dt.datetime.strptime(a, fmt)).total_seconds()
    except (ValueError, TypeError):
        return 0.0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="topsql.py",
                                 description="Top resource-consuming statements")
    ap.add_argument("-c", "--conn", default="", help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--by", choices=SORT_KEYS, default="time", help="sort key")
    ap.add_argument("--limit", type=int, default=10, help="max rows")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    ap.add_argument("--include-system", action="store_true",
                    help="不排除内核系统 SQL(默认排除只访问系统表 / 系统视图 / 系统函数的语句,并写明排除了几条)")
    # 不带这两个开关 = 原来的行为(累计榜)。带了就是**窗口增量**,回答「最近这段时间谁在冲高」。
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--window", default="", metavar="10m",
                   help="回看最近这段时间的增量(10s~6h)。优先拿已有基线相减、**不阻塞**;"
                        "回看不了时现场采一小段(最多 %d 秒)并如实标明实际覆盖多久"
                        % delta_mod.MAX_LIVE_SAMPLE_S)
    g.add_argument("--since-last", action="store_true",
                   help="与上次运行留下的基线相减,给出「距上次」的增量(几乎不耗时)")
    g.add_argument("--live-sample", default="", metavar="60s",
                   help="现场盯着采这么久再出结果(**会阻塞**,最多 %d 秒)。"
                        "只在确实要观察当下时用" % delta_mod.MAX_LIVE_EXPLICIT_S)
    ap.add_argument("--from", dest="from_", default="", metavar="'YYYY-MM-DD HH:MM'",
                    help="某个时间段的起点(数据库所在时区)。窗口取「包住」这个时间段的快照 / 采样 / 此刻,"
                         "并说明实际评估的是哪一段")
    ap.add_argument("--to", default="", metavar="'YYYY-MM-DD HH:MM'",
                    help="时间段终点;不给 = 到此刻。两端也可写相对写法 30m-ago / 2h-ago / now(按脚本运行那一刻算)")
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)
    if (args.from_ or args.to) and (args.window or args.since_last or args.live_sample):
        print("error: --from/--to 不能与 --window/--since-last/--live-sample 一起用", file=sys.stderr)
        return 2
    if args.to and not args.from_:
        print("error: 给了 --to 就要给 --from", file=sys.stderr)
        return 2

    try:
        runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    try:
        conn_name = common.config.resolved_name(args.conn)
        if args.from_ or args.window:
            rc = _run_span(runner, args, conn_name)
            if rc is not None:
                return rc
            if args.from_:
                print("error: 回看某个时间段要用 WDR 快照,而本实例取不到快照或数据库时钟"
                      "(WDR 未开启 enable_wdr_snapshot,或白名单里还没有 wdr.snapshots / "
                      "health.live_counters 这两条脚本)。累计榜没有时间维度,倒推不了过去。",
                      file=sys.stderr)
                return 2
        if args.window or args.since_last or args.live_sample:
            return _run_delta(runner, args, conn_name)
        lookup = syssql.full_text_lookup(runner)
        screen = _screener(runner, args.include_system, lookup=lookup)
        fetched = top_sql(runner, args.by, args.limit + (syssql.SCREEN_MARGIN if screen else 0))
        screening = screen(fetched, args.limit) if screen else syssql.keep_all(fetched[:args.limit])
        rows = screening.kept
        tables = _tables(runner, rows, lookup)
        system_sql = screening.as_dict() if screen else None
        _leave_baseline(runner, conn_name)
        # conn 一定要带:没有它报告没法归到实例目录,大盘也没法显示这是哪个库
        payload = {"conn": conn_name, "by": args.by, "limit": args.limit,
                   "mode": "cumulative", "system_sql": system_sql,
                   "rows": [row_json(r.__dict__, tables) for r in rows]}
        if args.format == "json":
            print(json.dumps(payload["rows"], ensure_ascii=False, indent=2))   # stdout 仍是行列表,每行只加字段
            _note_after(system_sql, rows)
        else:
            # 累计榜必须写明「累计了多久」—— 否则十分钟的冲高被几十天的总量摊平,
            # 而看榜的人完全不知道自己看的是多长时间的总量。
            win = _stats_window(runner)
            if screening.all_excluded():
                # 榜是空的,「另有 N 条系统 SQL 未列入」那句不再重复(2026-12-01 v1.5.5);审计那一句照样要有
                print("## %s\n\n%s。\n" % (_cumulative_title(args.by), screening.all_excluded_text(
                    args.limit + syssql.SCREEN_MARGIN, "按%s排的" % _BY_CN.get(args.by, args.by))))
                if screening.audit_note():
                    print("> %s\n" % screening.audit_note())
            else:
                print(stmt_table(_cumulative_title(args.by), rows, args.by, tables), end="")
                print(_screen_line(system_sql, rows), end="")
            if win:
                print("\n> %s。要看最近一段时间的变化,用 `--window 10m` 或 `--since-last`。\n" % win)
        # 存档带 by:大盘按维度页签找最近一份;失败只 warn,不影响输出与退出码
        saved = reports.archive("topsql", payload, name="%s.%s" % (reports.utc_stamp(), args.by),
                                instance=payload["conn"])
        reports.announce("topsql", saved, payload["conn"], by=args.by)
        return 0
    except stale.StaleScriptError as exc:
        print(stale.unavailable(exc, args.format))
        return 1
    except (ValueError, KeyError, common.DBError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:          # 渲染/协议层的失败也要清楚报出来
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
