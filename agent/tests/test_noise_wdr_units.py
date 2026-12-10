"""v1.5.5 降噪(2026-12-01 现场《六技能噪音分析报告》)—— WDR:N5、N7、N8。

N5 Top SQL 的「已排除 N 条非业务 SQL(sql_id…)」挂在标题(榜首)后面 → 挪到表后一行(DimResult.footer),
   sql_id 清单只进 JSON(DimResult.notes);collect 的证据包、render 的 md / ansi 报告都在表后出这一行。
N7 followup 的「下一步（给你执行，不要把命令贴给用户）」混在输出里 → 「## 给智能体的下一步（不转述给用户）」
   区块,放在整个输出最后(stdout 先冲掉再打 stderr);wdr 脚本里不再有同类说法。
N8 ① 元凶行明确展示 CPU 时间与耗时的比值。超过 100% 时仍须有计划才能确认是否并行。
   ② Top SQL 表 query 为空 → 按 sql_id 补取(与 slowsql 同一个取文本函数,中间件 / 直连同一条 runner.run),
      取不到写「文本未采集」;
   ③ 入榜门槛:占窗口 DB time 低于 0.5%(thresholds.top_sql_min_dbtime_pct)的不上榜。
"""
from __future__ import annotations

import dataclasses
import io
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "followup", "wdr",
           "wdr_topsql", "wdr_degrade"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C                                   # noqa: E402
