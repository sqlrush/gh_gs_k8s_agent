"""v1.5.6(2026-12-01)Harbor A12 / E04 —— WDR 这一侧的脚本兜底。

A12:Top SQL 表里第二条的文本被截成「select a.customer_id, count(*) from app.orders a, …」(实际是订单表自连接),
     回答按列名猜成「orders / customers 关联」—— 库里没有 customers 表。脚本层:
     ① 表格里截断的格子带明确的标记「…〔截断〕」;
     ② collect 证据包在 Top SQL 表后列出被截断那几条的全文(前 5 条、每条最多 400 字),最终报告 ② 里列前 3 条;
     ③ 「给智能体的下一步」:全文已在证据包里的,提醒照全文解释;证据包里也放不全的,给一步 gaussdb-sqlfetch 取全文;
     ④ 不到 1 分钟的窗口写「不足 1 分钟」,不写「0 分钟」。
E04:附录里模型另取的执行计划,标明不是这段时间里那次执行;没有 actual 行的写明是现在做的估算计划。
"""
from __future__ import annotations

import contextlib
import io
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "followup", "wdr",
           "wdr_topsql", "wdr_degrade"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import appendix                                          # noqa: E402
import collectors as C                                   # noqa: E402
import finalreport                                       # noqa: E402
import followup                                          # noqa: E402
import report                                            # noqa: E402
import thresholds                                        # noqa: E402
import util                                              # noqa: E402
import wdr                                               # noqa: E402
import wdr_topsql as T                                   # noqa: E402
from interp import parse_interp                          # noqa: E402
from model import Evidence, Options, Window              # noqa: E402

# A12 夹具里的两条语句(第二条就是被猜错的那条:订单表自连接)
Q_EVENTS = ("select shop_id, count(*), max(md5(payload || id::text || md5(payload))) "
            "from app.order_events group by shop_id order by 2 desc limit 20")
Q_SELF_JOIN = ("select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount "
               "and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id "
               "order by 2 desc limit 10")
