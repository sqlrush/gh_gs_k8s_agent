"""L0 · 指纹与出口检查。

指纹(common/wl/sqlparse.fingerprint):常量、空白、大小写、注释、{{x}} 的差异不影响;结构不同的指纹不同。
出口检查(common/wl/echo.py):回答里出现白名单正文连续 40 字以上即拦截;申请区块里的新 SQL 放行。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import echo, sqlparse  # noqa: E402

BASE = "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10"

SAME = [
    "select datname, confl_lock from pg_stat_database_conflicts where datname = 'orders' limit 10",
    "SELECT  datname,\n  confl_lock\nFROM pg_stat_database_conflicts\nWHERE datname='orders'\nLIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'billing' LIMIT 500",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}' LIMIT {{limit}}",
    "SELECT datname, confl_lock /* 备库冲突 */ FROM pg_stat_database_conflicts -- x\n WHERE datname = 'a' LIMIT 1",
    BASE + ";",
    BASE + " ;  ",
    "SELECT DATNAME, CONFL_LOCK FROM PG_STAT_DATABASE_CONFLICTS WHERE DATNAME = E'o\\'x' LIMIT 3",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = $$orders$$ LIMIT 1",
    "SELECT datname,confl_lock FROM pg_stat_database_conflicts WHERE datname='{{x}}' LIMIT 2.5",
    "\n\tSELECT datname , confl_lock FROM pg_stat_database_conflicts WHERE datname = 'x' LIMIT 0",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = '' LIMIT 1e3",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'it''s' LIMIT 7",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = $tag$x$tag$ LIMIT 7",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = '{{a}}' LIMIT {{b}};",
    "/* 开头注释 */ SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'q' LIMIT 1",
]

DIFFERENT = [
    "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10",
    "SELECT datname FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database WHERE datname = 'orders' LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname <> 'orders' LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders'",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts LIMIT 10",
    "SELECT confl_lock, datname FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' ORDER BY 1 LIMIT 10",
    "SELECT DISTINCT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10",
    'SELECT "Datname", confl_lock FROM pg_stat_database_conflicts WHERE datname = \'orders\' LIMIT 10',
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' OR 1 = 1 LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10 OFFSET 5",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10; SELECT 1",
    "SELECT datname, confl_lock FROM pg_catalog.pg_stat_database_conflicts WHERE datname = 'orders' LIMIT 10",
    "SELECT datname, confl_lock FROM pg_stat_database_conflicts d WHERE datname = 'orders' LIMIT 10",
]


@pytest.mark.parametrize("sql", SAME)
def test_same_fingerprint(sql):
    assert sqlparse.fingerprint(sql) == sqlparse.fingerprint(BASE)


@pytest.mark.parametrize("sql", DIFFERENT)
def test_different_fingerprint(sql):
    assert sqlparse.fingerprint(sql) != sqlparse.fingerprint(BASE)


def test_normalized_text_shape():
    assert sqlparse.normalize(BASE) == ("select datname , confl_lock from pg_stat_database_conflicts "
                                        "where datname = ? limit ?")
    assert len(sqlparse.fingerprint(BASE)) == 64


def test_placeholder_inside_and_outside_quotes_differ_only_by_quotes():
    assert sqlparse.fingerprint("SELECT a FROM t WHERE b = '{{x}}'") == sqlparse.fingerprint(
        "SELECT a FROM t WHERE b = 'v'")
    assert sqlparse.fingerprint("SELECT a FROM t WHERE b = {{x}}") == sqlparse.fingerprint(
        "SELECT a FROM t WHERE b = 5")


# ---------------------------------------------------------------- 出口检查

BODIES = {
    "health.slow#1": ("SELECT unique_sql_id::text, LEFT(REGEXP_REPLACE(query, '\\s+', ' ', 'g'), 180) AS query, "
                      "n_calls AS calls FROM dbe_perf.statement WHERE n_calls > 0 ORDER BY total_elapse_time DESC "
                      "LIMIT {{limit}};"),
    "601#601": ("SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock "
                "FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}';"),
}


@pytest.mark.parametrize("answer", [
    "核对用的语句是 SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin FROM x",
    "```sql\nselect   DATNAME, confl_tablespace,\n confl_lock,   confl_snapshot, confl_bufferpin, confl_deadlock\n```",
    "脚本：n_calls AS calls FROM dbe_perf.statement WHERE n_calls > 0 ORDER BY total_elapse_time DESC",
    "/* 注释 */ SELECT datname, confl_tablespace, -- 换行\n confl_lock, confl_snapshot, confl_bufferpin FROM t",
    "where datname = '{{db_name}}' 前面是 FROM pg_stat_database_conflicts WHERE datname = 'db_name';",
    "LEFT(REGEXP_REPLACE(query, '\\s+', ' ', 'g'), 180) AS query, n_calls AS calls",
    "引用：confl_snapshot, confl_bufferpin, confl_deadlock FROM pg_stat_database_conflicts",
])
def test_echo_detected(answer):
    assert echo.leaks(answer, BODIES)


@pytest.mark.parametrize("answer", [
    "E7（白名单条目 #601 实测）：orders 库 confl_snapshot=412、confl_lock=3。",
    "### 建议加入白名单的 SQL（申请编号 P-20261216-3f9a2c）\n```sql\nSELECT rolname, rolconnlimit, rolvaliduntil "
    "FROM pg_roles WHERE rolname = '{{role}}';\n```",
    "按白名单条目 #601 取了各库冲突次数：confl_lock、confl_snapshot。",
    "",
    "SELECT datname, confl_lock FROM t",
    "回答里只说用途：本功能用于查询当前数据的慢 sql 指标。",
    "dbe_perf.statement 视图记录了语句的累计执行信息。",
    "x" * 500,
])
def test_echo_clean(answer):
    assert echo.leaks(answer, BODIES) == []


def test_echo_threshold_and_no_mutation():
    bodies = dict(BODIES)
    piece = echo.fold(BODIES["601#601"])[:39]
    assert echo.leaks(piece, bodies) == []
    assert echo.leaks(piece + echo.fold(BODIES["601#601"])[39], bodies)
    assert bodies == BODIES
