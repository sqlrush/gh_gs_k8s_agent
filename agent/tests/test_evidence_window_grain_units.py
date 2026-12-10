"""写作素材 · 窗口粒度的口径说明不进「正文禁提」(common/evidence/asked.py、renderer.py,1.6.1-r2)。

机制:按时段评估、实际评估的快照区间比所问时段宽很多(timewin.DILUTE_FACTOR 倍以上)时,同一对快照上的时段实测
(「这一对快照相隔约 N 分钟,看不出增量出在哪几分钟」)原先整条列进禁提,正文就没法讲清「被整段平均摊薄」。
现在快照区间说明、同一对快照上的时段实测、分钟级活跃会话列在「口径说明」里,要求正文写清粒度与摊薄;
已被根因引用的不重复列。区间不宽、不是时段模式时不给。样例是通用假名字与虚构数值。
"""
from common.evidence import asked, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.triage import winprobe, winsnap

WINDOW = {"begin": "2030-01-01 10:05:00", "end": "2030-01-01 10:15:00", "mode": "window"}
WDR_TEXT = "包住所问时段的 WDR 快照 11 → 快照 12 这一段回滚 5 次。这一对快照相隔约 60 分钟，看不出增量出在哪几分钟"


def _item(eid, source, metric, summary, value=1, baseline=None, objects=()):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": "time_model",
                                   "metric": metric, "summary": summary, "value": value, "baseline": baseline,
                                   "objects": list(objects)})


def _ledger(span_s=3600.0, window=WINDOW):
    items = (_item("E1", "triage.time_model", "wait_delta", "故障段快照 11→12 的磁盘读单次耗时为基线的 4 倍", 4.0,
                   objects=("DataFileRead",)),
             _item("E2", winsnap.SOURCE, winsnap.METRIC, "实际评估的是快照 11 → 快照 12（60 分钟），冲高会被摊薄",
                   span_s, 600.0, ("快照 11", "快照 12")),
             _item("E3", winprobe.TASK_WDR, "window_rollback", WDR_TEXT, 5),
             _item("E4", winprobe.TASK_ACTIVE, "window_active_peak", "所问时段里某一分钟平均活跃会话是之前的 2.7 倍", 2.7,
                   objects=("app-x",)))
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=items, query_text="昨天那 10 分钟为什么慢",
                          eval_window=window)


def test_coarse_window_lists_the_granularity_facts_as_a_scope_note():
    lines, ids = asked.grain_lines(_ledger(), {"E1"})
    assert lines[1] == asked.GRAIN_HEAD and "摊薄" in lines[1]
    assert ids == {"E2", "E3", "E4"} and "- [E3] " + WDR_TEXT in lines
    assert asked.grain_lines(_ledger(), {"E1", "E2", "E3", "E4"}) == (["", asked.GRAIN_HEAD], set())


def test_no_scope_note_for_a_narrow_span_or_outside_window_mode():
    assert asked.grain_lines(_ledger(span_s=900.0), set()) == ([], set())
    now = {"begin": "now", "end": "now", "mode": "now"}
    assert asked.grain_lines(_ledger(window=now), set()) == ([], set())


def test_rendered_material_moves_the_granularity_note_out_of_the_exclusions():
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [
        {"title": "单次 IO 变慢", "primary_object": "DataFileRead", "evidence_ids": ["E1"],
         "missing": "需主机侧监控确认"}]})
    lines, excluded, _ = renderer._render_confirmed_brief(_ledger(), judgment)
    text = "\n".join(lines)
    assert asked.GRAIN_HEAD in text and WDR_TEXT in text
    assert not any(WDR_TEXT in line or "app-x" in line for line in excluded)
