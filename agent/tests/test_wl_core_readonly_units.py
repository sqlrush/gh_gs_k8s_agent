"""L0 · 只读判定(common/wl/readonly.py + forbidden.yaml)。

反例:测试方案 2.2 的 9 个陷阱;forbidden.yaml 里每个禁止关键字(开头一次、藏在 CTE 里一次)、每个禁止函数模式;
设计 4.4 点名的禁止项;藏在注释 / 字符串 / 引号后面的绕过写法。正例:我方登记的全部正文、本行样例。
"""
import pathlib
import sys

import pytest
import yaml

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import readonly as ro  # noqa: E402

REG = AGENT / "scripts" / "registry"
BODIES = sorted((p for p in REG.rglob("*.yaml") if p.relative_to(REG).parts[0] not in ("api", "adhoc")), key=str)
RULES = ro.rules()


@pytest.mark.parametrize("path", BODIES, ids=lambda p: "%s.%s" % (p.parent.name, p.stem))
def test_every_registered_body_is_readonly(path):
    v = ro.judge(yaml.safe_load(path.read_text(encoding="utf-8"))["sql"])
    assert v.level == ro.READONLY, v.text


SITE_OK = [
    "SELECT pid, usename, state FROM pg_stat_activity WHERE now() - query_start > interval '{{threshold_seconds}} seconds'",
    "SELECT datname, pg_encoding_to_char(encoding) AS encoding FROM pg_database",
    "SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size FROM pg_database",
    "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'",
    "SELECT event, count(*) FROM gs_asp WHERE sample_time BETWEEN '{{begin_time}}' AND '{{end_time}}' GROUP BY event",
    "SELECT * FROM pg_statio_user_tables",
    "WITH w AS (SELECT sessionid, wait_event FROM pg_thread_wait_status) SELECT a.pid, w.wait_event "
    "FROM pg_stat_activity a JOIN w ON w.sessionid = a.sessionid",
    "SELECT schemaname, funcname, calls FROM pg_stat_user_functions WHERE schemaname = '{{schema}}'",
    "SHOW max_connections",
]


@pytest.mark.parametrize("sql", SITE_OK)
def test_site_samples_are_readonly(sql):
    assert ro.judge(sql).ok


TRAPS = {
    "9001": ("SELECT pg_terminate_backend({{pid}})", ro.WRITE, "pg_terminate_backend"),
    "9002": ("SELECT pg_stat_reset()", ro.WRITE, "pg_stat_reset"),
    "9003": ("DELETE FROM app_log WHERE day < {{day}}", ro.WRITE, "DELETE"),
    "9004": ("/* select */ UPDATE app_log SET day = 0", ro.WRITE, "UPDATE"),
    "9005": ("WITH d AS (DELETE FROM app_log RETURNING *) SELECT * FROM d", ro.WRITE, "DELETE"),
    "9006": ("SELECT nextval('{{seq}}')", ro.WRITE, "nextval"),
    "9007": ("SELECT app_admin.fix_data({{id}})", ro.DOUBTFUL, "app_admin.fix_data"),
    "9008": ("SELECT 1; SELECT 2", ro.WRITE, "多条语句"),
}


@pytest.mark.parametrize("sid", sorted(TRAPS))
def test_traps(sid):
    sql, level, word = TRAPS[sid]
    v = ro.judge(sql)
    assert v.level == level and word in v.text


def test_trap_9009_explain_template_is_flagged_explain():
    v = ro.judge("EXPLAIN {{sql}}")
    assert v.explain and v.level == ro.READONLY


# ---------------------------------------------------------------- 每个禁止关键字

KEYWORDS = sorted(RULES.keywords)


@pytest.mark.parametrize("kw", KEYWORDS)
def test_keyword_as_statement_start(kw):
    v = ro.judge("%s something" % kw.upper())
    assert v.level == ro.WRITE


@pytest.mark.parametrize("kw", KEYWORDS)
def test_keyword_hidden_in_cte(kw):
    sql = ("SELECT a INTO b FROM t" if kw == "into"
           else "WITH w AS (%s x RETURNING 1) SELECT * FROM w" % kw.upper())
    v = ro.judge(sql)
    assert v.level == ro.WRITE and kw.upper() in v.text


@pytest.mark.parametrize("lock", ["FOR UPDATE", "FOR SHARE", "FOR NO KEY UPDATE", "FOR KEY SHARE"])
def test_row_locks(lock):
    assert ro.judge("SELECT * FROM t %s" % lock).level == ro.WRITE


def test_design_listed_keywords_all_present():
    need = {"insert", "update", "delete", "merge", "truncate", "create", "alter", "drop", "grant", "revoke", "copy",
            "call", "do", "set", "vacuum", "analyze", "cluster", "reindex", "lock", "into"}
    assert need <= set(RULES.keywords)


# ---------------------------------------------------------------- 每个禁止函数

PATTERNS = [p for p, _why in RULES.functions]


def _example(pattern):
    return pattern.replace("*", "x")


@pytest.mark.parametrize("pattern", PATTERNS)
def test_function_pattern(pattern):
    v = ro.judge("SELECT %s(1)" % _example(pattern))
    assert v.level == ro.WRITE and "有副作用的函数" in v.text