import finalreport                                       # noqa: E402
import followup                                          # noqa: E402
import model                                             # noqa: E402
import report                                            # noqa: E402
import thresholds                                        # noqa: E402
import wdr                                               # noqa: E402
import wdr_degrade                                       # noqa: E402
from common import access                                # noqa: E402
from interp import Interp                                # noqa: E402
from model import DimResult, Evidence, Finding, Options, Severity, Window  # noqa: E402


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    """判定缓存落在状态目录:测试里指到临时目录,不碰开发机上真的 GSDB_HOME。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))


def stmt(sid, elapsed_s, query="SELECT * FROM fl.acct WHERE id = ?", cpu_s=0.0, spill_mb=0.0, calls=1, phys=0):
    return {"window_status": "measured", "sid": sid, "query": query, "calls": str(calls), "elapsed_us": str(int(elapsed_s * 1e6)),
            "cpu_us": str(int(cpu_s * 1e6)), "spill_kb": str(int(spill_mb * 1024)), "phys_blocks": str(phys)}


class Runner:
    """wdr.top_sql 给预设行;sqlfetch.* 按 sql_id 给正文(值一律是字符串,中间件与直连回来的都是这样)。
    某个脚本给成异常 = 中间件上没登记 / 执行失败。"""

    def __init__(self, rows, statement=None, history=None):
        self.rows, self.statement, self.history, self.calls = rows, statement or {}, history or {}, []

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        if name == "wdr.top_sql":
            return self.rows[: int(params["top"])]
        src = {"sqlfetch.from_statement": self.statement, "sqlfetch.from_history": self.history}.get(name)
        if isinstance(src, Exception):
            raise src
        if src is not None:
            q = src.get(str(params["sid"]))
            return [{"query": q, "user_name": "app", "schema_name": "fl"}] if q else []
        return []


def _opt(db_time_s=1000.0, top=10, **th):
    o = Options(begin=1, end=2, top=top,
                thresholds=dataclasses.replace(thresholds.default_thresholds(), **th))
    o.db_time_us = int(db_time_s * 1e6)
    o.sql_texts = {}
    return o


# ---------------------------------------------------------------- N5 排除说明:表后一行

def test_exclusion_line_moves_from_the_headline_to_the_footer():
    rows = [stmt("9", 300, "select ?, ?, t.* from dbe_perf.summary_statio_all_indexes t"),
            stmt("1", 200), stmt("2", 100, "SELECT * FROM fl.orders")]
    d = C.collect_topsql(Runner(rows), _opt())
    assert d.headline.startswith("各维度元凶") and "已排除" not in d.headline and "9、" not in d.headline
    assert d.footer == "取到的前 3 条里另有 1 条系统 SQL 未列入(合计 300 秒)"
    assert d.notes["excluded"] == ["9"] and "lookups" in d.notes


def test_footer_and_notes_survive_the_evidence_json_and_old_packs_still_load():
    d = DimResult(dimension=model.DIM_TOPSQL, headline="h", headers=["sql_id"], rows=[["1"]],
                  footer="另有 1 条系统 SQL 未列入", notes={"excluded": ["9"]})
    back = DimResult.from_dict(d.to_dict())
    assert back.footer == d.footer and back.notes == d.notes
    plain = DimResult(dimension=model.DIM_TOPSQL, headline="h").to_dict()
    assert "footer" not in plain and "notes" not in plain, "空的不进 JSON(只增不减,老消费方看不到变化)"
    assert DimResult.from_dict({"dimension": "Top SQL", "headline": "h"}).footer == ""


def _ev_with_footer():
    d = DimResult(dimension=model.DIM_TOPSQL, available=True, headline="各维度元凶 — DB time:1(20%)",
                  headers=["sql_id", "占DB time%", "query"], rows=[["1", "20.00", "select 1"]],
                  footer="另有 2 条系统 SQL 未列入(合计 800 秒)")
    return Evidence(conn="og5", window=Window(begin_id=1, end_id=2), dims=[d])


def test_collect_markdown_prints_the_footer_after_the_table():
    out = report.render_evidence(_ev_with_footer())
    assert out.index("| sql_id |") < out.index("> 另有 2 条系统 SQL 未列入(合计 800 秒)")
    assert out.index("各维度元凶") < out.index("| sql_id |")


@pytest.mark.parametrize("fmt", ["md", "ansi"])
def test_final_report_prints_the_footer_after_the_table(fmt, tmp_path):
    out = finalreport.render_report(_ev_with_footer(), Interp(), fmt=fmt, no_color=True, kb_dir=tmp_path)
    head = "| sql_id |" if fmt == "md" else "sql_id"
    pos = out.index("另有 2 条系统 SQL 未列入")
    assert out.index(head) < pos


# ---------------------------------------------------------------- N7 给智能体的下一步:区块、放最后

def _string_literals(path: pathlib.Path) -> list:
    """脚本里的字符串字面量(会被打印出去的只可能在这里面);注释不算 —— 注释里记着改之前的原话。"""
    import tokenize
    with path.open("rb") as fh:
        return [t.string for t in tokenize.tokenize(fh.readline) if t.type == tokenize.STRING]


def test_no_agent_directed_phrases_left_in_wdr_scripts():
    """「给你执行」「不要把命令贴给用户」「请把这段话转给用户」这类话统一进「给智能体的下一步」区块。"""
    for p in _SCRIPTS.glob("*.py"):
        text = "\n".join(_string_literals(p))
        for phrase in ("给你执行", "不要把命令贴给用户", "请把这段话转给用户", "请用户把那几段"):
            assert phrase not in text, "%s 里还有「%s」" % (p.name, phrase)


def test_deadlock_evidence_speaks_to_the_reader_not_about_the_user():
    """死锁证据会原样进用户看的报告:直接对读的人说(「把那几段贴过来」),不再用第三人称写给模型(「请用户…」)。
    解析入口照旧点名(test_lockwait_deadlocklog_units.py 钉住);给模型的交代在下一步区块里。"""
    assert "deadlock detected" in C._DEADLOCK_EV and "候选" in C._DEADLOCK_EV and "--deadlock-log" in C._DEADLOCK_EV
    assert "请用户" not in C._DEADLOCK_EV and "必须标明" not in C._DEADLOCK_EV
    assert "--deadlock-log -" in followup.manual_notes([Finding("Database Stat", "WDR_DEADLOCK", Severity.WARN,
                                                                "m", "v", "t", "e")])[0]


class _Merged:
    """模拟「stdout 接到管道、2>&1 合并」:stdout 进缓冲、flush 才落地;stderr 直接落地。"""

    def __init__(self):
        self.merged, self.buf = [], []
        outer = self

        class _Out(io.StringIO):
            def write(self, s):
                outer.buf.append(s)
                return len(s)

            def flush(self):
                outer.merged.append("".join(outer.buf))
                outer.buf.clear()

        class _Err(io.StringIO):
            def write(self, s):
                outer.merged.append(s)
                return len(s)
        self.out, self.err = _Out(), _Err()

    def text(self):
        return "".join(self.merged) + "".join(self.buf)


def test_collect_puts_the_agent_block_last(monkeypatch):
    """区块走 stderr、证据包走 stdout:不先冲掉 stdout,合并输出里区块会跑到证据包前面(N7「放在输出最后」)。"""
    import datetime as _dt
    now = _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ev = Evidence(conn="og5", window=Window(begin_id=1, end_id=2, begin_ts=now, end_ts=now),
                  dims=[DimResult(dimension=model.DIM_TOPSQL, headline="各维度元凶")],
                  findings=[Finding(model.DIM_TOPSQL, "WDR_TOPSQL_CPU_HEAVY", Severity.NOTICE, "m", "v", "t", "e",
                                    sql_id="4198238080")])
    m = _Merged()
    monkeypatch.setattr(sys, "stdout", m.out)
    monkeypatch.setattr(sys, "stderr", m.err)
    monkeypatch.setattr(wdr.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: ev)
    monkeypatch.setattr(wdr.common.config, "resolved_name", lambda c: "og5")
    monkeypatch.setattr(wdr, "default_native_path", lambda instance, now=None: "")
    monkeypatch.setattr(wdr.reports, "archive", lambda *a, **k: None)
    monkeypatch.setattr(wdr.reports, "announce", lambda *a, **k: None)
    assert wdr.main(["collect", "-c", "og5", "--begin", "1", "--end", "2"]) == 0
    text = m.text()
    block = text.index(followup.BLOCK_TITLE)
    assert text.index("# WDR Evidence") < text.index("## Collection Notes") < block, "证据包整份在区块之前"
    assert "explain.py --sql-id 4198238080" in text[block:]
    assert text.count(followup.BLOCK_TITLE) == 1


# ---------------------------------------------------------------- N8 ① CPU 时间/耗时

@pytest.mark.parametrize("cpu,elapsed,text", [
    (138, 100, "CPU 时间/耗时 138%"),
    (60, 100, "CPU 时间/耗时 60%"),
    (100, 100, "CPU 时间/耗时 100%"),
    (5, 0, "CPU 时间/耗时无法计算"),
])
def test_cpu_share_text(cpu, elapsed, text):
    assert C.cpu_share_text(cpu, elapsed) == text


def test_champion_line_uses_the_new_wording():
    d = C.collect_topsql(Runner([stmt("1", 100, cpu_s=138)]), _opt())
    assert "DB time:1(10%,CPU 时间/耗时 138%)" in d.headline
    assert "CPU占" not in d.headline
    heavy = next(f for f in d.findings if f.code == "WDR_TOPSQL_CPU_HEAVY")
    assert heavy.value.startswith("CPU 时间/耗时 138%")


# ---------------------------------------------------------------- N8 ② query 为空按 sql_id 补

def test_empty_query_is_filled_by_sql_id_and_archived():
    r = Runner([stmt("11", 200, query=""), stmt("12", 100)],
               statement={"11": "SELECT o.id FROM fl.orders o WHERE o.st = ?"})
    opt = _opt()
    d = C.collect_topsql(r, opt)
    q = {row[0]: row[-1] for row in d.rows}
    assert q["11"].startswith("SELECT o.id FROM fl.orders") and q["12"].startswith("SELECT * FROM fl.acct")
    assert opt.sql_texts["11"].startswith("SELECT o.id FROM fl.orders")
    asked = [c for c in r.calls if c == ("sqlfetch.from_statement", {"sid": 11})]
    assert len(asked) == 1, "排除系统 SQL 时补过的,填表时直接用,不再取第二次"


def test_empty_query_falls_back_to_history_when_statement_script_fails():
    """中间件上 sqlfetch.from_statement 没登记 / 执行失败(QueryError)时退到 statement_history。"""
    r = Runner([stmt("11", 200, query="")], statement=access.QueryError("HTTP 400"),
               history={"11": "SELECT * FROM fl.orders WHERE id = ?"})
    d = C.collect_topsql(r, _opt())
    assert d.rows[0][-1].startswith("SELECT * FROM fl.orders")


def test_text_that_cannot_be_found_says_so_instead_of_a_blank_cell():
    opt = _opt()
    d = C.collect_topsql(Runner([stmt("11", 200, query="")]), opt)
    assert d.rows[0][0] == "11" and d.rows[0][-1] == C.NO_TEXT == "文本未采集"
    assert "11" not in opt.sql_texts, "补不到的不存空串"
    assert d.rows[0][1] == "归属未定" and "仅列为候选" in d.headline
    assert d.notes["ranking_sql_ids"] == [] and not d.findings and not opt.spill_champ


# ---------------------------------------------------------------- N8 ③ 入榜门槛

def test_exclusion_and_entry_cut_are_separate_lines():
    """排除口径(不转述)一行;门槛截掉的逐条给 sql_id 与耗时,另起一行(2026-12-09,评测试跑发现:原来只给条数)。"""
    rows = [stmt("9", 300, "select ?, ?, t.* from dbe_perf.summary_statio_all_indexes t"), stmt("1", 600),
            stmt("3", 0.03)]
    d = C.collect_topsql(Runner(rows), _opt())
    assert d.footer.splitlines() == [
        "取到的前 3 条里另有 1 条系统 SQL 未列入(合计 300 秒)",
        "按耗时排在前 10 名内、但占 DB time 不足 0.5% 的 1 条业务 SQL 未列入上表（不是没有）：3（0.03 秒，占 <0.01%）"]


def test_statements_under_half_a_percent_of_db_time_are_not_listed():
    rows = [stmt("1", 600), stmt("2", 6), stmt("3", 0.03)]          # 窗口 DB time 1000 秒:60%、0.6%、0.003%
    d = C.collect_topsql(Runner(rows), _opt())
    assert [r[0] for r in d.rows] == ["1", "2"]
    assert d.footer == "按耗时排在前 10 名内、但占 DB time 不足 0.5% 的 1 条业务 SQL 未列入上表（不是没有）：3（0.03 秒，占 <0.01%）"
    assert d.notes["below_entry"] == 1 and d.notes["entry_min_dbtime_pct"] == 0.5
    assert d.notes["below_entry_ids"] == [{"sql_id": "3", "elapsed_s": 0.03}]
    assert thresholds.default_thresholds().top_sql_min_dbtime_pct == 0.5


def test_no_cut_without_a_real_db_time():
    """分母退成本榜合计时,占比说明不了占实例负载多少,不据此截。"""
    d = C.collect_topsql(Runner([stmt("1", 600), stmt("3", 0.03)]), _opt(db_time_s=0))
    assert [r[0] for r in d.rows] == ["1", "3"] and d.footer == ""


def test_an_off_list_champion_is_still_listed_under_the_cut():
    """入榜门槛只管按耗时的榜;落盘冠军哪怕耗时占比不够,仍按「榜外·溢出冠军」列出来。"""
    rows = [stmt("1", 600), stmt("7", 2, spill_mb=4000)]            # 0.2%,但落盘最多
    d = C.collect_topsql(Runner(rows), _opt())
    assert [r[0] for r in d.rows] == ["1", "7"] and d.rows[1][-1].startswith("〔榜外·溢出冠军〕")
    assert d.footer == "", "门槛截掉、却作为榜外元凶列出来的,不算「未列入」"


def test_a_window_where_nothing_reaches_the_cut_says_so():
    d = C.collect_topsql(Runner([stmt("1", 3), stmt("2", 1)]), _opt())
    assert d.rows == [] and d.findings == []
    assert d.headline == "窗口内没有单条占 DB time ≥0.5% 的业务 SQL(最高的 1 占 0.30%)"
    assert d.footer == ("按耗时排在前 10 名内、但占 DB time 不足 0.5% 的 2 条业务 SQL 未列入上表（不是没有）："
                        "1（3.00 秒，占 0.30%）、2（1.00 秒，占 0.10%）")


# ---------------------------------------------------------------- N2 采集器兜底 / N1 无法查询的部分同因合并

_HTTP400 = "调用中间件失败：HTTP 400 Bad Request：agent诊断脚本执行失败"


class WindowRunner:
    """窗口与开关取得到;其余脚本一律按 fail 处理(给 QueryError,带中间件那段提示 —— 与 client.user_error 一样)。"""

    def __init__(self, fail=None):
        from common.grmp.hints import with_hint
        self.fail = fail if fail is not None else with_hint(_HTTP400)

    def run(self, name, params=None):
        if name == "wdr.window":
            return [{"b_start": "2026-12-01 10:00", "e_start": "2026-12-01 10:20", "dur": "20"}]
        if name == "wdr.wdr_enabled":
            return [{"enable_wdr_snapshot": "on"}]
        if name == "wdr.node_name":
            return [{"pgxc_node_name": "dn_1"}]
        raise access.QueryError(self.fail)


def _collect(runner):
    return C.collect_evidence(runner, Options(begin=1, end=2, top=10, thresholds=thresholds.default_thresholds()))


def test_a_collector_that_crashes_only_takes_its_own_dimension_down(monkeypatch, tmp_path):
    """现场 N2:认不出的取回值抛 ValueError,一路抛到 main,整份报告只剩一行 error。"""
    def collect_cache(runner, opt):
        raise ValueError("取回的值认不出:[B@6d06d69c。请确认白名单已导入最新增量")

    monkeypatch.setattr(C, "collect_cache", collect_cache)
    ev = _collect(WindowRunner())
    dims = {d.dimension: d for d in ev.dims}
    assert len(ev.dims) == 8, "其余维度照常出(这里它们因 HTTP 400 各自降级)"
    bad = dims[model.DIM_CACHE]
    assert not bad.available and bad.note.startswith("这一部分的数据处理出错，已跳过（ValueError：取回的值认不出:[B@6d06d69c")
    assert "详情编号 E-" in bad.note
    log = (tmp_path / "gdaa" / "logs" / "grmp-errors.log").read_text(encoding="utf-8")
    assert "wdr 维度 Cache / Memory 采集出错" in log and "Traceback" in log, "原文与堆栈进本机诊断日志"


def test_post_steps_that_crash_do_not_void_the_evidence(monkeypatch):
    def boom(*a, **k):
        raise KeyError("query_plan")

    monkeypatch.setattr(C, "collect_plans", boom)
    monkeypatch.setattr(C, "_attribute_spill", boom)
    ev = _collect(WindowRunner())
    assert ev.sql_plans == {} and len(ev.dims) == 8


def test_everything_down_for_the_same_reason_is_said_once():
    """现场一个全挂的库:8 维 + 原生报告都是同一句 HTTP 400 —— 整份只剩一句实例级结论加一段合并说明。"""
    ev = _collect(WindowRunner())
    out = report.render_evidence(ev)
    # 同一原因只说一次;中间件那句原文换成人话(2026-12-01 v1.5.5 缺陷 B:模型三次里三次复述「执行失败」)
    assert out.count(wdr_degrade.MIDDLEWARE_REASON) == 1, "同一原因只说一次"
    assert "agent诊断脚本执行失败" not in out and "HTTP 400" not in out
    assert "这次全部 9 项都查不了,原因相同" in out and wdr_degrade.NOTHING_COLLECTED in out
    assert "## Deterministic Findings" not in out and "## Top SQL" not in out, "不出空的维度小节与发现表"
    assert "这一项无法查询" not in out, "合并后不再用单项口吻"
    u = ev.to_dict()["unavailable"]
    assert u["count"] == 9 and u["total"] == 9 and u["nothing_collected"] is True
    assert {i["kind"] for i in u["items"]} == {"dimension", "native_report"}


def test_some_down_lists_the_parts_once_and_each_section_just_points_there():
    d_ok = DimResult(dimension=model.DIM_DBSTAT, available=True, headline="死锁 0", headers=["死锁"], rows=[["0"]])
    reason = _HTTP400 + "\n提示:这一项无法查询,不影响其余部分。中间件只回了这一句"
    ev = Evidence(conn="og5", window=Window(begin_id=1, end_id=2),
                  dims=[d_ok, model.degraded(model.DIM_CACHE, reason), model.degraded(model.DIM_FILEIO, reason)])
    out = report.render_evidence(ev)
    assert out.count(wdr_degrade.MIDDLEWARE_REASON) == 1 and "agent诊断脚本执行失败" not in out
    assert "- Cache / Memory、File IO(2 项):" in out
    assert out.count("> 不可用（原因见「无法查询的部分」）") == 2
    assert out.index("## 无法查询的部分") < out.index("## Deterministic Findings")
    assert "降级（不可用）的维度：Cache / Memory、File IO（原因见「无法查询的部分」）" in out


@pytest.mark.parametrize("fmt", ["md", "ansi"])
def test_final_report_merges_the_reasons_too(fmt, tmp_path):
    d_ok = DimResult(dimension=model.DIM_DBSTAT, available=True, headline="死锁 0", headers=["死锁"], rows=[["0"]])
    bad = [model.degraded(x, _HTTP400) for x in (model.DIM_CACHE, model.DIM_FILEIO)]
    out = finalreport.render_report(Evidence(conn="og5", window=Window(begin_id=1, end_id=2), dims=[d_ok] + bad),
                                    Interp(), fmt=fmt, no_color=True, kb_dir=tmp_path)
    assert out.count(wdr_degrade.MIDDLEWARE_REASON) == 1 and "agent诊断脚本执行失败" not in out
    assert "无法查询的部分" in out
    assert out.index("无法查询的部分") < out.index("① 负载画像"), "先说清这次没查到什么,再进正文"
    assert out.count("不可用（原因见「无法查询的部分」）") >= 2, "维度概览里每个查不了的维度只写这一句"


@pytest.mark.parametrize("fmt", ["md", "ansi"])
def test_final_report_with_nothing_collected_is_one_sentence(fmt, tmp_path):
    bad = [model.degraded(x, _HTTP400) for x in (model.DIM_LOADPROFILE, model.DIM_CACHE)]
    out = finalreport.render_report(Evidence(conn="og5", window=Window(begin_id=1, end_id=2), dims=bad),
                                    Interp(), fmt=fmt, no_color=True, kb_dir=tmp_path)
    assert wdr_degrade.NOTHING_COLLECTED in out and "这次全部 2 项都查不了" in out
    assert "① 负载画像" not in out and "附录" not in out


# ---------------------------------------------------------------- 审计日志查询与 COPY(2026-12-01 v1.5.5 现场反馈第 2、4 项)

def test_wdr_top_sql_drops_audit_and_copy_and_adds_the_audit_line_with_db_time_as_basis():
    rows = [stmt("7", 299, "SELECT * FROM pg_query_audit(now()-interval '1 day', now())"),
            stmt("8", 120, "COPY (select REGEXP_REPLACE(t.OPERATION_NO, ?, ?, ?), t.INST_NUM from ods.t t) TO STDOUT"),
            stmt("1", 200)]
    d = C.collect_topsql(Runner(rows), _opt())                      # 窗口 DB time 1000 秒
    assert [r[0] for r in d.rows] == ["1"]
    first, second = d.footer.splitlines()
    assert first == "取到的前 3 条里另有 2 条系统 SQL 未列入(合计 419 秒)"
    assert second.startswith("其中审计日志查询(pg_query_audit)1 条、合计 299 秒,占窗口 DB time 30%")
    assert d.notes["kinds"] == {"审计日志查询": 1, "数据同步与导入导出(COPY)": 1}
    assert d.notes["audit"]["basis"] == "窗口 DB time" and d.notes["audit"]["note"] == second
    out = report.render_evidence(Evidence(conn="og5", window=Window(begin_id=1, end_id=2), dims=[d]))
    assert ("> " + first + "\n\n> " + second) in out, "两句各成一行,提示词按行区分转不转述"
