"""sqltune 按 sql_id 调到写语句(INSERT … SELECT 等):走中间件时不取估算计划,但照常给「现状与趋势」,退出码 0。

修前:tune_by_id → _tune → _guard_sql 抛 ExplainNotAllowed 没人接,异常栈退出 1;「现状与趋势」在 EXPLAIN 之后才取,
写语句永远拿不到。--sql-stdin 直接给写语句的那条路在入口就报错(退出码 2),说明原因用的是同一段话。
"""
import datetime
import io
import json
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import sqltrend  # noqa: E402
import sqltune  # noqa: E402
import writeskip  # noqa: E402

from common import access  # noqa: E402

SID = "2207341856"
INSERT_SQL = ("INSERT INTO batch.t_settle_acct_sum (settle_date, acct_no, txn_cnt, txn_amt) "
              "SELECT $1, d.acct_no, count(*), sum(t.amount) FROM batch.t_settle_acct d "
              "JOIN acct.t_acct_txn t ON t.acct_no = d.acct_no AND trunc(t.txn_date) = $1 GROUP BY d.acct_no")
GUARD_TEXT = "中间件路径只受理只读语句的执行计划,本次是 INSERT"


def _snap(i, ts, calls, total_ms):
    return {"snapshot_id": str(i), "snap_ts": ts, "calls": str(calls), "total_us": str(int(total_ms * 1000))}


class _TrendRunner:
    """只答「现状与趋势」的三条脚本;别的脚本一律不该被调到(写语句不取计划)。"""

    def __init__(self):
        self.calls = []

    def run(self, script, values):
        self.calls.append(script)
        if script == sqltrend.STAT_SCRIPT:
            return [{"calls": "9", "avg_ms": "409233.3", "max_ms": "1797400", "min_ms": "226100",
                     "total_ms": "3683100", "cpu_ms": "1300000", "io_ms": "2100000"}]
        if script == sqltrend.TREND_SCRIPT:                           # 每小时一次,前 29 小时 238.6 s,最后一小时 1797.4 s
            base = datetime.datetime(2026, 12, 7, 3, 0, 5)
            rows, total = [_snap(0, str(base), 0, 0)], 0.0
            for i in range(1, 31):
                total += (1797.4 if i == 30 else 238.6) * 1000
                rows.append(_snap(i, str(base + datetime.timedelta(hours=i)), i, total))
            return rows
        if script == sqltrend.HISTORY_SCRIPT:
            return [{"hour": "2026-12-08 08:00", "runs": "1", "avg_ms": "1797400", "max_ms": "1797400",
                     "plan_sig": "p2", "query_plan": "Insert on t_settle_acct_sum\n  ->  HashAggregate\n"
                                                    "        ->  Nested Loop"}]
        raise AssertionError("写语句不该再取 %s" % script)


def _patch(monkeypatch, sql=INSERT_SQL, runner=None):
    runner = runner or _TrendRunner()
    monkeypatch.setattr(access, "for_conn", lambda *a, **k: runner)
    monkeypatch.setattr(access, "may_provide_session", lambda *a, **k: False)
    monkeypatch.setattr(sqltune, "sql_fetch", lambda r, raw_id: SimpleNamespace(
        sql=sql, truncated=False, truncated_reason="", sql_id=SID, source="statement_history", schema="batch"))
    monkeypatch.setattr(sqltune, "resolve_schema", lambda r, text, schema, source: (schema, source))
    monkeypatch.setattr(sqltune.coltypes, "infer_types", lambda *a, **k: {})
    monkeypatch.setattr(sqltune, "archive_tune", lambda payload: None)
    return runner


def test_tune_by_id_on_insert_select_gives_trend_and_exits_zero(monkeypatch, capsys):
    runner = _patch(monkeypatch)
    rc = sqltune.main(["-c", "og", SID])
    cap = capsys.readouterr()
    assert rc == 0 and "Traceback" not in cap.err
    out = cap.out
    assert out.startswith("# SQL Tune — 写语句(INSERT):只给现状与趋势,不取估算计划")
    assert GUARD_TEXT in out                                                  # 与 --sql-stdin 那条路同一段原因
    assert "写语句不取估算计划" in out and "--sql-stdin" in out and "SELECT" in out
    assert out.index("## Current Stats") < out.index("## Trend") < out.index("## Plan Changes")
    assert "**突然变慢**:变慢始于快照 " in out and "到快照 2026-12-08 09:00 之间" in out
    assert "## Execution Plan" not in out                                    # 不取估算计划
    assert set(runner.calls) == {sqltrend.STAT_SCRIPT, sqltrend.TREND_SCRIPT, sqltrend.HISTORY_SCRIPT}


def test_write_statement_json_carries_the_trend(monkeypatch, capsys):
    _patch(monkeypatch)
    rc = sqltune.main(["-c", "og", SID, "--format", "json"])
    got = json.loads(capsys.readouterr().out)
    assert rc == 0 and got["plan_skipped"] == "write_statement" and got["statement"] == "INSERT"
    assert got["sql_id"] == SID and GUARD_TEXT in got["reason"] and got["next_step"] == writeskip.NEXT_STEP
    assert got["trend"]["stats"]["calls"] == 9 and got["trend"]["jump"]["hour"] == "2026-12-08 09:00"


def test_sql_stdin_write_statement_still_errors_with_the_same_reason(monkeypatch, capsys):
    _patch(monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(INSERT_SQL))
    rc = sqltune.main(["-c", "og", "--sql-stdin"])
    assert rc == 2 and GUARD_TEXT in capsys.readouterr().err


def test_read_only_sql_rejected_by_the_guard_is_an_error_not_a_traceback(monkeypatch, capsys):
    """按 id 取回的只读 SQL 若因别的原因递不进 EXPLAIN 模板(多语句):与入口同一口径,说明原因、退出码 2。"""
    _patch(monkeypatch, sql="SELECT 1 FROM batch.t_settle_acct; SELECT 2 FROM batch.t_settle_acct")
    rc = sqltune.main(["-c", "og", SID])
    cap = capsys.readouterr()
    assert rc == 2 and cap.out == "" and "多条语句" in cap.err and "Traceback" not in cap.err
