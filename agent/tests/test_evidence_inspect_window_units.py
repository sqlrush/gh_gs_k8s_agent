"""证据门 · 巡检档引用库外实测的时间窗(inspect.off_window,v1.7.0 设计 §3.7 第 5 条的补充)。

钉住:变化槽的库外事实(平台参数修改历史、任务、操作日志、备份)说的是故障之前平台上做过什么,可以早于时间窗起点,
最多 7 天;晚于时间窗终点仍不能用;非变化类的库外来源(告警、监控……)早于起点照旧不能用。放宽的天数与巡检充分性检查
共用一处(common/inspect/sufficiency.py 的 CHANGE_LOOKBACK),证据门不另设常量。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import inspect_gate  # noqa: E402
from common.evidence.gate import validate  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.inspect import sufficiency  # noqa: E402

BEGIN, END = "2030-01-03 08:00:00", "2030-01-03 12:00:00"


def _api(eid, source, metric, ts):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": "inspect", "metric": metric,
                                   "value": {"api": source[4:], "count": 1, "rows": []}, "objects": [],
                                   "summary": "取到 1 条：示例记录", "confirmed": True, "ts": ts})


def _ledger(*items):
    sql = EvidenceItem.from_dict({"id": "E9", "source": "record:gaussdb-health", "kind": "measured", "category": "Overview",
                                  "metric": "概况", "value": "x", "objects": ["实例"], "summary": "此刻，概况：示例",
                                  "confirmed": True, "ts": "2030-01-03 11:00:00"})
    return EvidenceLedger(ledger_id="L-w", instance_key="k", env_summary="示例实例", items=(*items, sql), query_text="例行巡检",
                          inspect={"session_id": "s", "window": {"begin": BEGIN, "end": END}})


def _judgment(eid):
    return StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P2", "title": "示例", "impact": "示例", "action": "复查 `示例记录`", "evidence_ids": [eid, "E9"]}]})


def _off(item):
    ledger = _ledger(item)
    rules = {v.rule for v in validate(ledger, _judgment(item.id)).violations}
    return bool(inspect_gate.window_errors(ledger, _judgment(item.id))), "inspect.off_window" in rules


def test_change_slot_fact_two_days_before_the_window_can_be_cited():
    operation = _api("E1", "api:api.tpops.audit.operations", "change", "2030-01-01 10:00:00")
    assert _off(operation) == (False, False)
    for source in ("api:api.gaussdb.config.change_history", "api:api.gaussdb.task.list", "api:api.gaussdb.backup.list"):
        assert _off(_api("E1", source, "change", "2030-01-01 10:00:00")) == (False, False), source


def test_change_slot_fact_eight_days_before_the_window_is_rejected():
    assert _off(_api("E1", "api:api.tpops.audit.operations", "change", "2029-12-26 07:00:00")) == (True, True)


def test_change_slot_fact_after_the_window_is_rejected():
    assert _off(_api("E1", "api:api.tpops.audit.operations", "change", "2030-01-03 13:00:00")) == (True, True)


def test_other_platform_facts_before_the_window_are_still_rejected():
    assert _off(_api("E1", "api:api.tpops.alarm.records", "phenomenon", "2030-01-01 10:00:00")) == (True, True)


def test_the_lookback_is_shared_with_the_sufficiency_check():
    assert sufficiency.CHANGE_LOOKBACK.days == 7
    early = _api("E1", "api:api.tpops.audit.operations", "change", "2029-12-27 08:00:00")    # 恰好 7 天
    assert _off(early) == (False, False)
    assert sufficiency.outside_window([early], BEGIN, END) == ()
