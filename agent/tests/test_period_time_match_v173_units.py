"""时段读数的时间吻合按「与所问窗口有重叠」判(common/evidence/period_match.py,grounding._timely,v1.7.3 rc9)。

守这几条:
  · 摘要写明起止(年月日 时:分)、终点就是读数 ts 的时段:与所问窗口严格相交就算时间吻合(终点晚于窗口终点也算);
  · 时段整个在窗口外(前一天的基线)、只在端点上挨着窗口的,仍判不吻合;
  · 摘要里另写着「所问 …」那一段时,按 ts 认出实际评估的时段,不拿所问时段充数;
  · 只有钟点、没有日期的时段不认;单点读数(此刻)照旧按 ts 比;窗口是 now 时照旧都算;
  · 时段长于 PERIOD_MAX_SPAN(6 小时)的不按重叠判(一天以上的累计时段和任何窗口都重叠),退回只比终点;恰好 6 小时的仍按重叠。
样例的对象、编号与数值都是虚构的。
"""
from common.evidence import grounding, period_match
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import RootCause

WINDOW = {"begin": "2026-03-02 08:00:00", "end": "2026-03-02 10:20:00", "mode": "window"}
TIME_GAP = "需要表明该现象发生时间或持续区间的实测记录"


def _item(eid, summary, ts, metric="calls", value=5000):
    return EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-topsql span", "kind": "measured",
                                   "category": "Top SQL（时段增量）", "metric": metric, "value": value,
                                   "objects": ["1234567"], "ts": ts, "summary": summary})


COVERING = _item("E8", "评估时段 2026-03-02 07:05:00 – 2026-03-02 10:20:50（所问 2026-03-02 08:00:00 – 2026-03-02 10:20:00），"
                       "Top SQL（时段增量）：1234567 的 calls = 5000", "2026-03-02 10:20:50")
BASELINE = _item("E9", "评估时段 2026-03-01 07:05:00 – 2026-03-01 11:05:00（所问 2026-03-01 08:00:00 – 2026-03-01 10:20:00），"
                       "Top SQL（时段增量）：1234567 的 calls = 4000", "2026-03-01 11:05:00")
ADJACENT = _item("E10", "评估时段 2026-03-02 10:20:00 – 2026-03-02 11:00:00，Top SQL（时段增量）：1234567 的 calls = 900",
                 "2026-03-02 11:00:00")                  # 起点正好是窗口终点:只挨着,不算重叠
ASKED_ONLY = _item("E11", "评估时段 2026-03-02 05:00:00 – 2026-03-02 07:30:00（所问 2026-03-02 08:00:00 – 2026-03-02 10:20:00），"
                          "Top SQL（时段增量）：1234567 的 calls = 700", "2026-03-02 07:30:00")
CLOCK_ONLY = _item("E12", "评估时段 07:05 – 10:21，Top SQL（时段增量）：1234567 的 calls = 600", "2026-03-02 10:21:00")
NOW_POINT = _item("E13", "此刻（检查于 2026-03-02 10:40:00），条目 #9001：s1.t_demo 的 n = 3", "2026-03-02 10:40:00", "n", 3)


def _ledger(*items, window=None):
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="今天上午 1234567 变慢",
                          items=tuple(items), eval_window=dict(window or WINDOW))


def test_a_period_covering_the_window_matches_even_if_its_end_is_later():
    ledger = _ledger(COVERING)
    assert not grounding._in_window(COVERING.ts, ledger.eval_window)        # 只比终点时判不吻合(原来的口径)
    assert period_match.overlaps(COVERING, WINDOW) and grounding._timely(COVERING, ledger)


def test_periods_outside_or_only_touching_the_window_still_do_not_match():
    for item in (BASELINE, ADJACENT):
        assert not period_match.overlaps(item, WINDOW)
        assert not grounding._timely(item, _ledger(item))


def test_the_evaluated_period_is_found_by_its_end_not_the_asked_one():
    assert period_match.span(ASKED_ONLY)[1].strftime("%H:%M") == "07:30"
    assert not grounding._timely(ASKED_ONLY, _ledger(ASKED_ONLY))


def test_clock_only_periods_and_point_readings_keep_the_old_rule():
    assert period_match.span(CLOCK_ONLY) is None and not grounding._timely(CLOCK_ONLY, _ledger(CLOCK_ONLY))
    assert period_match.span(NOW_POINT) is None and not grounding._timely(NOW_POINT, _ledger(NOW_POINT))
    now = {"begin": "now", "end": "now", "mode": "now"}
    assert not period_match.overlaps(COVERING, now) and grounding._timely(NOW_POINT, _ledger(NOW_POINT, window=now))


def _time_errors(*cited):
    ids = [it.id for it in cited]
    root = RootCause.from_dict({"title": "语句 1234567 调用次数翻倍", "primary_object": "1234567", "evidence_ids": ids,
                                "confirm_check": {"exists_ids": ids, "time_match_ids": ids, "magnitude_ids": ids,
                                                  "chain_closed_ids": ids}})
    return [d for f, d in grounding.proof_errors(root, _ledger(COVERING, BASELINE)) if f == "confirm_check.time_match_ids"]


def test_the_gate_accepts_the_covering_period_and_rejects_the_baseline_alone():
    assert _time_errors(COVERING) == []
    assert _time_errors(BASELINE) == [TIME_GAP]


DAY_LONG = _item("E14", "评估时段 2026-03-01 10:00:00 – 2026-03-02 10:30:00，Top SQL（时段增量）：1234567 的 calls = 90000",
                 "2026-03-02 10:30:00")                  # 一天多的累计时段:和窗口重叠,但超过上限
SIX_HOURS = _item("E15", "评估时段 2026-03-02 04:30:00 – 2026-03-02 10:30:00，Top SQL（时段增量）：1234567 的 calls = 8000",
                  "2026-03-02 10:30:00")                 # 恰好 6 小时:不超过上限


def test_periods_longer_than_the_cap_fall_back_to_the_end_time_rule():
    assert period_match.PERIOD_MAX_SPAN.total_seconds() == 6 * 3600
    assert period_match.span(DAY_LONG) is not None and not period_match.overlaps(DAY_LONG, WINDOW)
    assert not grounding._timely(DAY_LONG, _ledger(DAY_LONG))
    root = RootCause.from_dict({"title": "语句 1234567 调用次数翻倍", "primary_object": "1234567", "evidence_ids": ["E14"],
                                "confirm_check": {"exists_ids": ["E14"], "time_match_ids": ["E14"], "magnitude_ids": ["E14"],
                                                  "chain_closed_ids": ["E14"]}})
    errors = [d for f, d in grounding.proof_errors(root, _ledger(DAY_LONG)) if f == "confirm_check.time_match_ids"]
    assert errors == [TIME_GAP]


def test_periods_within_the_cap_still_match_by_overlap():
    for item in (SIX_HOURS, COVERING):
        assert period_match.overlaps(item, WINDOW) and grounding._timely(item, _ledger(item))
