"""复核第 3 轮双版实库 SQL 语义回归测试(覆盖 openGauss 5.0.3 PG 兼容与 7.0.0-RC3 A/B 兼容)。"""
from __future__ import annotations

import os
import pathlib
import sys
from typing import Any, Dict, List, Optional

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

pytestmark = pytest.mark.live


def _connect(dbname: Optional[str] = None):
    dsn = os.environ.get("EVAL_LIVE_DSN", "").strip()
    if not dsn:
        pytest.skip("未设置 EVAL_LIVE_DSN,跳过实库回归")
    psycopg2 = pytest.importorskip("psycopg2")
    if dbname:
        parts = [p for p in dsn.split() if not p.startswith("dbname=")]
        dsn = " ".join([*parts, f"dbname={dbname}"])
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    return conn


def _render_yaml_sql(rel_path: str, params: Optional[Dict[str, Any]] = None) -> str:
    data = yaml.safe_load((_ROOT / "scripts" / "registry" / rel_path).read_text(encoding="utf-8"))
    sql = str(data["sql"])
    for k, v in (params or {}).items():
        sql = sql.replace("{{" + k + "}}", str(v))
    return sql


def _query_dicts(conn: Any, sql: str) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def test_live_r3_config_diff_real_yaml_handles_null_node():
    """直接执行 change/config_diff.yaml 正文，验证 snap_node_name 为 NULL 时 A/PG 兼容均无假变更。"""
    conn = _connect()
    try:
        raw_sql = _render_yaml_sql("change/config_diff.yaml", {"begin_snap": 1, "end_snap": 2})
        fixture = (
            "WITH mock_cfg(snapshot_id, snap_node_name, snap_name, snap_setting, snap_unit, snap_context) AS ("
            "VALUES "
            "(1, NULL::text, 'work_mem', '64MB'::text, 'kB'::text, 'user'::text),"
            "(2, NULL::text, 'work_mem', '64MB'::text, 'kB'::text, 'user'::text),"
            "(1, NULL::text, 'archive_command', NULL::text, ''::text, 'sighup'::text),"
            "(2, NULL::text, 'archive_command', '/bin/true'::text, ''::text, 'sighup'::text)"
            ") "
        )
        sql = fixture + raw_sql.replace("snapshot.snap_global_config_settings", "mock_cfg")
        rows = _query_dicts(conn, sql)
        assert [r["param_name"] for r in rows] == ["archive_command"], f"未变参数产生假变更或漏检: {rows}"
        absent_begin = raw_sql.replace("snapshot_id = 1", "snapshot_id = 99")
        assert _query_dicts(conn, fixture + absent_begin.replace("snapshot.snap_global_config_settings", "mock_cfg")) == []
    finally:
        conn.close()


def test_live_r3_sql_plan_drift_hyphen_digit_and_quoted_identifiers():
    """验证连字号带数字索引名如 \"orders-filter-2025\" 切换至 \"orders-filter-2026\" 不会漏检漂移。"""
    conn = _connect()
    try:
        sql = _render_yaml_sql("diag/sql_plan_drift.yaml", {
            "begin_time": "2026-01-01 00:00:00", "end_time": "2026-01-02 00:00:00", "limit": 20,
        })
        fixture = """fixture AS (
          SELECT sid AS unique_query_id, plan AS query_plan, elapsed AS db_time, 0 AS cpu_time,
                 0 AS lock_wait_time, timestamp '2026-01-01 12:00' AS start_time, 'select' AS query
          FROM (VALUES
            (201, 'Index Scan using "orders-filter-2025" on orders (cost=0.1..5 rows=1)', 1000),
            (201, 'Index Scan using "orders-filter-2026" on orders (cost=0.1..5 rows=1)', 600000),
            (202, 'Index Scan using "2025" on orders (cost=0.1..5 rows=1)', 1000),
            (202, 'Index Scan using "2026" on orders (cost=0.1..5 rows=1)', 600000),
            (203, 'Index Scan using "orders-filter-2025" on orders\n  Index Cond: (id = 2025)', 1000),
            (203, 'Index Scan using "orders-filter-2025" on orders\n  Index Cond: (id = 2026)', 600000),
            (204, 'Index Scan using "orders-by-key" on orders', 1000),
            (204, 'Index Scan using "orders_by-key" on orders', 600000),
            (205, 'Index Scan using idx on orders\n  Index Cond: (id = -6.4e+3)', 1000),
            (205, 'Index Scan using idx on orders\n  Index Cond: (id = 25.5e+2)', 600000)
          ) AS v(sid, plan, elapsed)
        )"""
        q = sql.replace("WITH samples AS", "WITH " + fixture + ", samples AS").replace(
            "dbe_perf.statement_history", "fixture")
        got = {r["unique_query_id"]: r["distinct_plans"] for r in _query_dicts(conn, q)}
        assert got == {201: 2, 202: 2, 203: 1, 204: 2, 205: 1}, f"计划归一化异常: {got}"
    finally:
        conn.close()


