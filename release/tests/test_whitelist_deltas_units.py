"""增量文件 → 每份导完后各脚本的正文 md5 与参数(2026-11-19),给发版台推断白名单导到了哪一份。"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from release import whitelist as wl  # noqa: E402

_DELIVERY = _ROOT / "docs" / "delivery"


def test_each_delta_file_is_read_in_order_and_the_newest_bodies_match_the_full_set():
    deltas = wl.deltas_from_dir(_DELIVERY)
    assert [d["file"] for d in deltas] == sorted(p.name for p in _DELIVERY.glob("scripts-delta-*.sql"))
    full = wl.parse_dml((_DELIVERY / "scripts.sql").read_text(encoding="utf-8"))
    d1125 = next(d for d in deltas if d["file"] == "scripts-delta-20261125.sql")
    assert sorted(d1125["changed"]) == [
        "explain.relation_schemas", "health.partitions", "health.table_writes", "health.unused_index", "procinfo.locate_schema",
        "procinfo.proc_def", "proctune.column_stats", "proctune.indexes", "proctune.locate_schema", "proctune.proc_def",
        "proctune.tables", "sqlreview.indexes", "sqlreview.tables", "sqltune.column_stats", "sqltune.column_types",
        "sqltune.indexes", "sqltune.stats_freshness", "sqltune.tables", "topproc.top_procs", "vacuum.bloat_estimate",
        "vacuum.dead_tuples"]                                    # v1.5.2 增量 20261125:M 兼容业务库输出列收口
    assert list(d1125["added"]) == ["sqltune.plan_yaml"]
    d1201 = next(d for d in deltas if d["file"] == "scripts-delta-20261201.sql")
    # v1.5.5 增量 20261201:时段锁回看改读落表 gs_asp 的三条新脚本;复制槽保留位置无效时不算落后量;
    # 内存分析按会话拆上下文、SQL 排序 / 哈希统计两条新脚本,activity 多取 unique_sql_id
    assert sorted(d1201["added"]) == ["lockwait.hist_pairs", "lockwait.hist_sessions", "lockwait.hist_status",
                                      "memanalyze.session_ctx_top", "memanalyze.sql_sort_hash"]
    assert sorted(d1201["changed"]) == ["health.wal_slots", "memanalyze.activity"]
    for name, md5 in d1201["changed"].items():
        assert md5 == full[name].md5, "20261201 增量导完后的正文应与全量一致:%s" % name
    last = deltas[-1]
    # v1.6.0 增量 20261204:集中新增 20 条只读白名单(16 postgres + 4 appbusiness)，更新两条历史计划查询和三条 Top SQL 查询
    assert last["file"] == "scripts-delta-20261204.sql"
    assert len(last["added"]) == 20
    assert set(last["changed"]) == {
        "explain.plan_from_history", "topsql.snap_statement", "topsql.top_sql", "wdr.plan_in_window", "wdr.top_sql",
    }
    for name, md5 in {**last["added"], **last["changed"]}.items():
        assert md5 == full[name].md5, "最新一份增量新增的正文就是全量里的正文:%s" % name
    d1111 = next(d for d in deltas if d["file"] == "scripts-delta-20261111.sql")
    assert list(d1111["added"]) == ["login.current_db"] and len(d1111["changed"]) == 71
    assert d1111["params"]["sqltune.indexes"][0] == ["dbName", "String"], "改执行库的那份带参数定义"


def _d(file, added=None, changed=None, params=None):
    return {"file": file, "added": added or {}, "changed": changed or {}, "params": params or {}}


DELTAS = [_d("a.sql", added={"x.new": "m1"}), _d("b.sql", changed={"y.old": "m2"}),
          _d("c.sql", changed={"y.old": "m3"}, params={"y.old": [["dbName", "String"]]})]


def _reg(name, md5, params=()):
    return wl.Registered(name, md5, tuple(tuple(p) for p in params), True)


def test_suggest_rules():
    F = wl.Finding
    assert wl.suggest(DELTAS, [F("x.new", wl.MISSING)], [])[0] == ["a.sql", "b.sql", "c.sql"]
    assert wl.suggest(DELTAS, [F("y.old", wl.CONTENT)], [_reg("y.old", "m2")])[0] == ["c.sql"]
    files, why = wl.suggest(DELTAS, [F("y.old", wl.CONTENT)], [_reg("y.old", "zz")])
    assert files is None and "y.old" in why
    assert wl.suggest(DELTAS, [F("z.base", wl.MISSING)], [])[0] is None, "不是任何一份增量新增的"
    assert wl.suggest(DELTAS, [F("y.old", wl.DUPLICATE)], [])[0] == [], "重名 / 未生效不是导增量能解决的"
    assert wl.suggest([], [F("x.new", wl.MISSING)], [])[0] is None, "旧包里没有增量数据:推断不出"
