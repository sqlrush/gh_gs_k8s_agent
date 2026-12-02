"""WDR Top SQL 维度的展示与取舍 —— 正文怎么显示、补空正文、入榜门槛、各维度元凶、表后那一行。

2026-12-01 v1.5.5 从 collectors.py 拆出来(那个文件已超过 800 行,降噪又加了一批小函数)。取数与确定性发现
(collect_topsql、_topsql_findings)仍在 collectors.py —— 表头字面量 `headers=[...]` 要留在那里,
tests/test_frontend_contract_units.py 从那个文件的源码里核对大盘读的列名。collectors.py 原样导出这里的名字,
老的调用方与测试(collectors._strip_lead_comments 等)不受影响。

item 元组的形状:(sql_id, query, calls, elapsed_us, cpu_us, spill_kb, phys_blocks)。
"""
from __future__ import annotations

from typing import List, NamedTuple

# 存档里单条 SQL 文本的上限。存档会经 HTTP 发给大盘,几百条语句各带几十 KB
# 会把这份 JSON 撑到打不开 —— 超了就截断并留标记,**明确告诉读的人这是截断过的**。
SQL_TEXT_MAX = 4000

# 根因里带的 SQL 片段长度:够认出是哪条语句,又不至于把一行证据撑爆。
SQL_BRIEF = 80

# 快照里没存正文、按 sql_id 也补不到时,query 那一格写这几个字,不留空格子(2026-12-01 v1.5.5 噪音报告 N8)
NO_TEXT = "文本未采集"

# 元凶的维度 → 在 item 元组里的下标
_CHAMP_IDX = (("CPU", 4), ("溢出", 5), ("物理读", 6), ("调用", 2))

# ---- 表里截断的 SQL 文本(2026-12-01 v1.5.6,Harbor A12)----------------------------------------------------
# A12:Top SQL 表里第二条的文本被截成「select a.customer_id, count(*) from app.orders a, …」(实际是订单表自连接),
# 模型没取全文,按列名猜成「orders / customers 关联」—— 库里根本没有 customers 表。脚本层兜底两件事:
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

    现场的 SQL 常常在最前面挂注释:ORM 的 `/* app=order-svc */`、批处理的说明、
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
    """「CPU 时间/耗时 X%」(2026-12-01 v1.5.5 噪音报告 N8)。

    原来写「CPU占138%」:分子是这条 SQL 的 CPU 时间、分母是它的耗时,并行执行时多个线程的 CPU 时间累加,
    可以超过耗时 —— 「占 138%」读起来像算错了。改成把分子分母写明,只在超过 100% 时补一句原因。
    """
    pct = round(100.0 * cpu_us / elapsed_us) if elapsed_us > 0 else 0
    return "CPU 时间/耗时 %d%%%s" % (pct, "(并行执行时可超过 100%)" if pct > 100 else "")


def footer_md(footer: str) -> str:
    """表后几行的 markdown:一行一个引用块(排除口径与审计那一句分开,提示词按行区分转不转述)。"""
    return "".join("> %s\n\n" % line for line in (footer or "").splitlines() if line.strip())


# 审计那一句里占比的分母:有窗口 DB time 时用它(与「占DB time%」列同一个分母),没有就用本榜涵盖总耗时
_AUDIT_BASIS_DBTIME = "窗口 DB time"


def _audit_basis(db_time_us: int) -> tuple:
    return (db_time_us / 1e6, _AUDIT_BASIS_DBTIME) if db_time_us > 0 else (None, "本榜涵盖总耗时")


def _topsql_footer(screening, cut: int, min_pct: float, db_time_us: int = 0) -> str:
    """Top SQL 表之后的几行(一行一句,没有就空串):
    ① 排除了几条系统 SQL、入榜门槛截掉了几条(2026-12-01 v1.5.5 N5 / N8),不转述;
    ② 被排除的审计日志查询合计耗时大时单独一句(2026-12-01 v1.5.5 现场反馈第 2 项),要转述。"""
    parts = [screening.footer()] if screening.footer() else []
    if cut:
        parts.append("占 DB time 不足 %g%% 的 %d 条未列入" % (min_pct, cut))
    audit = screening.audit_note(*_audit_basis(db_time_us))
    return "\n".join(x for x in (";".join(parts), audit) if x)


def _topsql_notes(screening, cut: int, min_pct: float, db_time_us: int = 0) -> dict:
    """只进 JSON 的明细:排除的 sql_id 清单与补取次数(syssql.Screening.as_dict)、入榜门槛截掉的条数;
    audit 按本窗口的分母重算(与文字里那一句一致)。"""
    return dict(screening.as_dict(), below_entry=cut, entry_min_dbtime_pct=min_pct,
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


def _champions(wide: list) -> dict:
    """每个资源维度的冠军(在取回的整批里找)。并列时取在前面的(耗时更高的)那条。"""
    out = {}
    for label, idx in _CHAMP_IDX:
        best = wide[0] if wide else None
        for it in wide:
            if it[idx] > best[idx]:
                best = it
        out[label] = best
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


def _champion_line(items: list, wide: list, champs: dict, off_list: list, total_elapsed: int) -> str:
    """「各维度元凶」行:每个资源维度的冠军 SQL 往往不是同一条,而且不一定在按耗时排的前 top 名里。

    2026-12-01 v1.5.5:① 榜首的「CPU占138%」改成「CPU 时间/耗时 138%(并行执行时可超过 100%)」(N8,
    见 cpu_share_text);② 末尾不再挂「已排除 N 条非业务 SQL(sql_id…)」—— 那句挪到表后(DimResult.footer,N5)。
    """
    t_sid, t_elapsed, t_cpu = items[0][0], items[0][3], items[0][4]
    top_pct = 100.0 * t_elapsed / total_elapsed if total_elapsed > 0 else 0.0
    by_cpu, by_spill, by_phys, by_calls = champs["CPU"], champs["溢出"], champs["物理读"], champs["调用"]
    return (
        f"各维度元凶 — DB time:{t_sid}({top_pct:.0f}%,{cpu_share_text(t_cpu, t_elapsed)}) ｜ "
        f"CPU:{by_cpu[0]}({by_cpu[4] / 1e6:.0f}s) ｜ 溢出:{by_spill[0]}({by_spill[5] / 1024:.0f}MB) ｜ "
        f"物理读:{by_phys[0]}({by_phys[6]}块) ｜ 调用:{by_calls[0]}({by_calls[2]}次)；"
        f"元凶从耗时前 {len(wide)} 条里找，表里显示前 {len(items)} 条"
        + (f"，另列 {len(off_list)} 条榜外元凶" if off_list else ""))
