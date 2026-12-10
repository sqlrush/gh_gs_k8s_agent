"""写作素材 · 等待分布列作待解释的现象,不进「正文禁提」(common/evidence/asked.py、renderer.py,1.6.1-r2)。

机制:同次会话采样的等待分布(不挂对象的背景实测)没被根因引用时,原先整条列进「正文禁提」。用户报了两个症状
(如变慢 + DDL 卡住)、只有一个有候选时,另一个症状唯一的实测反而禁写。现在它列在「待解释的现象」里,
要求写进现象描述、说明哪些已由根因解释,不单独当根因;已被根因引用的不重复列。
另外两处禁提清理:泛指整个实例的「实例」不列进禁提;
所引原文里写成「快照 M→N」的快照编号不列进禁提。同一次采样的活跃会话小结(时间模型)与等待分布一起列作待解释的现象;
禁提条目为空时不打出空标题。样例是通用假名字。
"""
import json

import pytest

from common.evidence import asked, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger, from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import running_sql, session_mix, summary
from test_triage_r2_disposals_units import STATS_Q, _stats_triage  # noqa: E402

HEAD = "### 待解释的现象"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _item(eid, source, summary):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": "wait_event",
                                   "summary": summary, "value": 1, "objects": []})


def test_uncited_wait_mix_is_a_symptom_and_its_id_is_returned():
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="很慢",
                            items=(_item("E1", session_mix.WAIT_SOURCE, "活跃 9 个，等读写 8 个"),
                                   _item("E2", "triage.other", "别的")))
    lines, ids = asked.symptom_lines(ledger, set())
    assert ids == {"E1"} and lines[1].startswith(HEAD) and lines[2] == "- [E1] 活跃 9 个，等读写 8 个"
    assert asked.symptom_lines(ledger, {"E1"}) == ([], set())          # 已被根因引用:不重复列


def test_rendered_material_keeps_the_wait_mix_out_of_the_exclusions(tmp_path):
    result = _stats_triage(tmp_path)
    mix = next(ev for ev in result.evidence if ev.source == session_mix.WAIT_SOURCE)
    out = summary.render_triage_stdout(result, "/tmp/ledger.json", session_handle="h")
    ledger = from_triage_pack(result, query_text=STATS_Q)
    checked = prepare_submission(ledger, json.loads(out.rstrip("\n").split("\n")[-2]))
    assert checked.result.ok, checked.result.violations
    text = renderer.render_writing_brief(ledger, checked)
    head, _, excluded = text.partition("### 正文禁提")
    assert HEAD in head and "- [%s] %s" % (mix.id, mix.summary) in head
    assert mix.summary not in excluded


def _brief_ledger(timeline=(), extra=()):
    root = EvidenceItem.from_dict({"id": "E1", "source": "triage.sql", "kind": "measured", "category": "sql",
                                   "summary": "语句 1001 读 s1.t_demo，平均耗时 900 ms，基线 3 ms", "value": 900,
                                   "objects": ["1001"]})
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="这条查询为什么慢",
                          items=(root, *extra), timeline=tuple(timeline))


def test_generic_instance_object_is_not_excluded():
    from common.evidence.schema import StructuredJudgment
    noise = EvidenceItem.from_dict({"id": "E2", "source": "triage.other", "kind": "measured", "category": "x",
                                    "summary": "别的", "value": 1, "objects": ["实例", "s1.t_far"]})
    ledger = _brief_ledger(extra=(noise,))
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{"candidate_id": "E1"}]})
    lines = renderer._excluded_brief(ledger, judgment, {"E1"}, [])
    assert lines == ["- s1.t_far"]


def test_snapshot_ids_are_scope_and_never_excluded():
    """快照号是口径(实际评估 / 基线取哪一段):引用没引用都不进禁提,同一条目里别的对象照原规则(r2)。"""
    from common.evidence.schema import StructuredJudgment
    root = EvidenceItem.from_dict({"id": "E1", "source": "triage.sql", "kind": "measured", "category": "sql",
                                   "summary": "故障段快照 9203→9204 单次读耗时为基线的 4.2 倍", "value": 4.2,
                                   "objects": ["1001"]})
    snaps = EvidenceItem.from_dict({"id": "E2", "source": "triage.window_snap", "kind": "measured",
                                    "category": "time_model", "summary": "快照对", "value": 1,
                                    "objects": ["快照 9203", "快照 9204", "快照 9100", "s1.t_far"]})
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="为什么慢", items=(root, snaps))
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{"candidate_id": "E1"}]})
    assert renderer._excluded_brief(ledger, judgment, {"E1"}, []) == ["- s1.t_far"]


def test_same_sample_active_session_summary_joins_the_symptoms_not_the_exclusions():
    """时间模型的此刻采样小结与等待分布是同一次会话采样:没被引用时一起列作待解释的现象(r2,CON-1)。"""
    sample = EvidenceItem.from_dict({"id": "E3", "source": "triage.time_model", "kind": "measured",
                                     "category": "time_model", "metric": "active_sessions",
                                     "summary": "本次前台采样：活跃会话 9 个，等锁会话 0 个", "value": 9, "objects": []})
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="很慢",
                            items=(_item("E1", session_mix.WAIT_SOURCE, "活跃 9 个，等读写 8 个"), sample))
    lines, ids = asked.symptom_lines(ledger, set())
    assert ids == {"E1", "E3"} and "- [E3] 本次前台采样：活跃会话 9 个，等锁会话 0 个" in lines
    assert asked.symptom_lines(ledger, {"E1", "E3"}) == ([], set())


def test_no_empty_exclusion_heading():
    assert renderer._audit_lines([], {}) == []
    assert renderer._audit_lines(["- 别的"], {})[:2] == ["### 正文禁提的无关、未采用或已排除项", "- 别的"]
