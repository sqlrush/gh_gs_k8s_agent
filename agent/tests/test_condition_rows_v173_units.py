"""确证条件引错白名单记录时的退回说法(common/evidence/condition_rows.py、magnitude_hint.py,grounding.proof_errors,
diagnose.py _return_judgment,v1.7.3 rc9)。

守这几条:
  · 取数概况行(对象记「实例」)引进确证条件:退回直接说它不是读数、请去掉,不再说「别的对象的读数放进 evidence_ids」;
    只在 evidence_ids 里的照旧;
  · 已确证根因的量级只引了没有数字的状态行:退回提示点名同一次取数里与根因对象相关、取值大于 0 的计数读数;
    别的对象的计数、取数概况、别的取数不点名;量级引的本来就是数字、交的是潜在根因、找不到相关计数时都不提示;
  · 提示排在退回项之后。
样例的模式、表名、条目号与数值都是虚构的。
"""
import argparse

from common.evidence import condition_rows, grounding, magnitude_hint
from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, save_ledger
from common.evidence.schema import RootCause, StructuredJudgment
from common.skillrecord import whitelist

from test_gate_proof_gap_units import _cli, _ledger

AT = "2026-03-02 09:15:00"


def _run(first, cols, rows, entry="9001", at=AT):
    payload = {"entry": {"id": entry, "name": "ext.demo_a1", "origin": "site", "sources": ["pg_class"]},
               "params": {"limit": "100"}, "columns": cols, "rows": rows, "fetched_at": at,
               "row_count": len(rows), "raw_rows": len(rows)}
    return [EvidenceItem.from_dict(dict(d, id="E%d" % (first + i))) for i, d in enumerate(whitelist.convert(payload))]


# 同一次取数(同一条目、同一时刻)的两份本地再加工:先按模式数,再逐张表列出
COUNTS = _run(1, ["schema_name", "object_type", "n", "no_read"], [["s1", "table", 3, 3], ["s2", "table", 2, 1]])
STATES = _run(10, ["schema_name", "object_name", "object_type", "usage_ok", "read_ok"],
              [["s1", "t_alpha", "table", "f", "t"], ["s2", "t_beta", "table", "t", "f"]])
OTHER_RUN = _run(20, ["schema_name", "object_type", "n"], [["s1", "table", 9]], at="2026-03-02 09:40:00")
ITEMS = tuple(COUNTS + STATES + OTHER_RUN)
BY_ID = {it.id: it for it in ITEMS}


def _root(**check):
    ids = check.pop("evidence_ids", ["E11"])
    return RootCause.from_dict({"id": "RC1", "title": "账号缺 s1 模式的使用权限", "primary_object": "s1",
                                "evidence_ids": ids, "confirm_check": check})


def test_the_fixture_has_one_overview_per_run_and_text_rows_for_states():
    assert [it.metric for it in COUNTS[:1] + STATES[:1]] == [condition_rows.readings.WL_OVERVIEW] * 2
    assert BY_ID["E11"].metric == whitelist.ROW_METRIC and BY_ID["E2"].metric == "n"


def test_an_overview_row_in_the_conditions_is_named_as_not_a_reading():
    root = _root(exists_ids=["E11"], time_match_ids=["E10", "E11"], magnitude_ids=["E3"], chain_closed_ids=["E11"])
    details = [d for _f, d in grounding.proof_errors(root, _ledger(*ITEMS))]
    assert condition_rows.overview_message(BY_ID["E10"]) in details
    assert not any(grounding.CROSS_OBJECT in d for d in details)
    assert "E10 是白名单条目的取数概况" in condition_rows.overview_message(BY_ID["E10"])


def test_an_overview_row_only_in_evidence_ids_keeps_the_old_wording():
    root = _root(evidence_ids=["E10", "E11"], exists_ids=["E11"], time_match_ids=["E11"], magnitude_ids=["E3"],
                 chain_closed_ids=["E11"])
    details = [d for _f, d in grounding.proof_errors(root, _ledger(*ITEMS))]
    assert not any(condition_rows.OVERVIEW_ROW % "E10" in d for d in details)


def _hints(status="confirmed", **check):
    judgment = StructuredJudgment.from_dict({"status": status, "root_causes": [
        {"title": "账号缺 s1 模式的使用权限", "primary_object": "s1", "evidence_ids": ["E11"], "confirm_check": check}]})
    return magnitude_hint.magnitude_hints(judgment, _ledger(*ITEMS))


def test_text_only_magnitude_points_at_related_counts_of_the_same_run():
    lines = _hints(exists_ids=["E11"], time_match_ids=["E11"], magnitude_ids=["E11"], chain_closed_ids=["E11"])
    assert len(lines) == 1 and "E11 是没有数字的状态行" in lines[0]
    assert "E2（n = 3）" in lines[0] and "E3（no_read = 3）" in lines[0]
    assert "E4" not in lines[0] and "E5" not in lines[0]             # s2 的计数是别的对象
    assert "E1（" not in lines[0] and "E21" not in lines[0]           # 取数概况、别的取数不点名


def test_no_hint_when_magnitude_has_numbers_or_the_root_is_potential():
    assert _hints(exists_ids=["E11"], time_match_ids=["E11"], magnitude_ids=["E3"], chain_closed_ids=["E11"]) == []
    assert _hints(status="potential", exists_ids=["E11"], time_match_ids=["E11"], magnitude_ids=["E11"],
                  chain_closed_ids=["E11"]) == []
    lone = _run(30, ["schema_name", "object_name", "usage_ok"], [["s1", "t_gamma", "f"]], entry="9002")
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [
        {"title": "缺权限", "primary_object": "s1", "evidence_ids": ["E31"],
         "confirm_check": {"exists_ids": ["E31"], "time_match_ids": ["E31"], "magnitude_ids": ["E31"],
                           "chain_closed_ids": ["E31"]}}]})
    assert magnitude_hint.magnitude_hints(judgment, _ledger(*lone)) == []    # 同一次取数里没有计数读数


def test_the_rejection_lists_the_magnitude_hint_after_the_violations(tmp_path, monkeypatch, capsys):
    cli = _cli()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    ledger = _ledger(*ITEMS)
    args = argparse.Namespace(ledger=str(save_ledger(ledger)), deadline=float("inf"), session=None)
    hint = _hints(exists_ids=["E11"], time_match_ids=["E11"], magnitude_ids=["E11"], chain_closed_ids=["E11"])[0]
    violation = GateViolation("root_cause.confirm_check.magnitude_ids", "gate2.causal_support",
                              "所引实测记录不能证明该原因对问题有量级贡献")
    cli._return_judgment(args, ledger, [violation], cited=("E11",), status="confirmed", hints=[hint])
    err = capsys.readouterr().err
    assert hint in err and err.index("magnitude_ids: 所引实测记录") < err.index(hint)
