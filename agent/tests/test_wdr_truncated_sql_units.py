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
    return {"window_status": "measured", "sid": sid, "query": query, "calls": str(calls), "elapsed_us": str(int(elapsed_s * 1e6)),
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
    assert [s.cmd for s in steps] == ["python3 $GSDB_SKILLS_DIR/gaussdb-sqlfetch/scripts/sqlfetch.py -22"]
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
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-sqlfetch/scripts/sqlfetch.py %s" % SID_SELF_JOIN in block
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


def test_focused_window_report_uses_collected_rows_and_keeps_full_archive(monkeypatch, tmp_path, capsys):
    ev = a12_evidence()
    monkeypatch.setattr(wdr.access, "for_conn", lambda *args, **kwargs: object())
    monkeypatch.setattr(wdr.common.config, "resolved_name", lambda name: ev.conn)
    monkeypatch.setattr(wdr, "collect_evidence", lambda _runner, _options: ev)
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    assert wdr.main(["collect", "-c", "demo", "--begin", "3", "--end", "4", "--focus", "top-sql"]) == 0
    capture = capsys.readouterr()
    assert "WDR 窗口 SQL 排名" in capture.out and "snap 3" in capture.out and "snap 4" in capture.out
    assert Q_EVENTS in capture.out and Q_SELF_JOIN in capture.out
    assert "5.30" in capture.out and "20.35" in capture.out
    assert "mode=fanout" not in capture.err
    assert "本次未取得本窗内与该语句匹配的执行计划" in capture.out
    assert "窗口累计 CPU 不能分摊给某个算子" in capture.out and "业务归属" in capture.out
    assert "已覆盖所选快照窗口" in capture.err.splitlines()[-1]
    assert "直接成文" in capture.err.splitlines()[-1] and "无需查看帮助、源码、存档" in capture.err.splitlines()[-1]
    assert list((tmp_path / "reports" / "wdr").glob("*/*.json"))


def test_focused_window_report_keeps_missing_ranking_unknown():
    ev = a12_evidence()
    ev.dims = []
    report_text = report.render_sql_ranking(ev)
    assert "未返回窗口 SQL 排名" in report_text and "0 秒" not in report_text
    guidance = report.ranking_next_step(ev)
    assert "取数缺口" in guidance and "已覆盖" not in guidance


def test_standard_ranking_run_uses_the_window_returned_to_the_agent(tmp_path, monkeypatch):
    import importlib.util
    import json

    harbor = pathlib.Path(__file__).resolve().parents[2] / 'eval/harbor'
    spec = importlib.util.spec_from_file_location('standard_wdr_runner', harbor / 'bin/oracle_run.py')
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    question = tmp_path / 'question.md'
    question.write_text('查看最近两个快照的 SQL 排名。')
    answer = tmp_path / 'answer.md'
    answer.write_text('窗口来自刚才的快照清单。')
    out = tmp_path / 'result.json'
    solve = harbor / 'tasks/A12-wdr-parallel/oracle/solve.sh'
    responses = iter(('会话句柄：`testabcd12`', '建议窗口：`--begin 28 --end 34`（最近两个快照）。', '窗口 SQL 榜单'))
    monkeypatch.setattr(runner, 'run', lambda command, env=None: (0, next(responses)))
    assert runner.main(['oracle', solve, answer, question, out]) == 0
    commands = [s['tool_calls'][0]['arguments']['command'] for s in json.loads(out.read_text())['steps'] if 'tool_calls' in s]
    assert sum(cmd.count('wdr.py snaps') for cmd in commands) == 1
    assert commands[-1].endswith('--begin 28 --end 34')
    assert not runner.bindings('快照不连续，未获得建议窗口')


def test_ranked_plans_require_the_same_window_and_normalized_sql_and_preserve_samples():
    ev = a12_evidence()
    class WindowHistory:
        def __init__(self):
            self.calls = []

        def run(self, name, params):
            self.calls.append((name, params))
            if name == "wdr.snapshots":
                return [{"snapshot_id": 3, "start_ts": "2026-12-01 00:52:10"},
                        {"snapshot_id": 4, "start_ts": "2026-12-01 00:52:23"}]
            assert name == "explain.plan_from_history"
            text = ev.sql_texts[str(params["sid"])]
            good = {"start_time": "2026-12-01 00:52:13.000002", "elapsed_ms": "125.001", "query": text,
                    "query_plan": "Gather (actual time=0.002..0.120 rows=6 loops=1)\n  Workers Launched: 2"}
            wrong = dict(good, query="SELECT 1 FROM unrelated", query_plan="错误语句")
            before = dict(good, start_time="2026-12-01 00:52:09.910000", query_plan="同分钟窗前")
            cross = dict(good, start_time="2026-12-01 00:52:22.999000", query_plan="结束越过窗口")
            if str(params["sid"]) == SID_SELF_JOIN:
                good = dict(good, query_plan="Nested Loop (cost=1..10 rows=120)")
            estimated = dict(good, query_plan="Gather  (cost=4..8 rows=20)")
            return [wrong, before, cross, estimated, good] if str(params["sid"]) == SID_EVENTS else [wrong, before, cross, good]

    runner = WindowHistory()
    ev.sql_plans = T.collect_ranking_plans(runner, ev)
    draft = report.render_sql_ranking(ev)
    assert set(ev.sql_plans) == {SID_EVENTS, SID_SELF_JOIN}
    assert ev.sql_plans[SID_EVENTS]["finish_time"] == "2026-12-01 00:52:13.125003"
    assert "Workers Launched: 2" in draft and "含节点的实际执行数据" in draft
    assert "Nested Loop" in draft and "只记录计划结构和估算" in draft
    assert all(word not in draft for word in ("同分钟窗前", "结束越过窗口", "错误语句"))
    assert "一次历史执行只说明该次记录" in draft and "窗口累计 CPU 不能分摊给某个算子" in draft
    assert len(runner.calls) == 3 and "同窗计划只说明" in report.ranking_next_step(ev)


def test_ranked_plans_with_unavailable_history_keep_the_actual_ranking_and_no_old_plan():
    ev = a12_evidence()
    class Unavailable:
        def run(self, name, params):
            raise C.access.QueryError("历史不可用")

    plans = T.collect_ranking_plans(Unavailable(), ev)
    assert all(not p["plan"] for p in plans.values())
    ev.sql_plans = {SID_EVENTS: {"plan": "窗外旧扫描", "start_time": "2026-11-30 01:00:00"}}
    draft = report.render_sql_ranking(ev)
    assert "窗外旧扫描" not in draft and SID_EVENTS in draft and "20.35" in draft
    assert "本次未取得匹配的历史计划" in report.ranking_next_step(ev)


def test_a12_review_requires_window_ranking_parallel_cpu_and_business_advice():
    import tomllib
    task = _ROOT.parent / "eval/harbor/tasks/A12-wdr-parallel"
    reference = (task / "tests/reference.md").read_text()
    rubric = tomllib.loads((task / "tests/quality/judge.toml").read_text())
    match = next(c for c in rubric["criterion"] if c["name"] == "matches_reference")["description"]
    assert rubric["judge"]["reference"] == "/tests/reference.md"
    assert "必须做到" in match and "任一条没做到" in match
    assert "耗时第一、CPU 第一都是 bi-report" in reference and "第二是订单表自连接" in reference
    assert "多个线程的 CPU 累加" in reference and "建议落到业务" in reference


def test_execution_mode_follows_each_statements_own_window_plan():
    ev = a12_evidence([stmt(SID_EVENTS, 4.66, Q_EVENTS, cpu_s=18.28, calls=14),
                       stmt(SID_SELF_JOIN, 2.38, Q_SELF_JOIN, cpu_s=2.38)])
    missing = "该语句是串行还是并行、用了几个核，均未证实"
    output = report.render_sql_ranking(ev)
    assert output.count(missing) == 2 and "两者相近、相等" in output
    assert "是否串行或并行" in report.ranking_next_step(ev)
    sample = {"start_time": "2026-12-01 00:52:15", "window_matched": True, "has_actual": True}
    ev.sql_plans[SID_EVENTS] = dict(sample, plan="Gather (actual time=0.2..1.3 rows=7 loops=1)\n  Workers Launched: 2")
    mixed = report.render_sql_ranking(ev)
    assert mixed.count(missing) == 1 and SID_SELF_JOIN in next(row for row in mixed.splitlines() if missing in row)
    assert "Workers Launched: 2" in mixed and "判断其他语句是否串行或并行，须看各自的记录" in report.ranking_next_step(ev)
    ev.sql_plans[SID_SELF_JOIN] = dict(sample, plan="Result (actual time=0.001..0.001 rows=1 loops=1)")
    both = report.render_sql_ranking(ev)
    assert missing not in both and "Workers Launched: 2" in both and "Result (actual time=" in both
    assert both.count("含节点的实际执行数据") == 2
    task = _ROOT.parent / "eval/harbor/tasks/A12-wdr-parallel/tests"
    assert "一条串行的订单表自连接慢查询" in (task / "reference.md").read_text()
    judge = (task / "quality/judge.toml").read_text()
    assert "能在这些输出里找到依据" in judge and "读过的报告存档" in judge


def test_displayed_ranking_size_does_not_count_every_active_statement():
    ev = a12_evidence()
    evidence = report.render_sql_ranking(ev)
    assert SID_EVENTS in evidence and SID_SELF_JOIN in evidence
    assert "所列条数是展示范围" in evidence
    assert "全部有耗时的语句数需独立计数" in report.ranking_next_step(ev)
