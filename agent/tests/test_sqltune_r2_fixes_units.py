"""sqltune 的几处输出修正(v1.6.1 r2,评测试跑发现):

- 函数的字符串参数被归一化成 ? 时按函数签名给值(date_trunc 的精度、to_char / to_date 的格式),不再兜底成 1;
- 按 sql_id 查不到而语句正在执行:直说「还在执行」并给 pid 与下一步,不叠「请 DBA 开启语句跟踪」;
- Column Statistics 给最高频的几个值与占比;Tables 把表本体与含索引的合计分成两列;
- 表名都写全 schema 时不再提示「表名不带 schema 时 EXPLAIN 可能报对象不存在」,search_path 说明只出一次。
数据都是自造的通用例子。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
# 别的技能也有 render / evidence / sqlfetch 这些同名模块:先清掉,确保导入的是 gaussdb-sqltune 的
for _m in ("render", "evidence", "sqlfetch", "placeholder", "funcargs", "tunemd", "selectivity", "sqltune"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import pytest  # noqa: E402

import evidence  # noqa: E402
import funcargs  # noqa: E402
import placeholder  # noqa: E402
import sqlfetch  # noqa: E402
import tunemd  # noqa: E402
from common import sqlnotfound  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402


# ---- 函数的字符串参数 ----------------------------------------------------------

def _values(sql):
    return [s.value for s in placeholder.substitute(sql, []).substitutions]


def test_date_trunc_precision_gets_a_string_not_one():
    sql = "SELECT count(*) FROM s.orders WHERE created_at >= date_trunc(?, current_date) AND amount > ?"
    r = placeholder.substitute(sql, [])
    assert r.substitutions[0].value == "'day'" and "date_trunc('day', current_date)" in r.sql
    assert r.substitutions[0].source == "rule" and "date_trunc" in r.substitutions[0].how
    assert r.substitutions[1].value == "50"                       # 别的位置照旧


def test_format_arguments_follow_the_function_signature():
    assert _values("SELECT 1 FROM t WHERE to_char(a.created_at + 1, ?) = ?") == ["'YYYY-MM-DD'", "'2024-01-15'"]
    assert _values("SELECT to_date(?, ?) FROM t") == ["'2024-01-01'", "'YYYY-MM-DD'"]
    assert _values("SELECT date_part(?, ts) FROM t") == ["'day'"]
    assert _values("SELECT pg_catalog.date_trunc(?, ts) FROM t") == ["'day'"]
    assert _values("SELECT split_part(name, ?, ?) FROM t") == ["','", "1"]


def test_single_argument_to_timestamp_keeps_a_number():
    assert _values("SELECT to_timestamp(?) FROM t") == ["1"]
    assert _values("SELECT to_timestamp(?, ?) FROM t") == ["'2024-01-01 00:00:00'", "'YYYY-MM-DD HH24:MI:SS'"]


def test_in_lists_values_and_nested_calls_are_not_function_args():
    assert funcargs.call_slot("SELECT 1 FROM t WHERE id IN (?, ?)", 29, 30)[0] == "in"
    assert funcargs.value_for("SELECT 1 FROM t WHERE id IN (?, ?)", 29, 30) is None
    sql = "SELECT date_trunc('month', coalesce(ts, ?)) FROM t"
    pos = sql.index("?")
    assert funcargs.call_slot(sql, pos, pos + 1) == ("coalesce", 1, 2)
    assert funcargs.value_for(sql, pos, pos + 1) is None
    cut = "SELECT date_trunc(?, ts"                                  # 文本被截断、括号没闭合:不猜
    assert funcargs.value_for(cut, cut.index("?"), cut.index("?") + 1) is None


def test_bind_still_wins_over_the_signature_rule():
    r = placeholder.substitute("SELECT date_trunc(?, ts) FROM t", ["month"])
    assert r.substitutions[0].value == "'month'" and r.substitutions[0].source == "bind"


# ---- 按 sql_id 查不到:正在执行 ------------------------------------------------

class _Runner:
    def __init__(self, active=None, active_error=False):
        self.active, self.active_error, self.calls = active, active_error, []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in (sqlfetch.HISTORY_SCRIPT, sqlfetch.STATEMENT_SCRIPT):
            return []
        if script == "explain.active_pid":
            if self.active_error:
                raise QueryError("script explain.active_pid not registered")
            return self.active or []
        raise QueryError("script %s not registered" % script)


def test_a_running_statement_is_named_with_its_pid_and_next_steps(monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    active = [{"pid": "4242", "query": "SELECT a.k, count(*) FROM s.big a JOIN s.other b ON a.k = b.k GROUP BY a.k",
               "query_start": "2026-01-02 03:04:05"}]
    with pytest.raises(sqlnotfound.SqlNotFound) as ei:
        sqlfetch.sql_fetch(_Runner(active), "777")
    msg = str(ei.value)
    assert "正在执行(pid=4242,开始于 2026-01-02 03:04:05)" in msg and "不是统计没开" in msg
    assert "explain.py --pid 4242" in msg and "gaussdb-memanalyze" in msg
    assert "FROM s.big a JOIN s.other b" in msg and "--sql-stdin" in msg
    assert "enable_stmt_track" not in msg and "按可能性排序" not in msg
    assert isinstance(ei.value, ValueError)                       # 调用方原有的 except ValueError 照常接住


def test_a_truncated_activity_text_is_flagged():
    sess = SimpleNamespace(pid=7, query="SELECT a FROM s.t WHERE a IN (", query_start="")
    msg = sqlfetch.running_message("9", sess)
    assert "不完整" in msg and "track_activity_query_size" in msg and "pid=7)" in msg


def test_not_running_drops_the_running_cause_and_tracking_is_conditional(monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    with pytest.raises(sqlnotfound.SqlNotFound) as ei:
        sqlfetch.sql_fetch(_Runner([]), "777")                    # 查过了,确实不在执行
    msg = str(ei.value)
    assert "按可能性排序" in msg and "语句还在执行" not in msg
    assert "只有别的语句也都查不到时才是这个原因" in msg


def test_when_the_activity_lookup_fails_still_running_is_listed(monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    with pytest.raises(sqlnotfound.SqlNotFound) as ei:
        sqlfetch.sql_fetch(_Runner(active_error=True), "777")
    msg = str(ei.value)
    assert "语句还在执行" in msg and "explain.py --pid" in msg
    assert sqlnotfound.message(_Runner(), "1", maybe_running=False).count("语句还在执行") == 0


def test_sqltune_main_does_not_append_the_tracking_hint(monkeypatch, capsys):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    import sqltune
    monkeypatch.setattr(sqltune, "sql_fetch", sqlfetch.sql_fetch)     # 全量跑测试时 sqltune 可能绑到别的技能的同名函数
    monkeypatch.setattr(sqltune.access, "for_conn", lambda *a, **k: _Runner([]))
    monkeypatch.setattr(sqltune.access, "may_provide_session", lambda *a, **k: False)
    assert sqltune.main(["777"]) == 1
    err = capsys.readouterr().err
    assert "都查不到" in err and "请 DBA 开启后再查" not in err


_ACTIVE = [{"pid": "4242", "query": "SELECT a.k FROM s.big a WHERE a.k > 0", "query_start": "2026-01-02 03:04:05"}]


def _main_with(monkeypatch, runner, argv):
    import sqltune
    monkeypatch.setattr(sqltune, "sql_fetch", sqlfetch.sql_fetch)
    monkeypatch.setattr(sqltune.access, "for_conn", lambda *a, **k: runner)
    monkeypatch.setattr(sqltune.access, "may_provide_session", lambda *a, **k: False)
    return sqltune.main(argv)


def test_a_running_statement_is_a_normal_exit_on_stdout(monkeypatch, capsys):
    """确认正在执行、已给 pid 与下一步:确定性结论,exit 0、打到标准输出(免得模型当报错重试)。"""
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    with pytest.raises(sqlnotfound.StatementRunning) as ei:
        sqlfetch.sql_fetch(_Runner(_ACTIVE), "777")
    assert str(ei.value.pid) == "4242" and isinstance(ei.value, sqlnotfound.SqlNotFound)
    assert _main_with(monkeypatch, _Runner(_ACTIVE), ["777"]) == 0
    cap = capsys.readouterr()
    assert "正在执行(pid=4242" in cap.out and "explain.py --pid 4242" in cap.out and cap.err == ""


def test_a_running_statement_in_json_says_status_running(monkeypatch, capsys):
    import json
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    assert _main_with(monkeypatch, _Runner(_ACTIVE), ["777", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["status"] == "running" and str(d["pid"]) == "4242" and "explain.py --pid 4242" in d["note"]


def test_not_running_and_not_found_still_exits_one(monkeypatch, capsys):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    assert _main_with(monkeypatch, _Runner(active_error=True), ["777"]) == 1      # 查不了活动会话:仍按查不到
    assert "都查不到" in capsys.readouterr().err


# ---- Column Statistics 的最高频值、Tables 的两列 -------------------------------

def _col(mcv="", freqs=""):
    return evidence.ColumnStat("orders", "acct", 120.0, 0.0, 8, 0.5, mcv, freqs)


def test_mcv_text_shows_the_top_values_with_percentages():
    c = _col('{900001,"a,b",42,7}', "{0.512,0.1,.05,0.01}")
    assert evidence.mcv_text(c) == "900001 51.2%; a,b 10.0%; 42 5.0%"
    long_val = "x" * 40
    assert evidence.mcv_text(_col("{%s}" % long_val, "{0.3}")).startswith("x" * 23 + "…")
    assert evidence.mcv_text(_col()) == "" and evidence.mcv_text(_col("{a}", "{oops}")) == ""


def _ev(**kw):
    base = dict(sql="SELECT 1", version="v", plan="Seq Scan on orders", analyzed=False)
    base.update(kw)
    return evidence.Evidence(**base)


def test_column_statistics_has_a_most_common_column_and_a_skew_note():
    rep = evidence.evidence_report(_ev(columns=[_col("{900001,42}", "{0.512,0.1}"), _col()]))
    sec = rep.split("## Column Statistics")[1].split("## Key Parameters")[0]
    assert "| MOST_COMMON(值 占比,前 3 个) |" in sec and "| 900001 51.2%; 42 10.0% |" in sec and "| — |" in sec
    assert "work_mem" in sec
    rep2 = evidence.evidence_report(_ev(columns=[_col()]))
    assert "work_mem" not in rep2.split("## Column Statistics")[1]       # 没有 MCV 就不出说明


def test_tables_split_the_table_body_from_the_total_with_indexes():
    t = evidence.TableInfo("s", "orders", 1000, 50000, 1280, "r", 15.5)
    gucs = [evidence.GUC("block_size", "8192", "")]
    rep = evidence.evidence_report(_ev(tables=[t], gucs=gucs))
    sec = rep.split("## Tables")[1].split("## Statistics Freshness")[0]
    assert "TABLE_MB(表本体)" in sec and "TOTAL_MB(含索引与TOAST)" in sec and "SIZE_MB" not in sec
    assert "| 10.0 | 15.5 |" in sec                                    # 1280 页 × 8 KB = 10.0 MB;合计 15.5 MB
    rep = evidence.evidence_report(_ev(tables=[t]))                      # 没取到 block_size:本体写 n/a,不猜
    assert "| n/a | 15.5 |" in rep


# ---- search_path 说明 ---------------------------------------------------------

class _PlanRunner:
    def __init__(self):
        self.calls = []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script == evidence.VERSION_SCRIPT:
            return [{"version": "openGauss 5.0.3"}]
        if script.startswith("sqltune.plan_"):
            return [{"QUERY PLAN": "Seq Scan on orders  (cost=0.00..1.00 rows=1 width=4)"}]
        return []


def test_fully_qualified_tables_get_no_search_path_note():
    ev = evidence.collect(_PlanRunner(), None, "select * from app.orders o join app.items i on o.id = i.oid",
                          False, schema="app")
    assert ev.search_path_note == ""
    assert "search_path" not in evidence.evidence_report(ev)


def test_unqualified_tables_keep_the_note_and_it_appears_once():
    ev = evidence.collect(_PlanRunner(), None, "select * from app.orders o join items i on o.id = i.oid",
                          False, schema="app")
    assert "补全" in ev.search_path_note
    tr = SimpleNamespace(sql_id="", schema="app", schema_source="--schema", evidence=ev)
    head = tunemd.header(tr)
    assert "Search path" not in head and "search_path" not in head       # 抬头不再重复
    assert evidence.evidence_report(ev).count(ev.search_path_note) == 1
