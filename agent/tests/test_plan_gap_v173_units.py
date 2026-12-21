"""证据门退回提示:根因落在索引 / 约束状态上、台账里还没有现象语句的执行计划时,点名「对现象语句取执行计划」
(common/evidence/plan_gap.py,diagnose.py _return_judgment,v1.7.3 rc9)。

守这几条:
  · 问的是变慢、退回里有因果闭环一项、所引实测里点到根因对象的记录讲的是索引 / 约束(或根因对象本身写的是索引)、
    台账里没有点到根因对象的执行计划、离收尾够取一次计划再提交一次时,才点名;
  · 已有点到根因对象的计划、问的不是变慢、退回里没有因果闭环、所引记录与索引 / 约束无关、时间不够时都不点名;
  · 下一步排在改交潜在根因的条件句之前;已有计划时退回提示照旧。
样例的模式、表名、索引名与数值都是虚构的。
"""
import argparse
from dataclasses import replace

from common.evidence import plan_gap
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, save_ledger
from common.skillrecord import whitelist

from test_gate_proof_gap_units import _cli, _ledger

SLOW = "按编号查 s1.t_order 的接口从上午开始变得很慢"
CHAIN = GateViolation("root_cause.confirm_check.chain_closed_ids", "gate2.causal_support", "需要将该对象和实际症状连起来的实测记录")
OTHER = GateViolation("root_cause.confirm_check.magnitude_ids", "gate2.causal_support", "示例")


def _rows():
    payload = {"entry": {"id": "9001", "name": "ext.demo_b2", "origin": "site", "sources": ["pg_index"]},
               "params": {"limit": "100"}, "columns": ["schema_name", "table_name", "index_name", "index_def", "usable"],
               "rows": [["s1", "t_order", "ix_order_code", "CREATE UNIQUE INDEX ix_order_code ON s1.t_order (code)", "f"]],
               "fetched_at": "2026-03-02 09:15:00", "row_count": 1, "raw_rows": 1}
    return [EvidenceItem.from_dict(dict(d, id="E%d" % (5 + i))) for i, d in enumerate(whitelist.convert(payload))]


STATE = _rows()                     # E5 取数概况,E6 索引状态行
PLAN = EvidenceItem.from_dict({"id": "E9", "source": "sqltune.plan", "kind": "measured", "category": "执行计划",
                               "metric": "plan", "value": "Seq Scan", "objects": ["s1.t_order"],
                               "summary": "本次语句 SELECT * FROM s1.t_order WHERE code = 'X'。估算执行计划：Seq Scan on t_order"})
STATS = EvidenceItem.from_dict({"id": "E7", "source": "record:gaussdb-changes", "kind": "measured", "category": "统计/回收更新",
                                "metric": "reltuples", "value": 120000, "objects": ["s1.t_order"],
                                "summary": "统计/回收更新：s1.t_order 的 reltuples = 120000"})


def _ledger_q(*items, query=SLOW, retry_count=0):
    return replace(_ledger(*items, retry_count=retry_count), query_text=query)


def _gap(ledger, primary=("s1.t_order",), cited=("E6",), violations=(CHAIN,), left=120.0):
    return plan_gap.gap(ledger, primary, cited, violations, left, 30.0)


def test_a_structural_root_without_a_plan_gets_the_plan_step():
    found = _gap(_ledger_q(*STATE))
    assert found.lines == (plan_gap.PLAN_GAP_HINT % "s1.t_order",) and [it.id for it in found.items] == ["E6"]
    assert "--sql-stdin" in found.lines[0] and "再提交" in found.lines[0]


def test_a_root_object_written_as_an_index_counts_without_rows():
    assert _gap(_ledger_q(STATS), primary=("s1.t_order 的唯一索引 ix_order_code",), cited=("E7",)) is not None


def test_no_step_when_any_condition_is_missing():
    assert _gap(_ledger_q(*STATE, PLAN)) is None                                  # 已有计划
    assert _gap(_ledger_q(*STATE, query="账号查表报权限不足")) is None             # 问的不是变慢
    assert _gap(_ledger_q(*STATE), violations=(OTHER,)) is None                    # 退回里没有因果闭环
    assert _gap(_ledger_q(STATS), cited=("E7",)) is None                           # 所引记录与索引 / 约束无关
    assert _gap(_ledger_q(*STATE), left=45.0) is None                              # 时间不够
    assert _gap(_ledger_q(*STATE), primary=()) is None


def _reject(tmp_path, monkeypatch, capsys, ledger):
    cli = _cli()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    args = argparse.Namespace(ledger=str(save_ledger(ledger)), deadline=float("inf"), session=None)
    cli._return_judgment(args, ledger, [CHAIN], cited=("E6",), status="confirmed", primary=("s1.t_order",))
    return cli, capsys.readouterr().err


def test_the_rejection_puts_the_plan_step_before_the_conditional_potential_note(tmp_path, monkeypatch, capsys):
    cli, err = _reject(tmp_path, monkeypatch, capsys, _ledger_q(*STATE))
    step = plan_gap.PLAN_GAP_HINT % "s1.t_order"
    assert step in err and cli.GAP_POTENTIAL_HINT in err and cli.POTENTIAL_HINT not in err
    assert err.index(step) < err.index(cli.GAP_POTENTIAL_HINT)


def test_with_a_plan_the_rejection_stays_as_before(tmp_path, monkeypatch, capsys):
    cli, err = _reject(tmp_path, monkeypatch, capsys, _ledger_q(*STATE, PLAN))
    assert "--sql-stdin" not in err and cli.POTENTIAL_HINT in err
