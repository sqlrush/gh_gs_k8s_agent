"""L0 · 本地再加工(common/wl/localsql.py、runflow.shape):类型推断、分组 / 排序 / 过滤 / 聚合、授权回调、截断与落盘。"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import catalog as cat  # noqa: E402
from common.wl import localsql as L  # noqa: E402
from common.wl import runflow, sqlparse  # noqa: E402

COLS = ["pid", "state", "app", "dur", "start", "note"]
ROWS = [
    {"pid": "1", "state": "idle in transaction", "app": "billing", "dur": "12.5", "start": "2026-12-16 10:00:01",
     "note": "x"},
    {"pid": "2", "state": "active", "app": "billing", "dur": "3", "start": "2026-12-16 10:05", "note": ""},
    {"pid": "3", "state": "idle in transaction", "app": "report", "dur": "", "start": "", "note": "y"},
    {"pid": "4", "state": "idle", "app": "report", "dur": "0.5", "start": "2026-12-16T09:00:00", "note": "z"},
]


@pytest.mark.parametrize("values,kind", [
    (["1", "2", "-3"], "INTEGER"), (["1", "2.5"], "REAL"), (["1e3", "2"], "REAL"), (["", "4"], "INTEGER"),
    (["2026-12-16 10:00:00", "2026-12-16T10:00"], "TIME"), (["2026-12-16 10:00:00.123+08"], "TIME"),
    (["a", "1"], "TEXT"), ([], "TEXT"), (["", ""], "TEXT"), (["0x1F"], "TEXT"),
])
def test_type_inference(values, kind):
    assert L.infer_type(values) == kind


@pytest.mark.parametrize("sql,cols,rows", [
    ("SELECT state, count(*) AS n FROM t GROUP BY state ORDER BY n DESC, state",
     ("state", "n"), (("idle in transaction", 2), ("active", 1), ("idle", 1))),
    ("SELECT pid FROM t WHERE dur > 1 ORDER BY pid", ("pid",), ((1,), (2,))),
    ("SELECT sum(dur) FROM t", ("sum(dur)",), ((16.0,),)),
    ("SELECT count(*) FROM t WHERE dur IS NULL", ("count(*)",), ((1,),)),
    ("SELECT app, max(start) FROM t GROUP BY app ORDER BY app",
     ("app", "max(start)"), (("billing", "2026-12-16 10:05:00"), ("report", "2026-12-16 09:00:00"))),
    ("SELECT pid FROM t WHERE start >= '2026-12-16 10:00' ORDER BY pid", ("pid",), ((1,), (2,))),
    ("SELECT pid FROM t WHERE note = '' ORDER BY pid", ("pid",), ((2,),)),
    ("SELECT pid FROM t WHERE app LIKE 'BILL%' ORDER BY pid", ("pid",), ((1,), (2,))),
    ("SELECT pid FROM t ORDER BY dur DESC LIMIT 1", ("pid",), ((1,),)),
    ("WITH x AS (SELECT * FROM t WHERE app = 'report') SELECT count(*) FROM x", ("count(*)",), ((2,),)),
    ("SELECT group_concat(pid, ',') FROM t WHERE state = 'idle in transaction'", ("group_concat(pid, ',')",),
     (("1,3",),)),
])
def test_queries(sql, cols, rows):
    r = L.run(COLS, ROWS, sql)
    assert r.columns == cols and r.rows == rows


@pytest.mark.parametrize("sql,hint", [
    ("ATTACH DATABASE ':memory:' AS x", "只能读表 t"), ("PRAGMA table_info(t)", "只能读表 t"),
    ("INSERT INTO t (pid) VALUES ('9')", "只能读表 t"), ("UPDATE t SET pid = 0", "只能读表 t"),
    ("DELETE FROM t", "只能读表 t"), ("DROP TABLE t", "只能读表 t"), ("CREATE TABLE u (a)", "只能读表 t"),
    ("SELECT * FROM sqlite_master", "只能读表 t"),
    ("SELECT now()", "now"), ("SELECT pid::int FROM t", "CAST"), ("SELECT * FROM pg_stat_activity", "表名固定为 t"),
    ("SELECT nosuch FROM t", "nosuch"), ("SELECT 1; SELECT 2", "一条语句"), ("", "为空"),
    ("WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT count(*) FROM c", "只能读表 t"),
])
def test_rejections_and_hints(sql, hint):
    with pytest.raises(L.LocalSqlError) as exc:
        L.run(COLS, ROWS, sql)
    assert hint in str(exc.value)


def test_load_extension_never_runs():
    """编译时带扩展加载的 SQLite 由授权回调拒绝;不带的直接没有这个函数 —— 两种都执行不了。"""
    with pytest.raises(L.LocalSqlError) as exc:
        L.run(COLS, ROWS, "SELECT load_extension('x')")
    assert "load_extension" in str(exc.value)


def test_text_of_values():
    assert [L.text_of(v) for v in (None, 3, 3.0, 2.5, "a", 1e20)] == ["", "3", "3", "2.5", "a", "1e+20"]


def _entry(columns="pid, state"):
    return cat.WlEntry(id="9", name="x", type="SQL", origin="site", runnable=True,
                       parsed=sqlparse.parse("SELECT %s FROM pg_stat_activity" % columns))


def test_shape_truncates_and_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))
    rows = [{"pid": str(i), "state": "active"} for i in range(120)]
    out = runflow.shape(runflow.RunPlan(_entry(), {}, "", max_rows=100, session="s1"), rows)
    assert out["raw_rows"] == 120 and out["truncated"] is True and out["row_count"] == 100
    assert len(out["rows"]) == 50 and out["saved_to"] and pathlib.Path(out["saved_to"]).is_file()
    assert any("已截断" in n for n in out["notes"])
    assert pathlib.Path(out["saved_to"]).read_text(encoding="utf-8").count("\n") == 101


def test_shape_local_sql_and_empty_result():
    out = runflow.shape(runflow.RunPlan(_entry(), {}, "SELECT count(*) AS n FROM t", max_rows=10), [])
    assert out["columns"] == ["n"] and out["rows"] == [["0"]] and out["raw_rows"] == 0


def test_precheck_local_sql_catches_bad_columns_before_request():
    with pytest.raises(L.LocalSqlError):
        runflow.precheck_local_sql(_entry(), "SELECT nosuch FROM t")
    runflow.precheck_local_sql(_entry(), "SELECT state, count(*) FROM t GROUP BY state")
    runflow.precheck_local_sql(_entry("*"), "SELECT anything FROM t")       # 列未知:不预检


def test_run_does_not_modify_input():
    rows = [dict(r) for r in ROWS]
    L.run(COLS, rows, "SELECT count(*) FROM t")
    assert rows == ROWS


# ---------------------------------------------------------------- 返回行数碰到行数上限

@pytest.fixture
def reports(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("origin", [cat.OURS, cat.SITE])
def test_capacity_scope_survives_local_reranking_without_limit_hit(origin):
    from common.wl import render

    entry = cat.WlEntry(id="7", name="env.top_tables", type="SQL", origin=origin, runnable=True,
                        parsed=sqlparse.parse("SELECT table_name, n_dead_tup FROM t LIMIT {{limit}}"))
    plan = runflow.RunPlan(entry, {"limit": "500"}, "SELECT * FROM t ORDER BY n_dead_tup DESC LIMIT 1")
    out = runflow.shape(plan, [{"table_name": "a", "n_dead_tup": "1"}, {"table_name": "b", "n_dead_tup": "8"}])
    assert out["raw_rows"] == 2 and not out["limit_hit"] and not out["truncated"]
    assert out["row_count"] == 1 and out["rows"][0][0] == "b"
    for text in ("".join(out["notes"]), render.run(out)):
        assert ("全库死元组排名" in text) == (origin == cat.OURS)
        if origin == cat.OURS:
            assert "按容量" in text and "统计估算" in text


def _capped(sql, origin="adhoc"):
    return cat.WlEntry(id="8", name="x", type="SQL", origin=origin, runnable=True, parsed=sqlparse.parse(sql))


@pytest.mark.parametrize("sql,origin,values,rows,want", [
    ("SELECT a FROM t LIMIT {{limit}}", "adhoc", {"limit": "200"}, 200,
     "返回 200 行，正好等于 limit，结果可能不全；需要全量时调大 limit（上限 1000）"),
    ("SELECT a FROM t LIMIT {{limit}}", "adhoc", {"limit": "1000"}, 1000, "已是上限 1000"),
    ("SELECT a FROM t LIMIT {{limit}}", "site", {"limit": "5"}, 5, "返回 5 行，正好等于 limit，结果可能不全；需要全量时调大 limit"),
    ("SELECT a FROM t LIMIT {{top}}", "site", {"top": "3"}, 3, "正好等于 top"),
    ("SELECT a FROM t LIMIT 50", "site", {}, 50, "正好等于条目登记的行数上限 50"),
    ("SELECT a FROM t", "site", {"limit": "7"}, 7, "正好等于 limit"),
])
def test_limit_hit_note(reports, sql, origin, values, rows, want):
    out = runflow.shape(runflow.RunPlan(_capped(sql, origin), values, "", max_rows=2000),
                        [{"a": str(i)} for i in range(rows)])
    assert out["limit_hit"] is True and any(want in n for n in out["notes"])


@pytest.mark.parametrize("sql,values,rows", [
    ("SELECT a FROM t LIMIT {{limit}}", {"limit": "200"}, 199), ("SELECT a FROM t LIMIT 50", {}, 0),
    ("SELECT a FROM t", {}, 10), ("SELECT a FROM t LIMIT {{limit}}", {"limit": "0"}, 0),
])
def test_no_limit_note_below_cap(reports, sql, values, rows):
    out = runflow.shape(runflow.RunPlan(_capped(sql), values, "", max_rows=2000), [{"a": "1"}] * rows)
    assert out["limit_hit"] is False and not any("正好等于" in n for n in out["notes"])


def test_limit_note_appears_in_markdown():
    from common.wl import render
    out = runflow.shape(runflow.RunPlan(_capped("SELECT a FROM t LIMIT {{limit}}"), {"limit": "2"}, "", max_rows=10),
                        [{"a": "1"}, {"a": "2"}])
    assert "返回 2 行，正好等于 limit，结果可能不全" in render.run(out)


def test_unwritable_reports_dir_does_not_fail_run(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(blocker))
    out = runflow.shape(runflow.RunPlan(_capped("SELECT a FROM t"), {}, "", max_rows=2000),
                        [{"a": str(i)} for i in range(80)])
    assert out["saved_to"] is None and len(out["rows"]) == 50 and any("没能写进文件" in n for n in out["notes"])


# ---------------------------------------------------------------- 库钟点

def test_clock_uses_db_offset_when_known(monkeypatch):
    import datetime as _dt
    from common import dbclock
    from common.wl import clock
    monkeypatch.setattr(dbclock, "offset_for", lambda instance=None: _dt.timedelta(hours=8))
    monkeypatch.setattr(dbclock, "utc_now", lambda: _dt.datetime(2026, 12, 17, 2, 0, 0))
    info = clock.db_now_info(object())
    assert info["now"] == "2026-12-17 10:00:00" and info["basis"] == "数据库时间"
    assert "不要用容器的 date" in clock.note(info) and "10:00:00" in clock.note(info)


def test_clock_falls_back_to_local_time(monkeypatch):
    from common import dbclock
    from common.wl import clock
    monkeypatch.setattr(dbclock, "offset_for", lambda instance=None: None)
    assert clock.now(None)[1] == "本机时间"

    def boom(instance=None):
        raise RuntimeError("档案坏了")
    monkeypatch.setattr(dbclock, "db_now", boom)
    assert clock.now(None)[1] == "本机时间"


def test_has_time_params():
    from common.wl import clock
    from common.wl.params import ParamSpec
    assert clock.has_time_params([ParamSpec("b", "DateTime")]) and clock.has_time_params([ParamSpec("t", "Timestamp")])
    assert not clock.has_time_params([ParamSpec("n", "Integer"), ParamSpec("s", "String")])


# ---------------------------------------------------------------- 本地 SQL 的当前时刻按库时刻

@pytest.mark.parametrize("sql,want", [
    ("SELECT julianday('now') FROM t", "julianday('2026-12-17 10:00:00')"),
    ("SELECT datetime('now','localtime') FROM t", "datetime('2026-12-17 10:00:00')"),
    ("SELECT datetime('NOW', 'utc') FROM t", "datetime('2026-12-17 10:00:00')"),
    ("SELECT CURRENT_TIMESTAMP, current_date, CURRENT_TIME FROM t", "'2026-12-17 10:00:00', '2026-12-17', '10:00:00'"),
])
def test_now_rewritten_to_db_time(sql, want):
    assert want in L.with_db_now(sql, "2026-12-17 10:00:00")
    assert L.with_db_now(sql, "") == sql


def test_duration_uses_db_now():
    rows = [{"pid": "1", "xact_start": "2026-12-17 09:00:00"}]
    r = L.run(["pid", "xact_start"], rows, "SELECT round((julianday('now') - julianday(xact_start)) * 24) AS h FROM t",
              now_text="2026-12-17 11:00:00")
    assert r.rows == ((2.0,),)


def test_shape_notes_db_now_for_local_sql(reports):
    plan = runflow.RunPlan(_capped("SELECT a, ts FROM t"), {}, "SELECT count(*) AS n FROM t WHERE ts < datetime('now')",
                           max_rows=10, now_text="2026-12-17 11:00:00")
    out = runflow.shape(plan, [{"a": "1", "ts": "2026-12-17 10:00:00"}, {"a": "2", "ts": "2026-12-17 12:00:00"}])
    assert out["rows"] == [["1"]] and any("库当前时刻 2026-12-17 11:00:00" in n for n in out["notes"])
