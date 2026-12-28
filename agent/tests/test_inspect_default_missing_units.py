"""潜在根因「还需要」的默认说法按缺的确证条件写,已取得的来源不再写成缺口(v1.7.7 P4b)。

现场复现(v1.7.6 第 13 轮 H-INS-07__9PgEMjB / __eFQmsdn):根因引了管控平台的实例、组件记录(E6、E7,api:)和库内的
提交等待读数,确证条件没进 confirm_check 被压成潜在根因,判断里也没写 missing;「待人工确认」照默认说法写
「要确认是不是「dn_6002」造成的，还需要：另一类独立来源的证据（比如平台侧的记录）」——平台记录本次明明取到了。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import attention

PLATFORM = "平台侧"


def _item(eid, source, summary, objects=("dn_6002",), value=1, ts="2026-12-25 15:15:00"):
    return EvidenceItem(eid, source, summary, category="inspect", metric="phenomenon", value=value, objects=objects, ts=ts)


ITEMS = (
    _item("E6", "api:api.gaussdb.instance.list", "实例 gauss-713c 状态 ABNORMAL；gauss-713c_gaussdbv5dn2_0 角色 standby 状态 ABNORMAL"),
    _item("E7", "api:api.gaussdb.instance.components", "组件 9 个，状态分布 Down×3；dn_6002(DN,standby) Down"),
    _item("E16", "sql:health.repl_slots", "复制槽 dn_6002 未活跃", ts="2026-12-25 15:16:10"),
    _item("E25", "sql:health.active_waits", "活跃会话 208 中 180 条卡在 COMMIT", value=180, ts="2026-12-25 15:16:20"),
)


def _ledger(items=ITEMS):
    return EvidenceLedger("l", "10.0.0.9__postgres", "", items=items, query_text="TPS 骤降告警，帮忙巡检",
                          eval_window={"begin": "2026-12-25 14:55:00", "end": "now"})


def _potential(**cc):
    return StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "id": "RC1", "title": "同步备 dn_6002 失联", "primary_object": "dn_6002",
        "evidence_ids": ["E6", "E7", "E16", "E25"], "missing": "", "confirm_check": cc}], "actions": []})


def test_default_missing_does_not_ask_for_platform_records_already_taken_ins07():
    got = attention.items(_potential(time_match_ids=["E16", "E25"]), ledger=_ledger())
    assert got and got[0].startswith("要确认是不是「同步备 dn_6002 失联」造成的，还需要：")
    assert PLATFORM not in got[0] and "独立来源" not in got[0], got[0]
    assert "分量" in got[0] and "直接连起来" in got[0], "按缺的确证条件写"
    assert "时段对得上" not in got[0], "已填了时段吻合的实测,不再列为缺口"


def test_default_missing_names_only_absent_source_class():
    db_only = _ledger(tuple(it for it in ITEMS if not it.source.startswith("api:")))
    got = attention.items(_potential(), ledger=db_only)[0]
    assert PLATFORM in got, "台账里一条平台记录都没有时才写平台侧"
    assert "库内" not in got


def test_from_state_passes_ledger_and_keeps_submitter_text():
    judgment = _potential()
    assert PLATFORM not in attention.from_state(judgment, {}, ledger=_ledger())[0]
    written = StructuredJudgment.from_dict(dict(judgment.to_dict(), root_causes=[
        dict(judgment.root_causes[0].to_dict(), missing="主机 gauss-713c_root_1 的故障时刻")]))
    assert attention.from_state(written, {}, ledger=_ledger())[0].endswith("还需要：主机 gauss-713c_root_1 的故障时刻")
