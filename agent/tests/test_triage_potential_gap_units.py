"""首诊判缺证但有带对象的实测异常时(r2):停止原因、missing 与摘要证据顺序都和 potential 模板一致。

机制:
  · 停止原因原先一律写「本次采样不足以将报告的现象与数据库对象建立因果联系」,下方模板却是 potential,
    模型照停止原因写成「查不出」;现在写明只能给潜在根因、点出落点,缺口看模板 missing;
  · 支撑里有已证实的「动态内存峰值顶到上限」(峰值没有时间)时,missing 写明缺的是那几分钟按应用的连接数走势、
    动态内存走势和各会话内存;没有这条支撑时用通用写法;
  · 摘要裁剪从末尾丢证据行:模板引用的实测排最前,时间模型等背景排后;引用的每条支撑实测各加一段 stdout 预算
    (封顶与多候选相同),真实路径长度下模板引用的实测原文也都看得到。
应用名、数值都是虚构的,不连库。
"""
from common.evidence.ledger import EvidenceItem
from common.triage import potential, winprobe


def _item(eid, metric, objects=(), confirmed=True, source="x"):
    return EvidenceItem(id=eid, source=source, summary="s", metric=metric, objects=objects, confirmed=confirmed)


SURGE = _item("E6", winprobe.METRIC_ACTIVE_SURGE, ("app-q",), source=winprobe.TASK_ACTIVE)
ROLLBACK = _item("E7", winprobe.METRIC_ROLLBACK_SURGE, source=winprobe.TASK_WDR)
PEAK = _item("E8", winprobe.METRIC_PEAK_NEAR, source=winprobe.TASK_MEMORY)
MODEL = _item("E1", "dominant_wait_delta_ms", source="triage.time_model")


def test_gap_reason_names_the_anchor_and_says_potential_only():
    reason = potential.gap_reason([MODEL, SURGE, ROLLBACK, PEAK])
    assert "只能指向潜在根因" in reason and "应用 app-q 在所问时段活跃会话激增" in reason
    assert "missing" in reason and "不足以将报告的现象" not in reason
    assert potential.gap_reason([MODEL, ROLLBACK, PEAK]) == ""                          # 没有落点:调用方用原写法


def test_missing_spells_out_memory_side_gaps_only_with_a_confirmed_peak():
    assert potential.missing_for([SURGE, ROLLBACK, PEAK]) == potential.MEMORY_MISSING
    for key in ("动态内存走势", "连接数走势", "各会话内存", "没有时间", "连接池"):
        assert key in potential.MEMORY_MISSING
    unconfirmed = _item("E8", winprobe.METRIC_PEAK_NEAR, confirmed=False)
    assert potential.missing_for([SURGE, ROLLBACK, unconfirmed]) == potential.MISSING
    tpl = potential.template([SURGE, ROLLBACK, PEAK], {})
    assert tpl["root_causes"][0]["missing"] == potential.MEMORY_MISSING
    assert tpl["root_causes"][0]["evidence_ids"] == ["E6", "E7", "E8"]


def test_cited_ids_follow_the_template():
    assert potential.cited([MODEL, SURGE, ROLLBACK, PEAK]) == ["E6", "E7", "E8"]
    assert potential.cited([MODEL, ROLLBACK, PEAK]) == []
