"""独立评审一双版实库 SQL 语义回归测试(对应评审报告第 7 节测试 #8,标记 @pytest.mark.live)。

用法(连接任意 openGauss 5.0.3 或 7.0.0 实库):
  EVAL_LIVE_DSN="host=127.0.0.1 port=5432 dbname=postgres user=gaussdb password=..." \\
    pytest -m live agent/tests/test_review1_live_sql_regression.py
"""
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


def _connect():
    dsn = os.environ.get("EVAL_LIVE_DSN", "").strip()
    if not dsn:
        pytest.skip("未设置 EVAL_LIVE_DSN,跳过实库回归")
    psycopg2 = pytest.importorskip("psycopg2")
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


def test_live_r1_08_fingerprint_stable_across_session_override_and_version_probe():
    """验证 env.fingerprint 不受 session 级参数污染且 md5 非空,env.version_probe 返回当前库排序规则(S5/M5)。"""
    conn = _connect()
    try:
        sql_fp = _render_yaml_sql("env/fingerprint.yaml")
        r1 = _query_dicts(conn, sql_fp)
        assert len(r1) == 1 and r1[0]["guc_md5"] and len(str(r1[0]["guc_md5"])) == 32
        with conn.cursor() as cur:
            cur.execute("SET application_name = 'r1_live_noise_session'")
            cur.execute("SET work_mem = '12MB'")
        r2 = _query_dicts(conn, sql_fp)
        assert r2[0]["guc_md5"] == r1[0]["guc_md5"], "会话级 SET 不得污染实例级 guc_md5"

        rows_vp = _query_dicts(conn, _render_yaml_sql("env/version_probe.yaml"))
        feats = {r["item"]: r["val"] for r in rows_vp}
        assert "timezone" in feats and "db_now" in feats
        assert any(k.startswith("db_collate:") for k in feats)
    finally:
        conn.close()


def plan_drift_regression_sql():
    sql = _render_yaml_sql("diag/sql_plan_drift.yaml", {
        "begin_time": "2026-01-01 00:00:00", "end_time": "2026-01-02 00:00:00", "limit": 20,
    })
    # 耗时变化使全部对照组可见，直接检验交付 SQL 产生的计划数。
    fixture = """fixture AS (
      SELECT sid AS unique_query_id, plan AS query_plan, elapsed AS db_time, 0 AS cpu_time,
             0 AS lock_wait_time, timestamp '2026-01-01 12:00' AS start_time, 'select' AS query
      FROM (VALUES
        (101, $p$Index Scan using idx_1 on orders (cost=0.1..3 rows=1) (actual time=1..2 rows=1 loops=1)
  Filter: ((code = 'ORD_ALPHA') AND (id = 1001))$p$, 1000),
        (101, $p$Index Scan using idx_1 on orders (cost=0.7..6 rows=2) (actual time=3..4 rows=2 loops=1)
  Filter: ((code = 'O''RD(BETA)') AND (id = 99999))$p$, 600000),
        (102, 'Index Scan using idx_1 on orders', 1000), (102, 'Seq Scan on orders', 600000),
        (103, 'Index Scan using idx_1 on orders', 1000), (103, 'Index Scan using idx_2 on orders', 600000),
        (104, NULL, 1000), (104, '   ', 600000),
        (105, $p$Index Scan using idx_a on orders  (cost=0.15..8.17 rows=1 width=64) (actual time=0.02..0.03 rows=1 loops=1)
  Index Cond: (id = 1001)$p$, 1000),
        (105, $p$Index Scan using idx_a on orders  (cost=0.25..12.40 rows=5 width=64) (actual time=0.10..0.15 rows=5 loops=1)
  Index Cond: (id = 99999)$p$, 600000)
      ) AS v(sid, plan, elapsed)
    )"""
    return sql.replace("WITH samples AS", "WITH " + fixture + ", samples AS").replace(
        "dbe_perf.statement_history", "fixture")


def test_live_r1_08_sql_plan_drift_normalizes_cost_and_constants():
    conn = _connect()
    try:
        rows = _query_dicts(conn, plan_drift_regression_sql())
        assert {row["unique_query_id"]: row["distinct_plans"] for row in rows} == {
            101: 1, 102: 2, 103: 2, 104: 0, 105: 1,
        }
    finally:
        conn.close()


def test_live_r1_08_config_diff_is_distinct_from_handles_null_and_empty():
    """验证 IS DISTINCT FROM 在 PG/A 兼容模式下均不漏判 NULL 与空串差异(S3)。"""
    conn = _connect()
    try:
        q = """
        WITH b(param_name, setting) AS (VALUES ('p1', NULL::text), ('p2', ''::text), ('p3', 'same')),
             e(param_name, setting) AS (VALUES ('p1', 'bar'::text), ('p2', 'foo'::text), ('p3', 'same'))
        SELECT COALESCE(e.param_name, b.param_name) AS param_name, b.setting AS old_val, e.setting AS new_val
        FROM b FULL OUTER JOIN e ON b.param_name = e.param_name
        WHERE b.setting IS DISTINCT FROM e.setting
        ORDER BY 1
        """
        rows = _query_dicts(conn, q)
        names = [r["param_name"] for r in rows]
        assert names == ["p1", "p2"], f"预期捕获 p1/p2 差异，实际: {rows}"
    finally:
        conn.close()


def test_live_r1_08_all_modified_readonly_scripts_execute_cleanly():
    """在实库执行全部修改后的非 WDR 只读白名单 SQL,确认语法、列别名与无报错(S1/S4/M1/M2/L1)。"""
    conn = _connect()
    try:
        scripts = [
            ("diag/xact_rollback_risk.yaml", {"pid": 1}),
            ("env/obs_coverage.yaml", {}),
            ("env/top_tables.yaml", {"limit": 10}),
            ("env/scheduled_jobs.yaml", {"limit": 20}),
            ("change/recent_ddl.yaml", {"hours": 24, "limit": 20}),
            ("diag/table_impact.yaml", {"names": "pg_class,pg_index"}),
            ("emergency/snapshot_capture.yaml", {"limit": 10}),
        ]
        for rel, params in scripts:
            sql = _render_yaml_sql(rel, params)
            rows = _query_dicts(conn, sql)
            assert isinstance(rows, list), f"{rel} 执行异常"
    finally:
        conn.close()