def test_live_r3_recent_ddl_package_and_b_compat():
    """验证 A 兼容库 Package 返回真实包名与 schema(非裸 OID/NULL)，且 B 兼容库执行无报错。"""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            compat = _query_dicts(conn, "SHOW sql_compatibility")[0]["sql_compatibility"].upper()
            cur.execute("DROP SCHEMA IF EXISTS r3_ddl_s CASCADE; CREATE SCHEMA r3_ddl_s;")
            if compat == "A":
                cur.execute("CREATE OR REPLACE PACKAGE r3_ddl_s.pkg_r3_t IS v INT; END pkg_r3_t;")
                cur.execute("CREATE OR REPLACE PACKAGE BODY r3_ddl_s.pkg_r3_t IS BEGIN v := 1; END pkg_r3_t;")
                rows = _query_dicts(conn, _render_yaml_sql("change/recent_ddl.yaml", {"hours": 1, "limit": 50}))
                pkg_rows = [r for r in rows if r["schema_name"] == "r3_ddl_s"]
                assert any(r["object_name"] == "pkg_r3_t" for r in pkg_rows), f"未解析出包名: {rows}"
                assert all(r["schema_name"] and not r["object_name"].isdigit() for r in pkg_rows)
            cur.execute("DROP SCHEMA IF EXISTS r3_ddl_s CASCADE;")
            cur.execute("DROP DATABASE IF EXISTS r3_bcompat_db;")
            cur.execute("CREATE DATABASE r3_bcompat_db DBCOMPATIBILITY 'B';")
        try:
            bconn = _connect("r3_bcompat_db")
        except Exception as exc:
            if "load extension dolphin" in str(exc):
                bconn = None
            else:
                raise
        if bconn is not None:
            try:
                ddl = _render_yaml_sql("change/recent_ddl.yaml", {"hours": 1, "limit": 100})
                assert _query_dicts(bconn, ddl) == []
                with bconn.cursor() as cur:
                    cur.execute("CREATE TABLE public.r4_user_table (n int)")
                assert any(row["object_name"] == "r4_user_table" for row in _query_dicts(bconn, ddl))
                assert isinstance(_query_dicts(bconn, _render_yaml_sql("env/top_tables.yaml", {"limit": 10})), list)
            finally:
                bconn.close()
        with conn.cursor() as cur:
            cur.execute("DROP DATABASE IF EXISTS r3_bcompat_db;")
    finally:
        conn.close()


def test_live_r3_top_tables_unvacuumed_partition_and_fingerprint_reloptions():
    """验证未 VACUUM 的大分区表不被粗筛截断，且修改表级 reloptions 会更新 env.fingerprint 的 guc_md5。"""
    conn = _connect()
    try:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS r3_part_s CASCADE; CREATE SCHEMA r3_part_s;")
            for i in range(55):
                cur.execute(f"CREATE TABLE r3_part_s.small_{i}(id int); INSERT INTO r3_part_s.small_{i} VALUES (1);")
                cur.execute(f"VACUUM r3_part_s.small_{i};")
            cur.execute(
                "CREATE TABLE r3_part_s.big_part(id int, pad text) PARTITION BY RANGE(id)"
                "(PARTITION p1 VALUES LESS THAN (5000), PARTITION p2 VALUES LESS THAN (MAXVALUE));"
            )
            cur.execute("INSERT INTO r3_part_s.big_part SELECT g, repeat('x', 400) FROM generate_series(1, 4000) g;")
        top = _query_dicts(conn, _render_yaml_sql("env/top_tables.yaml", {"limit": 5}))
        assert any(r["table_name"] == "big_part" for r in top), f"未 VACUUM 大分区表被漏掉: {top}"
        md5_before = _query_dicts(conn, _render_yaml_sql("env/fingerprint.yaml"))[0]["guc_md5"]
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE r3_part_s.big_part SET (autovacuum_vacuum_threshold = 43210);")
        md5_after = _query_dicts(conn, _render_yaml_sql("env/fingerprint.yaml"))[0]["guc_md5"]
        assert md5_before != md5_after, "修改表级 reloptions 后 guc_md5 未变化"
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS r3_part_s CASCADE;")
    finally:
        conn.close()


