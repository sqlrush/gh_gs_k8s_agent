"""v1.5.5 降噪(2026-12-01 现场《六技能噪音分析报告》)—— 慢 SQL / Top SQL 榜与执行计划入口:N5、N6。

N5 「已排除 N 条非业务 SQL…sql_id 一长串」放在榜首:
   · 压成一行「另有 N 条系统 SQL 未列入(合计 X 秒)」,在榜单**之后**;sql_id 清单只进 JSON;
   · --format json 时那一行走 stderr,要排在 JSON 之后(stdout 有缓冲、stderr 没有,不先冲掉 stdout 就会跑到前面);
   · 补取全文的进度提示不再打(syssql 侧见 test_syssql_units.py)。
N6 执行计划入口:
   · 榜上归一化文本(带占位符)标「取计划请走 SQL 调优」,非查询语句标「非查询语句,不取计划」,文字与 JSON 都给;
   · explain 的全表扫描规则不对系统表 / 系统视图出「加索引」建议;
   · explain --sql-id 拿到归一化文本一句指路、退出码 0(见 test_explain_entry_units.py)。
"""
from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
for _d in ("gaussdb-slowsql", "gaussdb-topsql"):
    sys.path.insert(0, str(_ROOT / "skills" / _d / "scripts"))
for _m in ("slowsql", "topsql", "delta", "span", "render", "waits"):
    sys.modules.pop(_m, None)

import slowsql  # noqa: E402
import topsql  # noqa: E402
import delta as delta_mod  # noqa: E402
from common import syssql  # noqa: E402