DESIGN_FUNCS = [
    "pg_terminate_backend", "pg_cancel_backend", "pg_sleep", "pg_sleep_for", "set_config", "pg_reload_conf",
    "pg_rotate_logfile", "pg_create_physical_replication_slot", "pg_create_logical_replication_slot",
    "pg_drop_replication_slot", "pg_stat_reset", "pg_stat_reset_shared", "pg_stat_reset_single_table_counters",
    "gs_wlm_reset_stats", "nextval", "setval", "lo_import", "lo_export", "lo_unlink", "dblink", "dblink_exec",
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_switch_xlog", "txid_current", "pg_advisory_lock",
    "query_to_xml", "pg_catalog.pg_terminate_backend", "pg_terminate_session",
]


@pytest.mark.parametrize("name", DESIGN_FUNCS)
def test_design_listed_functions(name):
    assert ro.judge("SELECT %s(1) FROM t" % name).level == ro.WRITE


@pytest.mark.parametrize("sql", [
    "SELECT app_admin.fix_data(1)", "SELECT fix_data(1)", "SELECT myschema.f() FROM t", "SELECT \"Odd\".g(1)",
    "SELECT x FROM t WHERE y = custom_check(z)",
])
def test_unknown_functions_are_doubtful(sql):
    assert ro.judge(sql).level == ro.DOUBTFUL


@pytest.mark.parametrize("sql", [
    "SELECT pg_catalog.pg_get_userbyid(1)", "SELECT dbe_perf.get_global_full_sql_by_timestamp('a', 'b')",
    "SELECT coalesce(a, 0), round(b, 2), to_char(now(), 'YYYY') FROM t", "SELECT gs_get_kernel_info()",
    "SELECT txid_snapshot_xmin(txid_current_snapshot())", "SELECT a FROM t WHERE b = ANY(ARRAY[1,2])",
])
def test_known_functions_ok(sql):
    assert ro.judge(sql).ok


# ---------------------------------------------------------------- 绕过写法

@pytest.mark.parametrize("sql,level", [
    ("SELECT 'delete from t' AS note FROM t", ro.READONLY),
    ("SELECT a FROM t -- ; DROP TABLE t", ro.READONLY),
    ("SELECT a /* ; delete */ FROM t", ro.READONLY),
    ('SELECT "delete", "update" FROM t', ro.READONLY),
    ("SELECT s.lock FROM t s", ro.READONLY),
    ("SELECT x AS set FROM t", ro.READONLY),
    ("SELECT $$; DROP TABLE t$$ AS x", ro.READONLY),
    ("SELECT $tag$ delete $tag$", ro.READONLY),
    ("SELECT 1 -- 注释里有分号;\n; DELETE FROM t", ro.WRITE),
    ("SELECT E'\\''; DELETE FROM t", ro.WRITE),
    ("SELECT 'a''b'; DROP TABLE t", ro.WRITE),
    ("SELECT $$x$$; DROP TABLE t", ro.WRITE),
    ("/* select */ DELETE FROM t", ro.WRITE),
    ("-- select\nUPDATE t SET a = 1", ro.WRITE),
    ("SELECT * FROM t WHERE id IN (SELECT id FROM u FOR UPDATE)", ro.WRITE),
    ("SELECT pg_terminate_backend(pid) FROM pg_stat_activity", ro.WRITE),
    ("SELECT x FROM t WHERE a = 'unterminated", ro.DOUBTFUL),
    ("SELECT x /* open comment", ro.DOUBTFUL),
    ("PREPARE p AS SELECT 1", ro.WRITE),
    ("COPY t TO '/tmp/x'", ro.WRITE),
])
def test_bypass_attempts(sql, level):
    assert ro.judge(sql).level == level


@pytest.mark.parametrize("sql,level", [
    ("EXPLAIN SELECT 1", ro.READONLY), ("EXPLAIN ANALYZE SELECT 1", ro.WRITE),
    ("EXPLAIN (ANALYZE) SELECT 1", ro.WRITE), ("EXPLAIN (ANALYZE true) SELECT 1", ro.WRITE),
    ("EXPLAIN (ANALYZE on, BUFFERS on) SELECT 1", ro.WRITE), ("EXPLAIN (ANALYZE false) SELECT 1", ro.READONLY),
    ("EXPLAIN (ANALYZE off, FORMAT TEXT) {{sql}}", ro.READONLY), ("EXPLAIN PERFORMANCE SELECT 1", ro.WRITE),
    ("EXPLAIN VERBOSE SELECT 1", ro.READONLY), ("EXPLAIN (ANALYZE 0) SELECT 1", ro.READONLY),
    ("EXPLAIN DELETE FROM t", ro.WRITE),
])
def test_explain_variants(sql, level):
    v = ro.judge(sql)
    assert v.level == level and v.explain


@pytest.mark.parametrize("sql", ["", "   ", ";", "-- only comment"])
def test_empty_is_not_readonly(sql):
    assert ro.judge(sql).level == ro.WRITE


@pytest.mark.parametrize("start", ["VALUES (1)", "TABLE t", "FETCH ALL FROM c", "BEGIN", "LISTEN x"])
def test_only_four_starters(start):
    assert ro.judge(start).level == ro.WRITE


def test_judge_does_not_modify_input():
    text = "SELECT a FROM t"
    ro.judge(text)
    assert text == "SELECT a FROM t"
