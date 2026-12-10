"""sqltune 按 sql_id 调优、取估算计划报错(EXPLAIN 报对象不存在等)时降级:照常给「现状与趋势」,退出码 0(planskip)。

修前:tune_by_id 把报错原样抛出,整条调优退出 1、标准输出为空,Current Stats / Trend 这些不依赖 EXPLAIN 的部分一起丢了,
报错提示里却写着「不影响其余部分」。现在与写语句那条路同一做法,Execution Plan 一节写明取不到的原因。
钉住:降级不看报错里写没写 schema;对象在别的库时照旧按执行历史出分析;趋势也一样都取不到时按原报错退出。样例是通用假数据。
"""
import json
import pathlib
import sys
from types import SimpleNamespace

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import planskip  # noqa: E402
import sqltrend  # noqa: E402
import sqltune  # noqa: E402

from common import access, exec_db  # noqa: E402
from common.config import Connection  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.skillrecord import sqltune as record  # noqa: E402

SID = "123456"
SQL = "SELECT c.name, c.level FROM t_demo c WHERE c.id = $1"
MISSING = 'ERROR:  relation "t_demo" does not exist'
QUALIFIED = 'ERROR:  relation "app.t_demo" does not exist on dn_1'
OTHER = "ERROR:  permission denied for relation t_demo"


class _TrendRunner:
    """只答「现状与趋势」的三条脚本;empty=True 时三条都没有行(趋势一样都取不到)。"""

    def __init__(self, empty=False):
        self.empty = empty
        self.calls = []

    def run(self, script, values):
        self.calls.append(script)
        if self.empty:
            return []
        if script == sqltrend.STAT_SCRIPT:
            return [{"calls": "40", "avg_ms": "12.5", "max_ms": "80", "min_ms": "1", "total_ms": "500",
                     "cpu_ms": "300", "io_ms": "100"}]
        if script == sqltrend.TREND_SCRIPT:
            return [{"snapshot_id": "1", "snap_ts": "2026-03-01 09:00:05", "calls": "0", "total_us": "0"},
                    {"snapshot_id": "2", "snap_ts": "2026-03-01 10:00:05", "calls": "40", "total_us": "500000"}]
        if script == sqltrend.HISTORY_SCRIPT:
            return [{"hour": "2026-03-01 10:00", "runs": "2", "avg_ms": "40", "max_ms": "80", "plan_sig": "p1",
                     "query_plan": "Index Scan using t_demo_pkey on t_demo c"}]
        raise AssertionError("降级路径不该再取 %s" % script)


def _patch(monkeypatch, error=MISSING, schema="", runner=None):
    runner = runner or _TrendRunner()
    monkeypatch.setattr(access, "for_conn", lambda *a, **k: runner)
    monkeypatch.setattr(access, "may_provide_session", lambda *a, **k: False)
    monkeypatch.setattr(sqltune, "sql_fetch", lambda r, raw_id: SimpleNamespace(
        sql=SQL, truncated=False, truncated_reason="", sql_id=SID, source="statement_history", schema=schema))
    monkeypatch.setattr(sqltune, "resolve_schema", lambda r, text, sch, source: (sch, source))
    monkeypatch.setattr(sqltune.coltypes, "infer_types", lambda *a, **k: {})
    monkeypatch.setattr(sqltune.coltypes, "sample_hints", lambda *a, **k: [])
    monkeypatch.setattr(sqltune.coltypes, "literal_text", lambda r, text, sid: (text, ""))
    monkeypatch.setattr(sqltune, "archive_tune", lambda payload: None)
    monkeypatch.setattr(exec_db, "resolve", lambda name: _same_db())     # 同一个库:不走「对象在别的库」

    def _boom(*a, **k):
        raise QueryError(error)
    monkeypatch.setattr(sqltune, "collect", _boom)
    return runner


def _same_db():
    return Connection(name="demo", type="gaussdb", host="127.0.0.1", port=1, database="appdb", user="u",
                      driver="grmp", exec_database="")


@pytest.mark.parametrize("error, schema", [(MISSING, "app"), (QUALIFIED, ""), (OTHER, "")])
def test_plan_failure_degrades_to_stats_and_trend(monkeypatch, capsys, error, schema):
    runner = _patch(monkeypatch, error=error, schema=schema)
    rc = sqltune.main(["-c", "demo", SID])
    cap = capsys.readouterr()
    assert rc == 0 and cap.err == "" and "Traceback" not in cap.out
    out = cap.out
    assert out.startswith("# SQL Tune — 取不到估算计划:只给现状与趋势")
    assert "> " + error in out and planskip.PLAN_NOTE in out                 # 原报错原样给出,不看写没写 schema
    assert out.index("## SQL") < out.index("## Execution Plan") < out.index("## Current Stats")
    assert out.index("## Current Stats") < out.index("## Trend") < out.index("## Plan Changes")
    assert "记下的执行里最慢的一次在 2026-03-01 10:00 这一小时" in out          # 执行历史照常给出
    assert {sqltrend.STAT_SCRIPT, sqltrend.TREND_SCRIPT, sqltrend.HISTORY_SCRIPT} <= set(runner.calls)


def test_missing_relation_keeps_the_schema_note_in_the_reason(monkeypatch, capsys):
    _patch(monkeypatch, schema="app")
    assert sqltune.main(["-c", "demo", SID]) == 0
    out = capsys.readouterr().out
    assert "这条 SQL 的执行 schema 是 app" in out and "SET search_path = app, public" in out


def test_json_carries_reason_and_trend_and_records_as_no_plan(monkeypatch, capsys):
    _patch(monkeypatch)
    rc = sqltune.main(["-c", "demo", SID, "--format", "json"])
    got = json.loads(capsys.readouterr().out)
    assert rc == 0 and got["plan_skipped"] == planskip.PLAN_SKIPPED and got["sql_id"] == SID
    assert MISSING in got["reason"] and got["next_step"] == planskip.NEXT_STEP and got["original_sql"] == SQL
    assert got["trend"]["stats"]["calls"] == 40
    items = record.convert(got)
    assert [i["metric"] for i in items if i["category"] == "执行计划"] == ["未取到计划"]
    assert any(i["category"] == "语句累计统计" for i in items)


def test_without_any_trend_the_original_error_still_exits_one(monkeypatch, capsys):
    _patch(monkeypatch, schema="app", runner=_TrendRunner(empty=True))
    rc = sqltune.main(["-c", "demo", SID])
    cap = capsys.readouterr()
    assert rc == 1 and cap.out == "" and MISSING in cap.err and "这条 SQL 的执行 schema 是 app" in cap.err


def test_trend_collection_crash_falls_back_to_the_original_error():
    err = QueryError(MISSING)
    assert planskip.unavailable(object(), SID, SQL, err) is err              # 没有 run 的 runner:按原报错


def test_object_in_another_database_still_uses_the_recorded_plan(monkeypatch, capsys):
    _patch(monkeypatch)
    routed = Connection(name="demo", type="gaussdb", host="127.0.0.1", port=1, database="appdb", user="u",
                        driver="grmp", exec_database="postgres")
    monkeypatch.setattr(exec_db, "resolve", lambda name: routed)
    monkeypatch.setattr(sqltune.history_tune, "report", lambda r, sid, conn, fmt: "# 按执行历史 %s\n" % sid)
    assert sqltune.main(["-c", "demo", SID]) == 0
    assert capsys.readouterr().out == "# 按执行历史 %s\n" % SID
