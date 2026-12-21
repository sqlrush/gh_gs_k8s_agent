"""证据门退回提示:根因是语句、台账里还没有它的计划或调优记录时,先点名「对该语句跑 gaussdb-sqltune」
(common/evidence/sqltune_gap.py,diagnose.py _return_judgment,v1.7.3 rc9)。

守这几条:
  · primary_object 是语句号(sql_id= 写法,或台账里语句级记录的对象)、台账里没有它的计划或调优条目、
    离收尾够跑一次调优再提交一次时,才点名;改交潜在根因写成照做后仍取不到时的条件句;
  · 已有这条语句的计划 / 调优条目、对象不是语句号(会话号、表名)、时间不够时都不点名,退回提示照旧;
  · 下一步排在条件句之前,语句的那条记录排在台账摘录最前。
样例的语句号、来源与取值都是虚构的。
"""
import argparse

from common.evidence import sqltune_gap
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, save_ledger

from test_gate_proof_gap_units import _cli, _ledger

SQL = "7001001"
TOP = EvidenceItem("E6", "record:gaussdb-topsql", "评估时段内 Top SQL（时段增量）：%s 的 平均耗时(ms) = 6.6" % SQL,
                   category="Top SQL（时段增量）", metric="avg_ms", value=6.6, objects=(SQL,))
PLAN = EvidenceItem("E7", "record:gaussdb-sqltune", "此刻（现做的 EXPLAIN 估算），执行计划：%s 的 根节点估算总代价 = 30.1" % SQL,
                    category="执行计划", metric="根节点估算总代价", value=30.1, objects=(SQL,))
SESSION = EvidenceItem("E8", "record:gaussdb-lockwait", "会话 1234567 持锁 20 秒", category="锁等待", metric="hold_s",
                       value=20, objects=("1234567",))


def test_unplanned_statement_needs_a_statement_id_without_plan_rows():
    assert sqltune_gap.unplanned_statement([TOP], [SQL]) == SQL
    assert sqltune_gap.unplanned_statement([TOP, PLAN], [SQL]) is None            # 已有计划条目
    assert sqltune_gap.unplanned_statement([SESSION], ["1234567"]) is None        # 会话号不是语句号
    assert sqltune_gap.unplanned_statement([], ["sql_id=%s" % SQL]) == SQL        # 写明 sql_id= 的照认
    assert sqltune_gap.unplanned_statement([TOP], ["s1.t_notice"]) is None
    assert sqltune_gap.unplanned_statement([TOP], ["s1.t_notice", SQL]) == SQL


def test_gap_needs_time_for_one_tuning_run_and_one_more_submission():
    ledger = _ledger(TOP)
    found = sqltune_gap.gap(ledger, [SQL], seconds_left=60, window=30)
    assert found.lines == (sqltune_gap.SQLTUNE_GAP_HINT % (SQL, SQL),) and found.items == (TOP,)
    assert sqltune_gap.gap(ledger, [SQL], seconds_left=45, window=30) is None
    assert sqltune_gap.gap(_ledger(TOP, PLAN), [SQL], seconds_left=120, window=30) is None


def test_the_hint_names_the_skill_and_the_statement_without_specific_findings():
    line = sqltune_gap.SQLTUNE_GAP_HINT % (SQL, SQL)
    assert "record … -- gaussdb-sqltune %s" % SQL in line and "再提交" in line


def _reject(tmp_path, monkeypatch, capsys, ledger):
    """直接走退回那一步(证据门判 gate2 没过),看给模型的提示。"""
    cli = _cli()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    path = save_ledger(ledger)
    args = argparse.Namespace(ledger=str(path), deadline=float("inf"), session=None)
    violation = GateViolation("root_causes[0].confirm_check.time_match_ids", "gate2.causal_support", "示例")
    cli._return_judgment(args, ledger, [violation], cited=("E6",), status="confirmed", primary=(SQL,))
    return cli, capsys.readouterr().err


def test_the_rejection_puts_the_tuning_step_before_the_conditional_potential_note(tmp_path, monkeypatch, capsys):
    cli, err = _reject(tmp_path, monkeypatch, capsys, _ledger(TOP))
    step = "record … -- gaussdb-sqltune %s" % SQL
    assert "证据门校验未通过" in err and step in err and cli.GAP_POTENTIAL_HINT in err
    assert err.index(step) < err.index(cli.GAP_POTENTIAL_HINT) and cli.POTENTIAL_HINT not in err
    assert err.split("台账原文：", 1)[1].lstrip().startswith("[E6]")


def test_the_last_retry_asks_to_fetch_first(tmp_path, monkeypatch, capsys):
    cli, err = _reject(tmp_path, monkeypatch, capsys, _ledger(TOP, retry_count=1))
    assert "gaussdb-sqltune %s" % SQL in err and cli.LAST_RETRY_GAP_NOTE in err and cli.LAST_RETRY_NOTE not in err


def test_with_a_plan_row_the_rejection_stays_as_before(tmp_path, monkeypatch, capsys):
    cli, err = _reject(tmp_path, monkeypatch, capsys, _ledger(TOP, PLAN))
    assert "gaussdb-sqltune %s" % SQL not in err and cli.POTENTIAL_HINT in err
