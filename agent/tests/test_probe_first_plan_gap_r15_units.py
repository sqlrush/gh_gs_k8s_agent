"""能查先查的技能补查只推荐取得到缺口那项数据的(v1.7.7 第 15 轮 R6,common/evidence/probe_first.py)。

现场(第 14 轮 H-WLC-06-loop dZkFMW3 / sGArYA3):潜在根因的「还差什么」点了子表的全量索引清单、删除语句的实际执行计划,
检索命中里挂着 gaussdb-health 的条目(diag.table_impact、env.top_tables、health.invalid_index),兜底的下一步写成
「（可用 gaussdb-health 补查）」;体检取不到执行计划和索引定义(index_def),Neon 判推荐不当。
现在:缺口点名执行计划或索引定义时,技能补查只推荐取得到它们的技能(PLAN_SKILLS);白名单条目照旧按条目自己的
「要什么」匹配。缺口不提这两样时照旧推荐体检。
夹具:fixtures/v177/r15_d5k2/plan_gap_probes.json(台账 wl_found 原样与 missing 原文)。
"""
import json
import pathlib

import pytest

from common.evidence import probe_first
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

FIXTURE = json.loads((pathlib.Path(__file__).resolve().parent / "fixtures/v177/r15_d5k2/plan_gap_probes.json")
                     .read_text(encoding="utf-8"))


def _case(trial, missing=None):
    data = FIXTURE[trial]
    ledger = EvidenceLedger(ledger_id="L", instance_key=data["instance_key"], env_summary="",
                            items=tuple(EvidenceItem.from_dict(it) for it in data["items"]),
                            wl_found=tuple(data["wl_found"]))
    gaps = data["missing"] if missing is None else [missing]
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [
        {"title": "子表外键列缺少前导索引", "primary_object": "acct.t_invoice", "evidence_ids": ["E6"], "missing": gap}
        for gap in gaps]})
    return ledger, judgment


@pytest.mark.parametrize("trial", ("dZkFMW3", "sGArYA3"))
def test_plan_and_index_definition_gaps_do_not_get_the_health_check(trial):
    ledger, judgment = _case(trial)
    labels = [p.label for p in probe_first.probes(ledger, judgment, runs_left=3)]
    assert "gaussdb-health" not in labels, labels
    got = probe_first.annotate(judgment, ledger, handle="h").root_causes[0].missing
    assert "gaussdb-health" not in got, got


def test_index_def_gap_does_not_get_the_health_check():
    ledger, judgment = _case("dZkFMW3", "缺少 acct.t_invoice 上全部索引的 index_def 与 indisvalid")
    assert "gaussdb-health" not in [p.label for p in probe_first.probes(ledger, judgment, runs_left=3)]


def test_gap_without_plan_or_definition_still_gets_the_health_check():
    """对照:缺口只要索引有效性和子表规模(体检的 health.invalid_index / env.top_tables 取得到)时照旧推荐。"""
    ledger, judgment = _case("dZkFMW3", "尚缺 t_invoice/t_payment 等子表的索引有效性（indisvalid）与各子表行数规模")
    assert "gaussdb-health" in [p.label for p in probe_first.probes(ledger, judgment, runs_left=3)]


def test_plan_skills_name_only_skills_that_get_plans_or_index_definitions():
    from common import skillrecord
    assert probe_first.PLAN_SKILLS <= set(skillrecord.supported()) | {"gaussdb-proctune"}
    assert "gaussdb-health" not in probe_first.PLAN_SKILLS


def test_render_hold_does_not_send_the_dzkfmw3_plan_gap_to_the_health_check(tmp_path, monkeypatch):
    """render 的「能查先查」(probe_first.hold,diagnose.py render --session 调它):这道缺口只剩体检可推荐时不拦。"""
    from common.evidence.ledger import load_ledger, save_ledger
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    ledger, judgment = _case("dZkFMW3")
    path = str(save_ledger(ledger))
    text = probe_first.hold(path, ledger, judgment, seconds_left=80, handle="dc95hreyyqzt")
    assert text == "" and load_ledger(path).probe_held is False, text