def test_live_r3_missing_samples_return_null_and_scheduled_jobs_clean():
    """验证 wdr_load_series 缺测返回 NULL 而非 0，且 scheduled_jobs 在 5.0.3/7.0.0 均正常返回。"""
    conn = _connect()
    try:
        jobs = _query_dicts(conn, _render_yaml_sql("env/scheduled_jobs.yaml", {"limit": 10}))
        assert isinstance(jobs, list)
        raw_wdr = _render_yaml_sql("env/wdr_load_series.yaml", {"begin_snap": 1, "end_snap": 2})
        mock_wdr = (
            "WITH mock_snap(snapshot_id, start_ts, end_ts) AS (VALUES (1, now() - interval '1 hour', now())), "
            "mock_it(snapshot_id, snap_stat_name, snap_value) AS (SELECT 99, 'DB_TIME'::text, 0::bigint WHERE false), "
            "mock_db(snapshot_id, snap_xact_commit, snap_xact_rollback, snap_blks_read, snap_blks_hit, snap_temp_bytes, snap_deadlocks) "
            "AS (SELECT 99, 0::bigint, 0::bigint, 0::bigint, 0::bigint, 0::bigint, 0::bigint WHERE false) "
        )
        q = (mock_wdr + raw_wdr
             .replace("snapshot.snapshot", "mock_snap")
             .replace("snapshot.snap_global_instance_time", "mock_it")
             .replace("snapshot.snap_summary_stat_database", "mock_db"))
        rows = _query_dicts(conn, q)
        assert len(rows) == 1 and rows[0]["db_time"] is None and rows[0]["xact_commit"] is None
    finally:
        conn.close()


def test_live_sql_baseline_requires_complete_windows_and_preserves_a_new_sql():
    from common.triage.sql_delta import analyze_sql_deltas

    q = _render_yaml_sql("diag/sql_baseline_compare.yaml", dict(cur_b=10, cur_e=12, base_b=1, base_e=3, limit=20))
    fixture = """input(snapshot_id, snap_node_name, snap_unique_sql_id, snap_user_name, snap_n_calls,
      snap_db_time, snap_cpu_time, snap_data_io_time, snap_query) AS (
        SELECT snapshot_id, NULL::text, 42, 'user'::text, calls, db_us, 0, 0, 'new sql'::text
        FROM (VALUES (1,0,0),(3,0,0),(10,0,0),(12,3,15000)) v(snapshot_id,calls,db_us))"""
    conn = _connect()
    try:
        sql = q.replace("WITH cur AS", "WITH " + fixture + ", cur AS").replace("snapshot.snap_summary_statement", "input")
        assert _query_dicts(conn, sql.replace("(10,0,0)", "(9,0,0)")) == []
        reset, = _query_dicts(conn, sql.replace("(1,0,0)", "(1,5,1000)"))
        assert reset["cur_db_ms"] == 15 and reset["base_calls"] is None and reset["delta_db_ms"] is None
        received = _query_dicts(conn, sql)
        assert len(received) == 1 and received[0]["base_avg_ms"] is None
        observed, = analyze_sql_deltas(received)
        assert observed.is_new_sql and observed.delta_db_ms == 15 and observed.base_avg_ms is None
        without_cpu = _query_dicts(conn, sql.replace("db_us, 0, 0, 'new sql'", "db_us, NULL::int, 0, 'new sql'"))
        assert without_cpu[0]["cur_cpu_ms"] is None and without_cpu[0]["cur_db_ms"] == 15
    finally:
        conn.close()


@pytest.mark.parametrize("baseline_key", [(73, "app", "a"), (42, "other", "a"), (42, "app", "b")])
def test_live_sql_baseline_requires_the_same_visible_statement_user_and_node(baseline_key):
    q = _render_yaml_sql("diag/sql_baseline_compare.yaml", dict(cur_b=10, cur_e=12, base_b=1, base_e=3, limit=20))
    sid, user, node = baseline_key
    source = f"""samples(snapshot_id, snap_node_name, snap_unique_sql_id, snap_user_name,
        snap_n_calls, snap_db_time, snap_cpu_time, snap_data_io_time, snap_query) AS (VALUES
        (10,'a'::text,42,'app'::text,5,8000,0,0,'orders'::text),(12,'a',42,'app',8,23000,0,0,'orders'),
        (1,'{node}',{sid},'{user}',7,9000,0,0,'other'),(3,'{node}',{sid},'{user}',7,9000,0,0,'other'))"""
    sql = q.replace("WITH cur AS", "WITH " + source + ", cur AS").replace("snapshot.snap_summary_statement", "samples")
    conn = _connect()
    try:
        row, = _query_dicts(conn, sql)
        assert (row["cur_calls"], row["cur_db_ms"], row["cur_avg_ms"]) == (3, 15, 5)
        assert all(row[key] is None for key in ("base_calls", "base_db_ms", "base_avg_ms", "delta_db_ms", "is_new_sql"))
    finally:
        conn.close()
