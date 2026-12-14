"""WDR Top SQL 维度的展示与取舍 —— 正文怎么显示、补空正文、入榜门槛、各维度元凶、表后那一行。

2026-12-01 v1.5.5 从 collectors.py 拆出来(那个文件已超过 800 行,降噪又加了一批小函数)。取数与确定性发现
(collect_topsql、_topsql_findings)仍在 collectors.py —— 表头字面量 `headers=[...]` 要留在那里,
tests/test_frontend_contract_units.py 从那个文件的源码里核对大盘读的列名。collectors.py 原样导出这里的名字,
老的调用方与测试(collectors._strip_lead_comments 等)不受影响。

item 元组的形状:(sql_id, query, calls, elapsed_us, cpu_us, spill_kb, phys_blocks)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import List, NamedTuple

from common import access, explain_actual, sqlqualify, syscommit

from util import f2, i64

# 存档里单条 SQL 文本的上限。存档会经 HTTP 发给大盘,几百条语句各带几十 KB
# 会把这份 JSON 撑到打不开 —— 超了就截断并留标记,**明确告诉读的人这是截断过的**。
SQL_TEXT_MAX = 4000

# 根因里带的 SQL 片段长度:够认出是哪条语句,又不至于把一行证据撑爆。
SQL_BRIEF = 80

# 快照里没存正文、按 sql_id 也补不到时,query 那一格写这几个字,不留空格子(2026-12-01 v1.5.5 噪音报告 N8)
NO_TEXT = "文本未采集"

# 元凶的维度 → 在 item 元组里的下标
_CHAMP_IDX = (("CPU", 4), ("溢出", 5), ("物理读", 6), ("调用", 2))

# ---- 表里截断的 SQL 文本(2026-12-01 v1.5.6,试跑发现)------------------------------------------------
# 试跑发现:Top SQL 表里一条自连接语句的文本被截断,只剩选择列表和第一张表,
# 模型没取全文,按列名猜成和另一张表关联 —— 库里根本没有那张表。脚本层兜底两件事:
#   ① 表格里截断的格子带明确的标记(TRUNC_MARK),不再只是一个容易看漏的「…」;
#   ② collect 的证据包在 Top SQL 表后列出被截断那几条的全文(前 FULLTEXT_ROWS 条、每条最多 FULLTEXT_CHARS 字,
#      篇幅可控);那里也放不下的,「给智能体的下一步」里给一步 gaussdb-sqlfetch 按 sql_id 取全文。
QUERY_CELL_CHARS = 50
TRUNC_MARK = "…〔截断〕"
FULLTEXT_ROWS = 5
FULLTEXT_CHARS = 400
FULLTEXT_TITLE = "表里截断了的 SQL 全文"
_ARCHIVE_CUT = "（全文已截断）"          # _clip_sql 超过 SQL_TEXT_MAX 时留的标记


class CutText(NamedTuple):
    """Top SQL 表里文本被截断的一条:全文(最多 FULLTEXT_CHARS 字);still_cut = 证据包里也放不全,要用 sqlfetch 取。"""
    sql_id: str
    text: str
    still_cut: bool


def query_cell(query: str) -> str:
    """Top SQL 表 query 那一格:剥开头注释、压成一行,超过 QUERY_CELL_CHARS 截断并带 TRUNC_MARK;没有正文写 NO_TEXT。"""
    if not str(query or "").strip():
        return NO_TEXT
    text = _strip_lead_comments(query)
    return text if len(text) <= QUERY_CELL_CHARS else text[:QUERY_CELL_CHARS] + TRUNC_MARK


def cut_texts(rows: list, sql_texts: dict, limit: int = FULLTEXT_ROWS) -> List[CutText]:
    """表里(按显示顺序)文本被截断的前 limit 条及其全文。rows 是 Top SQL 维度的行(第一列 sql_id、最后一列 query)。"""
    out: List[CutText] = []
    for row in rows or []:
        if len(out) >= limit:
            break
        if not row or not str(row[-1]).endswith(TRUNC_MARK):
            continue
        full = _strip_lead_comments(str((sql_texts or {}).get(str(row[0])) or ""))
        still = not full.strip() or full.endswith(_ARCHIVE_CUT) or len(full) > FULLTEXT_CHARS
        out.append(CutText(str(row[0]), full[:FULLTEXT_CHARS], still))
    return out


# 给用户看的最终报告(render 的 ② 问题与元凶)里只列前几名,篇幅更紧
REPORT_FULLTEXT_ROWS = 3

# 一条全文后面的说明:证据包写给智能体(点名 gaussdb-sqlfetch),最终报告写给用户(不提技能名)
_STILL_CUT = {False: "…〔仍截断，全文按 sql_id 用 gaussdb-sqlfetch 取〕", True: "…〔仍截断，可按 sql_id 查看全文〕"}
_NO_FULLTEXT = {False: "证据包里没有全文，按 sql_id 用 gaussdb-sqlfetch 取", True: "这次没有采到全文，可按 sql_id 查看"}


def _fulltext_item(c: CutText, for_user: bool) -> str:
    if not c.text.strip():
        return "- `%s`：%s" % (c.sql_id, _NO_FULLTEXT[for_user])
    return "- `%s`：%s%s" % (c.sql_id, c.text, _STILL_CUT[for_user] if c.still_cut else "")


def fulltext_lines(cuts: List[CutText], for_user: bool = False) -> List[str]:
    """Top SQL 表后那一节的各行;没有截断的就是空列表。for_user=True 是最终报告的写法。"""
    if not cuts:
        return []
    head = "**%s**（前 %d 条，每条最多 %d 字）：" % (
        FULLTEXT_TITLE, REPORT_FULLTEXT_ROWS if for_user else FULLTEXT_ROWS, FULLTEXT_CHARS)
    return [head, ""] + [_fulltext_item(c, for_user) for c in cuts]


def fulltext_md(cuts: List[CutText], for_user: bool = False) -> str:
    """markdown 版:Top SQL 表后那一节;没有截断的就是空串。"""
    lines = fulltext_lines(cuts, for_user)
    return "\n".join(lines) + "\n\n" if lines else ""


def report_fulltext(rows: list, sql_texts: dict) -> List[str]:
    """最终报告 ② 里 Top SQL 表后那一节的各行(前 REPORT_FULLTEXT_ROWS 条,给用户看的写法)。"""
    return fulltext_lines(cut_texts(rows, sql_texts, REPORT_FULLTEXT_ROWS), for_user=True)


def _strip_lead_comments(text: str) -> str:
    """剥掉 SQL **开头**的注释,只为显示。

    现场的 SQL 常常在最前面挂注释:ORM 的 `/* app=<应用名> */`、批处理的说明、
    或者整段中文说明。表格里那一列只有几十个字,被注释占满之后显示出来的是
    「-- S6 窗口函数 + 大排序落盘(5 张表)…」——看着像一段注释,根本认不出是哪条语句,
    用户会以为报告里没有慢 SQL(2026-10-17 实测就是这样)。

    **必须在压缩空白之前按行剥。** 第一版先把换行压成空格再剥,行注释的边界就没了 ——
    只剥掉了第一个 `--` 和紧跟的一个词,后面几行注释照样留在显示里。

    只剥开头、不动中间和结尾:中间的注释可能是 hint 或业务标记。
    存档里的全文一个字都不剥 —— 要靠它去对现场的 SQL。
    整段都是注释(没有语句)时返回压缩后的原文,免得显示成空白。
    """
    t = str(text or "")
    while True:
        t = t.lstrip()
        if t.startswith("--"):
            nl = t.find("\n")
            if nl < 0:              # 整行都是注释且没有换行 → 后面没有语句了
                break
            t = t[nl + 1:]
            continue
        if t.startswith("/*"):
            end_ = t.find("*/")
            if end_ < 0:
                break
            t = t[end_ + 2:]
            continue
        break
    out = " ".join(t.split())
    return out or " ".join(str(text or "").split())


def _clip_sql(text: str) -> str:
    """存档用的全文:**保留换行**,只压每行里多余的空白、去掉空行。

    原来把整段压成一行(`" ".join(text.split())`)—— 带 `--` 行注释的 SQL 就整条变成了注释,
    存档里的「全文」拿去 --sql-stdin 根本跑不起来(2026-10-19 测试发现,故障演练的语句都带行注释)。
    """
    lines = [" ".join(ln.split()) for ln in str(text or "").splitlines()]
    t = "\n".join(ln for ln in lines if ln)
    return t if len(t) <= SQL_TEXT_MAX else t[:SQL_TEXT_MAX] + " …（全文已截断）"


def _sql_brief(text: str) -> str:
    t = _strip_lead_comments(text)
    return t if len(t) <= SQL_BRIEF else t[:SQL_BRIEF] + "…"


def _with_text(it: tuple, lookup) -> tuple:
    """快照里没存正文(query 为空)的,按 sql_id 补取(2026-12-01 v1.5.5 N8:现场 Top SQL 表 query 列整列是空的)。

    与慢 SQL / Top SQL 排除系统 SQL 用同一个取文本函数 syssql.full_text_lookup:先 sqlfetch.from_statement
    (dbe_perf.statement),再 sqlfetch.from_history(statement_history),都是白名单里已有的脚本;中间件与直连
    走同一个 runner.run,两条路径没有分叉。排除系统 SQL 时已为空正文补取过的,这里直接用它的缓存。
    取不到原样返回(正文仍为空,表格里写 NO_TEXT)。不改原元组,返回新元组。
    """
    if str(it[1] or "").strip():
        return it
    text = str(lookup(it[0]) or "")
    return (it[0], text) + tuple(it[2:]) if text.strip() else it


def _entry_cut(items: list, db_time_us: int, min_pct: float) -> tuple:
    """入榜门槛(2026-12-01 v1.5.5 N8,thresholds.top_sql_min_dbtime_pct):耗时占窗口 DB time 低于 min_pct%
    的不上榜。返回 (留下的, 截掉的 sql_id 列表)。只在拿到真实 DB time 时判 —— 分母退成本榜合计时,占比说明不了
    「占实例负载多少」,不据此截。items 已按耗时降序,留下的是前缀。"""
    if db_time_us <= 0 or min_pct <= 0:
        return list(items), []
    kept = [it for it in items if 100.0 * it[3] / db_time_us >= min_pct]
    kept_ids = {it[0] for it in kept}
    return kept, [it[0] for it in items if it[0] not in kept_ids]


def _archive_texts(opt, items: list) -> None:
    """**全文留给存档**(显示仍然截断)。根因里提到某条 SQL 时要能给出 sql_id + 全文,
    大盘的详情面板和执行计划深挖也靠它。`wdr.top_sql` 返回的是未截断的文本,
    所以这件事不需要改白名单。超长的按 SQL_TEXT_MAX 截并留标记 —— 存档要经 HTTP
    发给大盘,几百条语句各带几十 KB 会把这份 JSON 撑到没法用。补不到正文的不存(没有就是没有,不存空串)。"""
    texts = getattr(opt, "sql_texts", None)
    if texts is None:
        return
    for sid, query, *_rest in items:
        if sid and sid not in texts and str(query or "").strip():
            texts[sid] = _clip_sql(query)


def cpu_share_text(cpu_us: float, elapsed_us: float) -> str:
    """比较语句累计 CPU 时间与耗时，单凭比值无法确定并行度。"""
    if elapsed_us <= 0:
        return "CPU 时间/耗时无法计算"
    pct = round(100.0 * cpu_us / elapsed_us)
    return "CPU 时间/耗时 %d%%" % pct


def footer_md(footer: str) -> str:
    """表后几行的 markdown:一行一个引用块(排除口径与审计那一句分开,提示词按行区分转不转述)。"""
    return "".join("> %s\n\n" % line for line in (footer or "").splitlines() if line.strip())


# 审计那一句里占比的分母:有窗口 DB time 时用它(与「占DB time%」列同一个分母),没有就用本榜涵盖总耗时
_AUDIT_BASIS_DBTIME = "窗口 DB time"


def _audit_basis(db_time_us: int) -> tuple:
    return (db_time_us / 1e6, _AUDIT_BASIS_DBTIME) if db_time_us > 0 else (None, "本榜涵盖总耗时")


# 入榜门槛截掉的那几条在表后逐条列出(2026-12-09,试跑发现):原来只写「占 DB time 不足 0.5% 的 2 条未列入」,
# 不给编号,问「前 10 条」时只靠 WDR 答不全。截掉的只会是按耗时排在前 top 名里的(门槛只截这一段),条数有限。
ENTRY_CUT_SHOWN = 10


def _share_text(part_us: int, whole_us: int) -> str:
    pct = 100.0 * part_us / whole_us if whole_us > 0 else 0.0
    return "<0.01%" if pct < 0.01 else "%.2f%%" % pct


def _cut_line(cut: list, min_pct: float, db_time_us: int, top: int = 0) -> str:
    """门槛截掉的 [(sql_id, query, calls, elapsed_us, …)…] → 表后一行;没有截掉的时空串。"""
    if not cut:
        return ""
    shown = "、".join("%s（%s 秒，占 %s）" % (it[0], f2(it[3] / 1e6), _share_text(it[3], db_time_us))
                     for it in cut[:ENTRY_CUT_SHOWN])
    more = "等 %d 条" % len(cut) if len(cut) > ENTRY_CUT_SHOWN else ""
    rank = "按耗时排在前 %d 名内" % top if top > 0 else "按耗时排进前列"
    return ("%s、但占 DB time 不足 %g%% 的 %d 条业务 SQL 未列入上表（不是没有）：%s%s"
            % (rank, min_pct, len(cut), shown, more))


def _commit_avg_ms(it: tuple):
    """窗口内单次平均耗时(ms):(sql_id, query, calls, elapsed_us, …)。取不到次数或耗时给 None。"""
    calls, elapsed_us = it[2], it[3]
    return elapsed_us / calls / 1000.0 if calls and elapsed_us is not None else None


COMMIT_CHECK = syscommit.CommitCheck(avg_ms=_commit_avg_ms, calls=lambda it: it[2])


def screen_options(opt) -> dict:
    """排行过 syssql.screen 时与 Top SQL 技能同一口径(2026-12-09,试跑发现):
    系统 SQL 按取到的全部行数数(条数不随取多少行变)、慢提交照常入榜、审计查询按窗口长度另判一次。"""
    return {"count_all": True, "commit": COMMIT_CHECK, "span_seconds": float(getattr(opt, "window_s", 0) or 0)}


def _commit_lines(screening) -> tuple:
    """慢提交入榜时的两句:为什么它在榜上(要转述)、提交慢该往哪里查(不是锁)。"""
    if not getattr(screening, "promoted_ids", ()):
        return ()
    label = "sql_id " + "、".join(screening.promoted_ids)
    return screening.promoted_note(), syscommit.HINT % label


def _topsql_footer(screening, cut: list, min_pct: float, db_time_us: int = 0, top: int = 0) -> str:
    """Top SQL 表之后的几行(一行一句,没有就空串):
    ① 排除了几条系统 SQL(2026-12-01 v1.5.5 N5),不转述;
    ② 被排除的审计日志查询合计耗时大时单独一句(2026-12-01 v1.5.5 现场反馈第 2 项),要转述;
    ③ 入榜门槛截掉的几条,逐条给 sql_id 与耗时(2026-12-09,试跑发现;原来只在 ① 里带个条数);
    ④ 慢提交照常入榜时的说明与去向(2026-12-09,试跑发现;见 common/syscommit.py)。"""
    audit = screening.audit_note(*_audit_basis(db_time_us))
    lines = (screening.footer(), audit, _cut_line(cut, min_pct, db_time_us, top), *_commit_lines(screening))
    return "\n".join(x for x in lines if x)


def _topsql_notes(screening, cut: list, min_pct: float, db_time_us: int = 0) -> dict:
    """只进 JSON 的明细:排除的 sql_id 清单与补取次数(syssql.Screening.as_dict)、入榜门槛截掉的条数与清单;
    audit 按本窗口的分母重算(与文字里那一句一致)。"""
    return dict(screening.as_dict(), below_entry=len(cut), entry_min_dbtime_pct=min_pct,
                below_entry_ids=[{"sql_id": it[0], "elapsed_s": round(it[3] / 1e6, 3)} for it in cut],
                audit=screening.audit_dict(*_audit_basis(db_time_us)))


def _empty_headline(screening, wide: list, db_time_us: int, min_pct: float) -> str:
    """表里一条都没有时的那句话:全是系统 SQL / 没有正增量 / 没有一条够得上入榜门槛,三种说法不混。"""
    if wide:
        best = 100.0 * wide[0][3] / db_time_us if db_time_us > 0 else 0.0
        return "窗口内没有单条占 DB time ≥%g%% 的业务 SQL(最高的 %s 占 %.2f%%)" % (min_pct, wide[0][0], best)
    if screening.excluded_ids:
        cost = ",合计 %.1f 秒" % screening.excluded_seconds if screening.excluded_seconds > 0 else ""
        # 2026-12-01 v1.5.5:被排除的不只是内核 SQL(还有审计日志查询、COPY),说「非业务 SQL」
        return "窗口内只有非业务 SQL(%d 条%s),没有业务语句" % (len(screening.excluded_ids), cost)
    return "窗口内无正增量 SQL"


_WINDOW_GAPS = {
    "end_only": "新进入末端可见集合，缺起点",
    "partial_endpoints": "节点或用户的两端未完整配对",
    "counter_decreased": "同一节点和用户的累计计数倒退",
    "missing_elapsed": "耗时列缺测",
}


def _number(row, key):
    value = row.get(key)
    if value is None or str(value).strip() == "":
        return None
    number = int(value)
    return number if number >= 0 else None


def statement_rows(rows):
    """拆出可量化的窗口差额和仅能说明可见性的语句。老接口的来源未核验。"""
    items, gaps = [], {}
    for row in rows:
        sid = str(row["sid"])
        status = row.get("window_status")
        metrics = tuple(_number(row, name) for name in ("calls", "elapsed_us", "cpu_us", "spill_kb", "phys_blocks"))
        if status != "measured" or metrics[1] is None:
            reason = _WINDOW_GAPS.get(status, "结果未提供可核验的窗口差额")
            gaps[sid] = {"sql_id": sid, "reason": reason, "query": _clip_sql(row.get("query") or ""),
                         "end_elapsed_us": _number(row, "end_elapsed_us"),
                         "begin_groups": _number(row, "begin_groups"), "end_groups": _number(row, "end_groups"),
                         "paired_groups": _number(row, "paired_groups")}
            metrics = (None,) * len(metrics)
        items.append((sid, str(row.get("query") or ""), *metrics))
    return items, gaps


def add_coverage(d, visible_gaps, missing):
    parts = [d.footer] if d.footer else []
    if visible_gaps:
        d.notes["window_gaps"] = visible_gaps
        samples = []
        for gap in visible_gaps[:5]:
            elapsed = gap["end_elapsed_us"]
            endpoint = f"，末端可见累计 {elapsed / 1e6:g} 秒" if elapsed is not None else ""
            samples.append(f'{gap["sql_id"]}（{gap["reason"]}{endpoint}）')
        parts.append(f"本次另取到 {len(visible_gaps)} 条缺少完整窗口耗时的语句，未参与排行。示例：" + "、".join(samples))
    if missing:
        parts.append("部分资源列未采到完整窗口差额，各列仅在有实测差额的语句中比较。")
    d.footer = "\n".join(parts)


def table_row(it, total_elapsed, mark=""):
    sid, query, calls, elapsed, cpu, spill, phys = it
    pct = 100.0 * elapsed / total_elapsed if total_elapsed > 0 else 0.0
    return [sid, i64(calls) if calls is not None else "未采到", f2(elapsed / 1e6),
            f2(cpu / 1e6) if cpu is not None else "未采到", f2(spill / 1024) if spill is not None else "未采到",
            i64(phys) if phys is not None else "未采到", f2(pct), mark + query_cell(query)]


def _champions(wide: list) -> dict:
    """每个资源维度的冠军(在取回的整批里找)。并列时取在前面的(耗时更高的)那条。"""
    out = {}
    for label, idx in _CHAMP_IDX:
        observed = [it for it in wide if it[idx] is not None]
        out[label] = max(observed, key=lambda it: it[idx]) if observed else None
    return out


def _off_list(champs: dict, shown: set) -> list:
    """不在显示的前 N 名里、且该维度确有用量的元凶:[(item, [维度...])],同一条语句只列一次。"""
    out, seen = [], {}
    for label, idx in _CHAMP_IDX:
        it = champs.get(label)
        if it is None or it[0] in shown or it[idx] <= 0:
            continue
        if it[0] in seen:
            seen[it[0]][1].append(label)
            continue
        seen[it[0]] = (it, [label])
        out.append(seen[it[0]])
    return out


def _resource_leader(label, index, item):
    if item is None:
        return f"{label}:未采到"
    scale, unit = {"CPU": (1e6, "s"), "溢出": (1024, "MB"), "物理读": (1, "块"), "调用": (1, "次")}[label]
    value = item[index]
    if value == 0:
        return f"{label}:已测语句均为 0 {unit}"
    if value / scale <= 0.5:
        if label == "CPU":
            amount = f"{value / 1000:g}ms" if value >= 1000 else f"{value}μs"
        else:
            amount = f"{value}KB"
    else:
        amount = f"{value / scale:.0f}{unit}"
    return f"{label}:{item[0]}({amount})"


def _champion_line(items: list, wide: list, champs: dict, off_list: list, total_elapsed: int, basis="DB time",
                   db_label: str = "") -> str:
    """各项只为实测正用量列出语句。所有已测值为零时保留零值，全部缺测时说明缺口。
    db_label:DB time 那一项的整段文字(wdr_culprit.label,和上一窗口比过的);不给时写耗时第一那条。"""
    t_sid, t_elapsed, t_cpu = items[0][0], items[0][3], items[0][4]
    top_pct = 100.0 * t_elapsed / total_elapsed if total_elapsed > 0 else 0.0
    measured = [_resource_leader(label, index, champs[label]) for label, index in _CHAMP_IDX]
    cpu_text = cpu_share_text(t_cpu, t_elapsed) if t_cpu is not None else "CPU 未采到"
    lead = db_label or f"{basis}:{t_sid}({top_pct:.0f}%,{cpu_text})"
    return (f"各维度元凶 — {lead} ｜ "
            + " ｜ ".join(measured) + f"；元凶从耗时前 {len(wide)} 条里找，表里显示前 {len(items)} 条"
            + (f"，另列 {len(off_list)} 条榜外元凶" if off_list else ""))

def _interior_bounds(snapshots, window):
    times = {str(row.get("snapshot_id")): str(row.get("start_ts") or "") for row in snapshots}
    try:
        begin = times.get(str(window.begin_id)) or window.begin_ts
        end = times.get(str(window.end_id)) or window.end_ts
        if min(len(begin), len(end)) < 16:
            return None
        # 列快照精确到秒，更早的快照端点可能只剩分钟。仅取确定落在两端之间的时段。
        low = datetime.fromisoformat(begin) + timedelta(seconds=1 if len(begin) >= 19 else 60)
        high = datetime.fromisoformat(end)
        return (low, high) if low < high else None
    except (KeyError, ValueError):
        return None


def _matching_plan(row, template, bounds):
    text = str(row.get("query") or "")
    plan = str(row.get("query_plan") or "").strip()
    if not plan or not text or sqlqualify.comparison_tokens(text, True) != template:
        return None
    try:
        start = datetime.fromisoformat(row["start_time"])
        micros = Decimal(str(row["elapsed_ms"])) * 1000
        if not micros.is_finite() or micros < 0:
            return None
        finish = start + timedelta(microseconds=int(micros))
        if not bounds[0] <= start <= finish <= bounds[1]:
            return None
    except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation):
        return None
    if plan.startswith("Datanode Name:"):
        plan = plan.partition("\n")[2].strip()
    if not plan:
        return None
    return {"plan": plan, "start_time": row["start_time"], "finish_time": finish.isoformat(" "),
            "window_matched": True, "has_actual": explain_actual.has_actual(plan.lower()),
            "rows": row.get("n_returned_rows"), "db_time_ms": row.get("db_time_ms")}


def collect_ranking_plans(runner, ev):
    """读取已有语句历史，按语句编号、归一化正文和完整执行时间核对。"""
    top = next((d for d in ev.dims if d.dimension == "Top SQL"), None)
    if ev.window_error or not top or not top.rows:
        return {}
    ranked = top.notes.get("ranking_sql_ids", [row[0] for row in top.rows[:2]])
    if not ranked:
        return {}
    wanted = list(dict.fromkeys([*ranked, *(f.sql_id for f in ev.findings if f.sql_id)]))[:6]
    why = "所问窗口内未取得可与该语句匹配的历史计划"
    out = {sid: {"plan": "", "why": why} for sid in wanted}
    try:
        bounds = _interior_bounds(runner.run("wdr.snapshots", {"limit": 100}), ev.window)
        if not bounds:
            return out
        for sid in wanted:
            text = str(ev.sql_texts.get(sid) or "").strip()
            if not text or not str(sid).lstrip("-").isdigit():
                continue
            template = sqlqualify.comparison_tokens(text, True)
            history = runner.run("explain.plan_from_history", {"sid": int(sid)})
            for row in history:
                sample = _matching_plan(row, template, bounds)
                if sample and (not out[sid]["plan"] or sample["has_actual"]):
                    out[sid] = sample
                    if sample["has_actual"]:
                        break
    except access.QueryError:
        return out
    return out
