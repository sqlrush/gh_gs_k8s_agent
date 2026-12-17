"""L0 · 解析器(common/wl/sqlparse.py):我方登记的全部正文 + 本行样例逐条解析。

三层核对:
  1. 全部登记正文:结构认得出;占位参数与 YAML 声明逐一相同;每个数据来源都真的出现在正文里;
     输出列与另一份独立实现(common/grmp/stale.expected_columns,登录时认旧正文用)在它认得出时完全一致。
  2. 人工标注:挑出的条目与本行样例,数据来源 / 输出列 / 过滤列 / 参数逐项比对。
  3. 认不出的正文要识别出来(ok=False),关键词照样有,匹配退回关键词。
"""
import pathlib
import sys

import pytest
import yaml

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp import stale  # noqa: E402
from common.wl import sqlparse  # noqa: E402

REG = AGENT / "scripts" / "registry"
ENTRIES = sorted((p for p in REG.rglob("*.yaml") if p.relative_to(REG).parts[0] not in ("api", "adhoc")),
                 key=str)


def _load(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_registry_is_what_we_think():
    assert len(ENTRIES) >= 163


@pytest.mark.parametrize("path", ENTRIES, ids=lambda p: "%s.%s" % (p.parent.name, p.stem))
def test_every_registered_body_parses(path):
    data = _load(path)
    body = data["sql"]
    r = sqlparse.parse(body)
    assert r.ok, (data["name"], r.note)
    assert r.kind in ("select", "with", "explain", "show")
    declared = {p["key"] for p in data.get("params") or []}
    assert set(r.placeholders) == declared
    low = body.lower()
    for src in (r.sources if r.kind != "show" else ()):      # SHOW 的来源按 pg_settings 记
        assert src.split(".")[-1] in low, (data["name"], src)
    if r.kind in ("select", "with"):
        assert r.columns or r.star
        want = stale.expected_columns(data["name"])
        if want:
            assert [c.lower() for c in r.columns] == [c.lower() for c in want], data["name"]
    assert r.keywords


# ---------------------------------------------------------------- 人工标注

GOLD = {
    "health.bgwriter": (["pg_stat_bgwriter"], ["checkpoints_timed", "checkpoints_req"], [], []),
    "health.archive_mode": (["pg_settings"], ["setting"], ["name"], []),
    "health.conn_states": (["pg_stat_activity"], ["state", "cnt"], ["sessionid"], []),
    "lockwait.chain": (["pg_thread_wait_status"], ["sessionid", "block_sessionid"], ["block_sessionid", "sessionid"], []),
    "perf.wait_status": (["pg_thread_wait_status"],
                         ["thread_name", "wait_status", "wait_event", "db_name", "sessionid", "block_sessionid"],
                         ["wait_status"], ["limit"]),
    "memanalyze.gucs": (["pg_settings"], ["name", "setting"], ["name"], []),
    "procinfo.locate_schema": (["pg_namespace"], ["nspname", "usage"], ["nspname"], ["schema"]),
    "session.by_user": (["pg_stat_activity"], ["pid", "usename", "state", "application_name"], ["usename"],
                        ["username"]),
    "explain.session_by_pid": (["pg_stat_activity"], ["pid", "unique_sql_id", "query", "query_start", "state"], ["pid"],
                               ["pid"]),
    "sqltune.stats_freshness": (["pg_stat_user_tables"],
                                ["schemaname", "relname", "n_live_tup", "n_dead_tup", "last_analyze",
                                 "last_autoanalyze", "analyze_count", "autoanalyze_count"], ["relname"], ["names"]),
    "health.wal_slots": (["pg_replication_slots"],
                         ["slot_name", "slot_type", "database", "active", "restart_lsn", "current_lsn", "lag_bytes"],
                         [], []),
    "env.os_runtime": (["dbe_perf.os_runtime"], ["name", "value"], [], []),
    "health.prepared_xacts": (["pg_prepared_xacts"], ["cnt"], [], []),
    "memanalyze.instance": (["gs_total_memory_detail"], ["memorytype", "memorymbytes"], [], []),
    "sqltune.version": ([], ["version"], [], []),
    "vacuum.kernel_info": (["gs_get_kernel_info"], ["node_name", "module", "name", "value"], [], []),
    "perf.locks": (["pg_locks", "pg_class", "pg_stat_activity"],
                   ["locktype", "mode", "granted", "pid", "sessionid", "relname", "usename"], [], ["limit"]),
    "health.db_concurrency": (["pg_stat_database"], ["deadlocks", "xact_commit", "xact_rollback"], ["datname"], []),
    "health.stats_window": (["pg_stat_database"], ["stats_reset", "window_seconds"], ["datname"], []),
    "slowsql.slow_sql": (["dbe_perf.statement"],
                         ["unique_sql_id", "query", "calls", "avg_ms", "total_sec", "cpu_sec", "rows", "user_name"],
                         ["total_elapse_time", "n_calls", "last_updated"], ["threshold_ms", "begin_time", "limit"]),
}


@pytest.mark.parametrize("name", sorted(GOLD))
def test_annotated_entries(name):
    group, stem = name.split(".")
    r = sqlparse.parse(_load(REG / group / (stem + ".yaml"))["sql"])
    sources, columns, filters, params = GOLD[name]
    assert list(r.sources) == sources
    assert list(r.columns) == columns
    assert list(r.filters) == filters
    assert list(r.placeholders) == params


SITE = {
    "527": ("SELECT pid, usename, state, now() - query_start AS run_time, query FROM pg_stat_activity "
            "WHERE state <> 'idle' AND now() - query_start > interval '{{threshold_seconds}} seconds'",
            ["pg_stat_activity"], ["pid", "usename", "state", "run_time", "query"], ["state", "query_start"],
            {"threshold_seconds": ("query_start",)}),
    "56": ("SELECT datname, pg_encoding_to_char(encoding) AS encoding, datcollate, datctype, datconnlimit FROM pg_database",
           ["pg_database"], ["datname", "encoding", "datcollate", "datctype", "datconnlimit"], [], {}),
    "57": ("SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size FROM pg_database ORDER BY 2 DESC",
           ["pg_database"], ["datname", "size"], [], {}),
    "601": ("SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock "
            "FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'",
            ["pg_stat_database_conflicts"],
            ["datname", "confl_tablespace", "confl_lock", "confl_snapshot", "confl_bufferpin", "confl_deadlock"],
            ["datname"], {"db_name": ("datname",)}),
    "602": ("SELECT event, count(*) AS samples FROM gs_asp WHERE sample_time BETWEEN '{{begin_time}}' AND "
            "'{{end_time}}' GROUP BY event ORDER BY samples DESC",
            ["gs_asp"], ["event", "samples"], ["sample_time"],
            {"begin_time": ("sample_time",), "end_time": ("sample_time",)}),
    "603": ("SELECT * FROM pg_statio_user_tables", ["pg_statio_user_tables"], [], [], {}),
    "604": ("WITH w AS (SELECT sessionid, wait_status, wait_event FROM pg_thread_wait_status) "
            "SELECT a.pid, a.usename AS user_name, a.application_name app, w.wait_event, l.mode "
            "FROM pg_stat_activity a JOIN w ON w.sessionid = a.sessionid "
            "LEFT JOIN pg_locks l ON l.pid = a.pid WHERE a.state = 'active'",
            ["pg_thread_wait_status", "pg_stat_activity", "pg_locks"],
            ["pid", "user_name", "app", "wait_event", "mode"], ["state"], {}),
    "605": ("SELECT schemaname, funcname, calls, total_time, self_time FROM pg_stat_user_functions "
            "WHERE schemaname = '{{schema}}' ORDER BY total_time DESC",
            ["pg_stat_user_functions"], ["schemaname", "funcname", "calls", "total_time", "self_time"], ["schemaname"],
            {"schema": ("schemaname",)}),
}


@pytest.mark.parametrize("sid", sorted(SITE))
def test_site_samples(sid):
    body, sources, columns, filters, pf = SITE[sid]
    r = sqlparse.parse(body)
    assert r.ok and list(r.sources) == sources and list(r.columns) == columns
    assert list(r.filters) == filters and dict(r.param_filters) == pf
    assert r.star == (sid == "603")


def test_site_samples_shapes():
    assert sqlparse.parse(SITE["602"][0]).grouped and sqlparse.parse(SITE["602"][0]).aggregated
    assert sqlparse.parse(SITE["57"][0]).ordered and not sqlparse.parse(SITE["57"][0]).limited
    assert sqlparse.parse(SITE["604"][0]).joined and sqlparse.parse(SITE["604"][0]).nested


# ---------------------------------------------------------------- 认不出的要识别出来

UNPARSEABLE = [
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'ord",
    "SELECT a, (b + c FROM t",
    "这不是 SQL，查一下备库冲突",
    "WITH x AS SELECT 1",
    "UPDATE t SET a = 1",
    "",
    "   ;  ",
    "SELECT /* 没收尾的注释 FROM t",
    "DELETE FROM t WHERE id = 1",
    "VACUUM t",
]


@pytest.mark.parametrize("sql", UNPARSEABLE)
def test_unparseable_is_flagged(sql):
    r = sqlparse.parse(sql)
    assert not r.ok
    assert r.note


def test_unparseable_still_has_keywords():
    assert "conflicts" in sqlparse.parse(UNPARSEABLE[0]).keywords or "confl" in " ".join(
        sqlparse.parse(UNPARSEABLE[0]).keywords)
    assert sqlparse.parse("UPDATE pg_stat_activity SET x = 1").keywords


@pytest.mark.parametrize("sql,cols", [
    ("SELECT count(*) FROM t", ["count"]),
    ("SELECT a.b::text FROM t a", ["b"]),
    ("SELECT CAST(relname AS text) FROM pg_class", ["relname"]),
    ("SELECT CASE WHEN x THEN 1 END FROM t", ["case"]),
    ("SELECT CASE WHEN x THEN 1 END flag FROM t", ["flag"]),
    ('SELECT "Mixed" FROM t', ["Mixed"]),
    ("SELECT x AS \"Alias\" FROM t", ["Alias"]),
    ("SELECT 1 + 2 FROM t", ["?column?"]),
    ("SELECT round(x::numeric(10,2), 1) AS r FROM t", ["r"]),
    ("SELECT DISTINCT ON (a) a, b FROM t", ["a", "b"]),
    ("SELECT t.* FROM t", []),
    ("SELECT a FROM t UNION ALL SELECT b FROM u", ["a"]),
    ("SELECT extract(epoch from now() - x) AS age FROM t", ["age"]),
])
def test_output_column_naming(sql, cols):
    assert list(sqlparse.parse(sql).columns) == cols


@pytest.mark.parametrize("sql,sources", [
    ("SELECT 1 FROM a, b c, d AS e", ["a", "b", "d"]),
    ("SELECT 1 FROM pg_catalog.pg_class", ["pg_class"]),
    ("SELECT 1 FROM a JOIN b ON a.x = b.x LEFT JOIN c USING (y)", ["a", "b", "c"]),
    ("SELECT 1 FROM (SELECT x FROM inner_t) s", ["inner_t"]),
    ("SELECT substring(x FROM 1 FOR 2) FROM t", ["t"]),
    ("SELECT 1 FROM t WHERE a IS DISTINCT FROM b", ["t"]),
    ("WITH c AS (SELECT 1 FROM base) SELECT * FROM c", ["base"]),
    ("SELECT * FROM generate_series(1, 3) g", ["generate_series"]),
    ("SELECT 1 FROM ONLY t", ["t"]),
])
def test_source_extraction(sql, sources):
    assert list(sqlparse.parse(sql).sources) == sources


def test_explain_template_and_show():
    r = sqlparse.parse("EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}")
    assert r.kind == "explain" and r.explain_target == "sql"
    s = sqlparse.parse("SHOW max_connections")
    assert s.kind == "show" and s.columns == ("max_connections",)


def test_parse_does_not_modify_input():
    text = "SELECT a FROM t WHERE b = '{{x}}'"
    before = str(text)
    sqlparse.parse(text)
    sqlparse.normalize(text)
    assert text == before
