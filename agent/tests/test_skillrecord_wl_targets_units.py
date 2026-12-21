"""白名单读数的对象(v1.7.3):单行结果没有名称列时,对象取条目的查询目标,不拿布尔列、数值列充当。

曾把「last_value=118003, is_called=t, max_id=120500, gap=2497」这一行的对象记成 is_called=t,
证据门随后报「根因对象与所引读数对象不符」。现在:
  · 布尔取值(t / f / true / false)不当对象列,只进整行;
  · 行里没有名称列时,对象依次取:调用参数里的业务对象(「模式.对象」取值,或序列名、表名这类参数,有模式参数时补全)
    → run 输出 entry.sources 里的业务表 / 序列 / 视图 → entry.sources 里的系统视图(兜底);都没有才记「实例」;
    库名路由、limit、应用名、账号这类参数不算对象;
  · 有名称列的行照旧按名称列记对象。
"""
from common.skillrecord import whitelist as wlrec

_BASE = {"params": {}, "exec_db": "postgres", "raw_rows": 1, "truncated": False, "local_sql": None,
         "row_count": 1, "saved_to": None, "fetched_at": "2026-12-20 20:39:24"}


def _run(columns, rows, *, sources=None, params=None):
    entry = {"id": "8021", "name": "ext.probe_x", "origin": "ours"}
    if sources is not None:
        entry["sources"] = sources
    return {**_BASE, "entry": entry, "params": params or {}, "columns": columns, "rows": rows}


COLS = ["last_value", "is_called", "increment_by", "max_id", "gap"]
ROW = ["118003", "t", "1", "120500", "2497"]


def _readings(payload):
    return [it for it in wlrec.convert(payload) if it["metric"] != wlrec.OVERVIEW]


def test_flag_column_is_never_the_object():
    keys, nums = wlrec._split(COLS, dict(zip(COLS, ROW)))
    assert keys == [] and nums == ["last_value", "increment_by", "max_id", "gap"]
    assert wlrec._is_flag("t") and wlrec._is_flag("FALSE") and not wlrec._is_flag("active")


def test_no_name_column_uses_the_entry_query_targets():
    items = _readings(_run(COLS, [ROW], sources=["s.seq_a", "s.t_a"]))
    assert items and all(it["objects"] == ["s.seq_a", "s.t_a"] for it in items)
    first = items[0]
    assert "s.seq_a、s.t_a 的 last_value = 118003" in first["summary"]
    assert "is_called=t" in first["summary"], "布尔列仍在整行里"
    assert not any("is_called=t 的" in it["summary"] for it in items)


def test_business_object_in_params_comes_before_sources():
    by_param = _readings(_run(COLS, [ROW], sources=["pg_sequence_last_value", "s.t_a"],
                              params={"seq": "s.seq_a", "limit": "1", "dbName": "orders"}))
    assert all(it["objects"] == ["s.seq_a"] for it in by_param)
    named = _readings(_run(COLS, [ROW], params={"schema": "s", "seq_name": "seq_a", "app_name": "svc"}))
    assert all(it["objects"] == ["s.seq_a"] for it in named)


def test_system_view_source_is_only_the_last_fallback():
    mixed = _readings(_run(COLS, [ROW], sources=["pg_sequence_last_value", "s.t_a"]))
    assert all(it["objects"] == ["s.t_a"] for it in mixed)
    system = _readings(_run(COLS, [ROW], sources=["pg_catalog.pg_sequences"]))
    assert all(it["objects"] == ["pg_catalog.pg_sequences"] for it in system)


def test_without_targets_falls_back_to_instance():
    bare = _readings(_run(COLS, [ROW], params={"limit": "1", "dbName": "orders", "flag": "t"}))
    assert all(it["objects"] == ["实例"] for it in bare)
    assert not any("is_called=t 的" in it["summary"] for it in bare)


def test_rows_with_a_name_column_keep_it_as_the_object():
    cols = ["index_name", "usable", "valid"]
    items = _readings(_run(cols, [["ix_a", "f", "t"]], sources=["pg_index"]))
    assert len(items) == 1 and items[0]["objects"] == ["index_name=ix_a", "ix_a"]   # v1.7.3 rc9 起名称列的值也作对象
    assert "usable=f" in items[0]["summary"]
