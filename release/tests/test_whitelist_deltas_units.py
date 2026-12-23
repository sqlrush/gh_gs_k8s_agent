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
    d1204 = next(d for d in deltas if d["file"] == "scripts-delta-20261204.sql")
    # v1.6.0 增量 20261204:集中新增 20 条只读白名单(16 postgres + 4 appbusiness)，更新两条历史计划查询和三条 Top SQL 查询
    assert len(d1204["added"]) == 20
    assert set(d1204["changed"]) == {
        "explain.plan_from_history", "topsql.snap_statement", "topsql.top_sql", "wdr.plan_in_window", "wdr.top_sql",
    }
    later = {"env.app_connections", "env.top_tables"}            # 20261204 新增、20261208 又改过正文
    for name, md5 in {**d1204["added"], **d1204["changed"]}.items():
        if name not in later:
            assert md5 == full[name].md5, "20261204 增量导完后的正文应与全量一致:%s" % name
    for name in later:
        assert d1204["added"][name] != full[name].md5, "%s 在 20261208 里更新过正文" % name
    d1208 = next(d for d in deltas if d["file"] == "scripts-delta-20261208.sql")
    # v1.6.1 增量 20261208:新增 4 条(库级 / 用户级参数覆盖、按分钟按应用的活跃会话、备库侧接收与回放、冻结水位下钻到表);
    # 更新 3 条只改正文(env.top_tables 候选集并入按实际总大小取的一批;env.app_connections、health.replication 只加列)
    assert set(d1208["added"]) == {
        "config.db_role_settings", "diag.asp_app_series", "health.standby_replay", "vacuum.table_freeze_age",
    }
    assert set(d1208["changed"]) == later | {"health.replication"}
    assert set(d1208["params"]) == set(d1208["added"]), "更新的 3 条只改正文,不写执行库与参数定义"
    assert d1208["params"]["vacuum.table_freeze_age"][0] == ["dbName", "String"], "业务库脚本带路由参数 dbName"
    for name, md5 in {**d1208["added"], **d1208["changed"]}.items():
        assert md5 == full[name].md5, "20261208 增量导完后的正文应与全量一致:%s" % name
    d1211 = next(d for d in deltas if d["file"] == "scripts-delta-20261211.sql")
    # v1.7.0 增量 20261211:新增 4 条(都在 postgres:按分钟按等待事件 / 按语句的活跃会话、按分钟的语句历史、归档进度),不改旧脚本
    assert set(d1211["added"]) == {
        "diag.asp_sql_series", "diag.asp_wait_series", "diag.stmt_hist_series", "health.archive_status",
    }
    assert not d1211["changed"]
    d1216, last = deltas[-2:]
    # v1.7.1 增量 20261216:新增 20 条宽口径只读条目 adhoc.*(可选导入),不改旧脚本
    assert d1216["file"] == "scripts-delta-20261216.sql"
    assert len(d1216["added"]) == 20 and all(n.startswith("adhoc.") for n in d1216["added"])
    assert not d1216["changed"]
    assert last["file"] == "scripts-delta-20261222.sql"
    assert set(last["added"]) == {"health.hist_long_xact"} and not last["changed"]
    for name, md5 in {**d1211["added"], **d1216["added"], **last["added"]}.items():
        assert md5 == full[name].md5, "增量导完后的正文就是全量里的正文:%s" % name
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