SID_EVENTS, SID_SELF_JOIN = "1918372401", "2903901246"


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    """判定缓存落在状态目录:测试里指到临时目录,不碰开发机上真的 GSDB_HOME。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))


def stmt(sid, elapsed_s, query, cpu_s=0.0, calls=1):
    return {"sid": sid, "query": query, "calls": str(calls), "elapsed_us": str(int(elapsed_s * 1e6)),
            "cpu_us": str(int(cpu_s * 1e6)), "spill_kb": "0", "phys_blocks": "0"}


class Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, script, values=None):
        return self.rows if script == "wdr.top_sql" else []


def a12_evidence(rows=None, duration_min=0):
    """照 A12 夹具:约 11 秒的窗口,两条 Top SQL,文本都超过表格那一格的长度。"""
    rows = rows if rows is not None else [stmt(SID_EVENTS, 5.3, Q_EVENTS, cpu_s=20.35, calls=14),
                                          stmt(SID_SELF_JOIN, 2.4, Q_SELF_JOIN, cpu_s=2.38)]
    opt = Options(begin=3, end=4, top=10, thresholds=thresholds.default_thresholds())
    opt.db_time_us, opt.sql_texts = int(8.1e6), {}
    d = C.collect_topsql(Runner(rows), opt)
    win = Window(begin_id=3, end_id=4, begin_ts="2026-12-01 00:52", end_ts="2026-12-01 00:52",
                 duration_min=duration_min, scope="node", node="dn_1")
    return Evidence(conn="api/demo", window=win, dims=[d], findings=d.findings, sql_texts=opt.sql_texts)


def top_rows(ev):
    return ev.dims[0].rows


# ---- ① 表格里的截断标记 ----------------------------------------------------------------------------------

def test_query_cell_marks_truncation_clearly():
    short = "select 1 from t"
    assert T.query_cell(short) == short
    cell = T.query_cell(Q_SELF_JOIN)
    assert cell.endswith(T.TRUNC_MARK) and cell == Q_SELF_JOIN[:T.QUERY_CELL_CHARS] + "…〔截断〕"
    assert T.query_cell("") == T.NO_TEXT and T.query_cell("   ") == T.NO_TEXT
    assert T.query_cell("/* app=order-svc */ select 1") == "select 1"      # 开头注释照旧剥掉


def test_collected_top_sql_rows_carry_the_marker():
    rows = top_rows(a12_evidence())
    assert [r[0] for r in rows] == [SID_EVENTS, SID_SELF_JOIN]
    assert all(str(r[-1]).endswith("…〔截断〕") for r in rows)
    assert rows[1][-1] == "select a.customer_id, count(*) from app.orders a, …〔截断〕"


# ---- ② 证据包与最终报告里的全文 --------------------------------------------------------------------------

def test_cut_texts_lists_full_text_in_table_order():
    ev = a12_evidence()
    cuts = T.cut_texts(top_rows(ev), ev.sql_texts)
    assert [c.sql_id for c in cuts] == [SID_EVENTS, SID_SELF_JOIN]
    assert cuts[1].text == Q_SELF_JOIN and not cuts[1].still_cut


def test_cut_texts_is_bounded_and_flags_what_still_does_not_fit():
    rows = [[str(i), T.query_cell("select %d " % i + "x" * 80)] for i in range(8)]
    texts = {"0": "select 0 " + "y" * 500,                      # 超过 400 字:只给前 400 字,仍要 sqlfetch
             "1": "select 1 from t（全文已截断）",              # 存档时已截断(SQL_TEXT_MAX)
             "3": "select 3 from t"}                              # "2" 没有全文
    cuts = T.cut_texts(rows, texts)
    assert len(cuts) == T.FULLTEXT_ROWS == 5
    assert len(cuts[0].text) == T.FULLTEXT_CHARS == 400 and cuts[0].still_cut
    assert cuts[1].still_cut and cuts[2].still_cut and cuts[2].text == ""
    assert not cuts[3].still_cut and cuts[3].text == "select 3 from t"
    assert len(T.cut_texts(rows, texts, limit=T.REPORT_FULLTEXT_ROWS)) == 3


def test_cut_texts_skips_rows_that_were_not_truncated():
    rows = [["1", "select 1 from t"], ["2", T.NO_TEXT], []]
    assert T.cut_texts(rows, {"1": "select 1 from t"}) == []
    assert T.fulltext_md([]) == "" and T.report_fulltext(rows, {}) == []


def test_fulltext_section_wording_for_agent_and_for_user():
    cuts = [T.CutText("11", "select 11", False), T.CutText("22", "select 22 " + "z" * 10, True),
            T.CutText("33", "", True)]
    agent = T.fulltext_md(cuts)
    assert agent.startswith("**表里截断了的 SQL 全文**（前 5 条，每条最多 400 字）：")
    assert "- `11`：select 11\n" in agent
    assert "…〔仍截断，全文按 sql_id 用 gaussdb-sqlfetch 取〕" in agent
    assert "- `33`：证据包里没有全文，按 sql_id 用 gaussdb-sqlfetch 取" in agent
    user = T.fulltext_md(cuts, for_user=True)
    assert "（前 3 条，每条最多 400 字）" in user and "gaussdb-sqlfetch" not in user   # 给用户的不提技能名
    assert "…〔仍截断，可按 sql_id 查看全文〕" in user and "这次没有采到全文，可按 sql_id 查看" in user


def test_collect_evidence_lists_the_truncated_sql_after_the_table():
    out = report.render_evidence(a12_evidence())
    table_at = out.index("…〔截断〕 |")
    section_at = out.index("**表里截断了的 SQL 全文**（前 5 条，每条最多 400 字）：")
    assert table_at < section_at
    assert "- `%s`：%s" % (SID_SELF_JOIN, Q_SELF_JOIN) in out          # 自连接的全文就在证据包里


def test_collect_evidence_has_no_fulltext_section_when_nothing_is_truncated():
    ev = a12_evidence(rows=[stmt("7", 5.0, "select 1 from t")])
    assert "表里截断了的 SQL 全文" not in report.render_evidence(ev)


def _interp():
    return parse_interp('{"summary": "窗口很短", "findings": []}')


def test_final_report_lists_top3_full_text_in_markdown_and_ansi():
    ev = a12_evidence()
    md = finalreport.render_report(ev, _interp(), fmt="md")
    culprit = md[md.index("## ② 问题与元凶"):md.index("## ③")]
    assert "**表里截断了的 SQL 全文**（前 3 条，每条最多 400 字）：" in culprit
    assert "- `%s`：%s" % (SID_SELF_JOIN, Q_SELF_JOIN) in culprit
    ansi = finalreport.render_report(ev, _interp(), fmt="ansi", no_color=True)
    culprit = ansi[ansi.index("② 问题与元凶"):ansi.index("③ 解决方案")]
    assert "  表里截断了的 SQL 全文（前 3 条，每条最多 400 字）：" in culprit and "**" not in culprit
    assert Q_SELF_JOIN in culprit


# ---- ③ 给智能体的下一步 ----------------------------------------------------------------------------------

def test_fulltext_items_fetch_only_what_the_evidence_cannot_show():
    cuts = [T.CutText("11", "select 11", False), T.CutText("-22", "select 22", True)]
    steps, notes = followup.fulltext_items(cuts)
    assert [s.cmd for s in steps] == ["python3 ../gaussdb-sqlfetch/scripts/sqlfetch.py -22"]
    assert "先用 gaussdb-sqlfetch 取全文，再解释它做什么" in steps[0].why
    assert len(notes) == 1 and "sql_id 11 " in notes[0] and "照全文解释它做什么" in notes[0]
    assert "不要按看得到的列名猜表" in notes[0]
    assert followup.fulltext_items([]) == ([], [])


def _block(ev) -> str:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        wdr._announce_followup(ev, "")
    return err.getvalue()


def test_agent_block_points_at_the_full_text_already_in_the_evidence():
    block = _block(a12_evidence())
    assert "## 给智能体的下一步（不转述给用户）" in block
    assert "sql_id %s、%s 的文本被截断" % (SID_EVENTS, SID_SELF_JOIN) in block
    assert "「表里截断了的 SQL 全文」" in block and "sqlfetch.py" not in block


def test_agent_block_asks_for_sqlfetch_when_the_text_does_not_fit():
    long_sql = Q_SELF_JOIN + " union all " + Q_SELF_JOIN + " union all " + Q_SELF_JOIN
    ev = a12_evidence(rows=[stmt(SID_SELF_JOIN, 2.4, long_sql, cpu_s=2.38)])
    block = _block(ev)
    assert "python3 ../gaussdb-sqlfetch/scripts/sqlfetch.py %s" % SID_SELF_JOIN in block
    assert "先用 gaussdb-sqlfetch 取全文，再解释它做什么" in block


# ---- ④ 窗口时长 ------------------------------------------------------------------------------------------

def test_minutes_text_says_under_one_minute():
    assert util.minutes_text(0) == "不足 1 分钟"
    assert util.minutes_text(None) == "不足 1 分钟"
    assert util.minutes_text("x") == "不足 1 分钟"
    assert util.minutes_text(18) == "18 分钟"


def test_window_line_under_one_minute_in_evidence_and_reports():
    ev = a12_evidence(duration_min=0)
    assert "时长 不足 1 分钟" in report.render_evidence(ev)
    assert "时长 不足 1 分钟" in finalreport.render_report(ev, _interp(), fmt="md")
    assert "时长 不足 1 分钟" in finalreport.render_report(ev, _interp(), fmt="ansi", no_color=True)
    assert "时长 0 分钟" not in report.render_evidence(ev)


# ---- E04:附录里模型另取的计划 ----------------------------------------------------------------------------

def _plan_head(plan, hist=None):
    m = SimpleNamespace(plans={"9": plan}, hist_plans={"9": hist or {}})
    return appendix._emit_plan(m, "9").split("\n")[0]


def test_appendix_labels_a_model_plan_as_an_estimate_taken_now():
    head = _plan_head("Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)")
    assert head == ("- 执行计划（分析时另取的，不是这段时间里记下的那次执行；"
                    "是现在对这条 SQL 做的估算计划（EXPLAIN，没有执行））：")


def test_appendix_model_plan_with_actual_rows_is_still_not_the_window_execution():
    head = _plan_head("Seq Scan on t  (cost=0.00..1.00 rows=1 width=4) (actual time=0.01..0.02 rows=1 loops=1)")
    assert head == "- 执行计划（分析时另取的，不是这段时间里记下的那次执行）："


def test_appendix_history_plan_keeps_its_own_label():
    head = _plan_head("ignored", hist={"plan": "Hash Join", "start_time": "00:52", "db_time_ms": "5", "rows": "1"})
    assert head.startswith("- 执行计划（SQL 历史里记下的真实执行计划：00:52 那次执行")
