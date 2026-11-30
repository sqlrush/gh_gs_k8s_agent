"""verify.py 经中间件(没有原始会话)时只比估算代价(2026-11-30):两次 EXPLAIN,不执行 SQL;做不到的写进限制说明。"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))

import verify  # noqa: E402

ORIG = "select * from t where a in (select a from u)"
REWRITE = "select t.* from t join (select distinct a from u) x on x.a = t.a"


def _plan(cost):
    return json.dumps([{"Plan": {"Node Type": "Seq Scan", "Startup Cost": 0.0, "Total Cost": cost,
                                 "Plan Rows": 10, "Plan Width": 8}}])


@pytest.fixture()
def plans(monkeypatch):
    costs = {ORIG: 1000.0, REWRITE: 100.0}
    calls = []

    def json_plan(runner, sql, schema=""):
        calls.append((sql, schema))
        return _plan(costs[sql])
    monkeypatch.setattr(verify, "explain_json_via_script", json_plan)
    monkeypatch.setattr(verify, "explain_plan_via_script", lambda r, sql, analyze, schema="": ("Seq Scan on t", schema, ""))
    return costs, calls


def test_a_rewrite_is_compared_by_estimated_cost_and_the_unchecked_part_is_explained(plans):
    _costs, calls = plans
    v = verify.cost_only(object(), ORIG, REWRITE, schema="gmag")
    assert v.passed and round(v.speedup, 1) == 10.0 and {s for _q, s in calls} == {"gmag"}
    out = verify.cost_only_report(v)
    assert "COST-PASS" in out and "没有执行 SQL" in out
    assert "## 限制说明" in out and "改写前后的查询结果是否一致" in out and "索引收益实测" not in out
    assert "未找到已验证方案" not in out


def test_a_small_gain_is_reported_as_not_enough(plans):
    costs, _ = plans
    costs[REWRITE] = 900.0
    v = verify.cost_only(object(), ORIG, REWRITE)
    assert not v.passed and "COST-REJECT" in verify.cost_only_report(v)


def test_index_combination_requests_say_why_that_part_was_not_done(plans):
    out = verify.cost_only_report(verify.cost_only(object(), ORIG, REWRITE, index_requested=True))
    assert "索引组合这次没有做" in out and "索引收益实测" in out and "中间件团队" in out


def test_write_statements_are_not_sent_to_the_middleware(plans):
    with pytest.raises(ValueError):
        verify.cost_only(object(), "delete from t where a = 1", "delete from t where a = 1 and true")


def test_without_a_session_the_command_compares_cost_instead_of_failing(plans, monkeypatch, capsys):
    def no_session(name):
        raise verify.access.SessionUnavailable("中间件每次调用独立连接")
    monkeypatch.setattr(verify.access, "session_for", no_session)
    monkeypatch.setattr(verify.access, "for_conn", lambda name, timeout=None: object())
    monkeypatch.setattr(verify.cli, "apply_session_arg", lambda args: None)
    rc = verify.main(["--original", ORIG, "--rewrite", REWRITE, "--schema", "gmag"])
    out = capsys.readouterr().out
    assert rc == 0 and "Rewrite Cost Comparison" in out and "## 限制说明" in out