def _load(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_EXPLAIN_DIR = _ROOT / "skills" / "gaussdb-explain" / "scripts"
explain = _load("explain_for_noise_test", _EXPLAIN_DIR / "explain.py")
explain_sqlfetch = _load("explain_sqlfetch_for_noise_test", _EXPLAIN_DIR / "sqlfetch.py")


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    """判定缓存落在状态目录:测试里指到临时目录,不碰开发机上真的 GSDB_HOME。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))


class _Merged:
    """模拟「stdout 接到管道、2>&1 合并」:stdout 写进缓冲、flush 才落到合并流;stderr 直接落到合并流。"""

    def __init__(self):
        self.merged, self._buf = [], []

    def stdout(self):
        outer = self

        class _Out(io.StringIO):
            def write(self, s):
                outer._buf.append(s)
                return len(s)

            def flush(self):
                outer.merged.append("".join(outer._buf))
                outer._buf.clear()
        return _Out()

    def stderr(self):
        outer = self

        class _Err(io.StringIO):
            def write(self, s):
                outer.merged.append(s)
                return len(s)
        return _Err()

    def text(self) -> str:
        return "".join(self.merged) + "".join(self._buf)          # 进程退出时剩下的 stdout 最后落地


WDR_THREAD = "select ?, ?, t.* from dbe_perf.summary_statio_all_indexes t"


class _SlowRunner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, script, values=None):
        if script == "slowsql.slow_sql":
            return self.rows[: values["limit"]]
        return []


def _slow(sid, query, total="9.0"):
    return {"unique_sql_id": sid, "query": query, "calls": "3", "avg_ms": "3000", "total_sec": total,
            "cpu_sec": "1.0", "rows": "1"}


def _slow_main(monkeypatch, rows, argv):
    monkeypatch.setattr(slowsql.access, "for_conn", lambda conn, timeout=None: _SlowRunner(rows))
    monkeypatch.setattr(slowsql.cli, "apply_session_arg", lambda args: None)
    return slowsql.main(argv)


# ---------------------------------------------------------------- N5 排除说明:末尾一行

def test_slowsql_json_note_lands_after_the_json_in_merged_output(monkeypatch):
    """现场看到的「放在榜首」:stdout 有缓冲、stderr 没有,合并输出里 stderr 那句先出来。"""
    m = _Merged()
    monkeypatch.setattr(sys, "stdout", m.stdout())
    monkeypatch.setattr(sys, "stderr", m.stderr())
    rows = [_slow("1", WDR_THREAD), _slow("2", "UPDATE fl.a SET x = ? WHERE id = ?")]
    assert _slow_main(monkeypatch, rows, ["-c", "x", "--format", "json"]) == 0
    text = m.text()
    assert text.index('"sql_id": "2"') < text.index("另有 1 条系统 SQL 未列入")
    assert "sql_id 1" not in text and "补取全文" not in text


def test_topsql_cumulative_markdown_puts_the_line_after_the_table(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))

    class R:
        def run(self, script, values=None):
            if script == "topsql.top_sql":
                return [{"unique_sql_id": s, "query": q, "calls": "1", "total_sec": t, "avg_ms": "1", "rows": "1"}
                        for s, q, t in [("1", WDR_THREAD, "50"), ("2", "UPDATE fl.a SET x = ?", "40"),
                                        ("3", "SELECT * FROM fl.b", "30")]][: values["limit"]]
            return []

    monkeypatch.setattr(topsql.access, "for_conn", lambda conn, timeout=None: R())
    monkeypatch.setattr(topsql.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(topsql.common.config, "resolved_name", lambda c: "x")
    assert topsql.main(["-c", "x", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert out.index("| SQL_ID |") < out.index("> 取到的前 3 条里另有 1 条系统 SQL 未列入(合计 50 秒)。")   # 1.6.1 r2 count_all
    assert "榜上只列业务 SQL" not in out and "sql_id 1" not in out


def test_screening_json_only_grows():
    """JSON 契约只增不减:原有键一个不少,另加 footer / lookups。"""
    rows = [("1", "select count(*) from pg_class"), ("2", "select * from fl.a")]
    s = syssql.screen(rows, sql_id=lambda r: r[0], text=lambda r: r[1])
    d = s.as_dict()
    assert {"excluded", "excluded_seconds", "unresolved", "guessed", "kinds", "note", "brief"} <= set(d)
    assert d["excluded"] == ["1"] and d["footer"] == "另有 1 条系统 SQL 未列入" and d["lookups"] == 0


def test_seconds_round_half_up_above_ten():
    assert syssql._seconds(52.5) == "53" and syssql._seconds(309.4) == "309" and syssql._seconds(2.46) == "2.5"


# ---------------------------------------------------------------- N6 榜单条目怎么取计划

@pytest.mark.parametrize("sql,hint", [
    ("SELECT * FROM fl.orders WHERE id = ?", syssql.PLAN_HINT_SQLTUNE),
    ("select * from fl.orders where id = $1 and st = $2", syssql.PLAN_HINT_SQLTUNE),
    ("/* app=svc */ SELECT * FROM fl.t WHERE k = :k", syssql.PLAN_HINT_SQLTUNE),
    ("SELECT * FROM fl.orders WHERE id = 42", ""),                      # 带真实值:直接 explain
    ("SELECT a::text FROM fl.t", ""),                                   # `::type` 不是占位符
    ("SELECT 'a?b', x FROM fl.t -- 为什么?", ""),                       # 字符串与注释里的问号不算
    ("COPY fl.t FROM STDIN", syssql.PLAN_HINT_NOT_QUERY),
    ("copy (select * from fl.t) to stdout", syssql.PLAN_HINT_NOT_QUERY),
    ("INSERT INTO fl.t VALUES (?, ?)", syssql.PLAN_HINT_NOT_QUERY),     # 非查询优先于占位符
    ("UPDATE fl.a SET x = $1 WHERE id = $2", syssql.PLAN_HINT_NOT_QUERY),
    ("DELETE FROM fl.a WHERE id = ?", syssql.PLAN_HINT_NOT_QUERY),
    ("MERGE INTO fl.a USING fl.b ON (a.id = b.id) WHEN MATCHED THEN UPDATE SET x = 1", syssql.PLAN_HINT_NOT_QUERY),
    ("CALL fl.p_settle(?)", syssql.PLAN_HINT_NOT_QUERY),
    ("WITH d AS (DELETE FROM fl.a RETURNING id) SELECT count(*) FROM d", syssql.PLAN_HINT_NOT_QUERY),
    ("(SELECT 1) UNION SELECT 2", ""),                                  # 认不出首关键字:不标
    ("/* 被截断的长注释,没有收尾", ""),
    ("", ""),
    (None, ""),
])
def test_plan_hint(sql, hint):
    assert syssql.plan_hint(sql) == hint


@pytest.mark.parametrize("sql", [
    "select * from t where a = ? and b = $3",
    "select * from t where a = :name",
    "select a::int from t",
    "select 1",
    "update t set a = $1",
])
def test_placeholder_rule_matches_sqlfetch(sql):
    """common 里引不到各技能的 sqlfetch,正则照抄了一份 —— 两边对不带常量 / 注释的文本必须判得一样。"""
    assert syssql.has_placeholders(sql) == (explain_sqlfetch.count_placeholders(sql) > 0)


def test_plan_hint_fields_for_json():
    assert syssql.plan_hint_fields("COPY t FROM STDIN") == {"plan_hint": "not_query",
                                                          "plan_hint_text": "非查询语句,不取计划"}
    assert syssql.plan_hint_fields("select 1 from fl.t") == {"plan_hint": "", "plan_hint_text": ""}


def _stmt(sid, query):
    return slowsql.StmtRow(sid, query, 3, 3000.0, 9.0, 1.0, 1)


def test_slowsql_table_marks_rows_and_the_footer_says_follow_the_mark():
    # COPY 自 2026-12-01 v1.5.5 起不上榜(syssql 归「数据同步与导入导出」),榜上会被标「非查询」的是 INSERT / UPDATE 这类
    out = slowsql.stmt_table("Slow SQL", [_stmt("1", "SELECT * FROM fl.a WHERE id = ?"),
                                         _stmt("2", "INSERT INTO fl.b SELECT * FROM fl.c"), _stmt("3", "SELECT * FROM fl.c")])
    assert "| 计划 | QUERY |" in out
    assert "| 取计划请走 SQL 调优 |" in out and "| 非查询语句,不取计划 |" in out
    assert "(「计划」列有标记的按标记走)" in out


def test_slowsql_table_without_marks_is_unchanged():
    """整张榜没有要标的:不加这一列,页脚照旧 —— 不为没发现的事占地方。"""
    out = slowsql.stmt_table("Slow SQL", [_stmt("3", "SELECT * FROM fl.c")])
    assert "计划 |" not in out and "按标记走" not in out
    assert out.endswith("直接说「看 sql_id <SQL_ID> 的执行计划」。\n")


def test_slowsql_json_rows_only_grow(monkeypatch, capsys):
    rows = [_slow("2", "UPDATE fl.a SET x = ? WHERE id = ?"), _slow("3", "SELECT * FROM fl.b WHERE k = ?")]
    assert _slow_main(monkeypatch, rows, ["-c", "x", "--format", "json"]) == 0
    got = json.loads(capsys.readouterr().out)
    old_keys = {"sql_id", "query", "calls", "avg_ms", "total_sec", "cpu_sec", "rows"}
    assert all(old_keys <= set(r) for r in got)
    assert [(r["plan_hint"], r["plan_hint_text"]) for r in got] == [
        ("not_query", "非查询语句,不取计划"), ("sqltune", "取计划请走 SQL 调优")]


def _top(sid, query):
    return topsql.StmtRow(sid, query, 1, 10.0, 10.0, 1, 1.0, 1.0)


def test_topsql_tables_mark_rows():
    cum = topsql.stmt_table("Top SQL by time", [_top("1", "INSERT INTO fl.t VALUES (?)"), _top("2", "SELECT 1 FROM fl.t")])
    assert "| 计划 | QUERY |" in cum and "| 非查询语句,不取计划 |" in cum and "按标记走" in cum
    plain = topsql.stmt_table("Top SQL by time", [_top("2", "SELECT 1 FROM fl.t")])
    assert "计划 |" not in plain and "按标记走" not in plain
    row = delta_mod.DeltaRow(sql_id="9", query="SELECT * FROM fl.t WHERE id = $1", calls=1, total_sec=1.0,
                             avg_ms=1000.0, rows=1, is_new=False)
    res = delta_mod.DeltaResult(rows=[row], span_s=60, reset=False, note="n")
    out = topsql.delta_table("Top SQL", res, "time")
    assert "| 计划 | QUERY |" in out and "| 取计划请走 SQL 调优 |" in out


def test_topsql_json_row_only_grows():
    d = topsql.row_json({"sql_id": "1", "query": "COPY t FROM STDIN", "calls": 1})
    assert d["sql_id"] == "1" and d["calls"] == 1 and d["plan_hint"] == "not_query"


# ---------------------------------------------------------------- N6 系统表不出加索引建议

@pytest.mark.parametrize("plan", [
    "Aggregate  (cost=1..2 rows=1)\n  ->  Seq Scan on pg_class  (cost=0.00..18.12 rows=412 width=0)",
    "Seq Scan on pg_catalog.pg_class c  (cost=0.00..18.12 rows=412 width=0)",
    "Seq Scan on dbe_perf.statement  (cost=0.00..1.00 rows=1 width=8)",
    'Seq Scan on "information_schema"."tables"  (cost=0.00..1.00 rows=1 width=8)',
    "Seq Scan on gs_wlm_session_history  (cost=0.00..1.00 rows=1 width=8)",
])
def test_no_index_advice_on_system_tables(plan):
    """现场:`select count(*) from pg_class` 的计划出了「Full table scan; consider an index…」。"""
    assert [f for f in explain.scan_plan(plan) if f.kind == "seq_scan"] == []


def test_business_tables_still_get_the_advice():
    plan = ("Nested Loop  (cost=0..9 rows=1)\n"
            "  ->  Seq Scan on pg_class  (cost=0..1 rows=1)\n"
            "  ->  Seq Scan on fl.orders o  (cost=0..1 rows=1)")
    found = explain.scan_plan(plan)
    seq = [f for f in found if f.kind == "seq_scan"]
    assert len(seq) == 1 and "fl.orders" in seq[0].detail
    assert any(f.kind == "nestloop_seqscan" for f in found)


def test_nested_loop_over_system_tables_only_gives_no_join_index_advice():
    plan = ("Nested Loop  (cost=0..9 rows=1)\n"
            "  ->  Seq Scan on pg_class c  (cost=0..1 rows=1)\n"
            "  ->  Seq Scan on pg_namespace n  (cost=0..1 rows=1)")
    assert not [f for f in explain.scan_plan(plan) if f.kind in ("seq_scan", "nestloop_seqscan")]


def test_an_unrecognised_scan_target_is_treated_as_business():
    """认不出对象名时照旧给建议(方向保守)。"""
    assert explain.seq_scan_target("Seq Scan  (cost=0..1)") == ""
    assert [f.kind for f in explain.scan_plan("Seq Scan  (cost=0..1)")] == ["seq_scan"]
