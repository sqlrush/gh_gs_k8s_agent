"""单次类指标的前后时段对比(common/evidence/per_run.py,readings.moment_lines,v1.7.3 rc9)。

守这几条:
  · 同一语句的单次类指标(avg_* / 平均 / 每次)在两个不重叠时段各一条:读数口径给并列对比句
    「前一时段 x → 后一时段 y，约 n 倍」,按时段先后排,倍数由代码算、保留 1 位小数,不再写「各写各的时刻，不拼成一句」;
  · 指标名带时间单位(_ms、(毫秒))时补单位,没有的只写数字;端点挨着不算重叠;
  · 两段重叠、单点读数(没写起止)、累计计数和总量(calls 这类)、读数为 0、倍数不足 0.1 的,照旧逐个时刻列出;
  · 对比句是替换原来那一行,同一对读数不比原来那一行长(素材字节不增)。
样例的对象、编号与数值都是虚构的。
"""
from common.evidence import per_run, readings
from common.evidence.ledger import EvidenceItem

OLD_NOTE = "各写各的时刻，不拼成一句"


def _span(eid, value, begin, end, metric="avg_ms", obj="1234567"):
    summary = "评估时段 %s – %s，Top SQL（时段增量）：%s 的 %s = %s" % (begin, end, obj, metric, value)
    return EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-topsql span --by time", "kind": "measured",
                                   "category": "Top SQL（时段增量）", "metric": metric, "value": value,
                                   "objects": [obj], "summary": summary, "confirmed": True, "ts": end})


def _point(eid, value, ts, metric="avg_ms"):
    return EvidenceItem.from_dict({"id": eid, "source": "record:gaussdb-topsql", "kind": "measured",
                                   "category": "Top SQL（时段增量）", "metric": metric, "value": value,
                                   "objects": ["1234567"], "summary": "此刻，1234567 的 %s = %s" % (metric, value),
                                   "confirmed": True, "ts": ts})


BEFORE = _span("E7", 1.2, "2030-01-01 08:00:00", "2030-01-01 11:00:00")
AFTER = _span("E9", 3.0, "2030-01-02 08:00:00", "2030-01-02 10:10:00")


def test_two_disjoint_periods_give_one_side_by_side_sentence_with_the_ratio():
    lines = readings.moment_lines([AFTER, BEFORE])
    assert lines == ["- Top SQL（时段增量） 1234567 的 avg_ms：前一时段 1.2 ms（E7） → 后一时段 3.0 ms（E9），约 2.5 倍；"
                     "分别止于 2030-01-01 11:00:00、2030-01-02 10:10:00。"]
    assert OLD_NOTE not in lines[0]


def test_ratio_keeps_one_decimal_and_units_follow_the_metric_name():
    early = _span("E1", 2.0, "2030-01-01 08:00", "2030-01-01 09:00", metric="平均耗时(毫秒)")
    late = _span("E2", 6.2, "2030-01-01 09:00", "2030-01-01 10:00", metric="平均耗时(毫秒)")   # 端点挨着不算重叠
    assert per_run.pair([late, early]) == (early, late)
    assert per_run.ratio(early, late) == "3.1" and per_run.shown(early) == "2.0 ms"
    rows = _span("E3", 40, "2030-01-01 08:00", "2030-01-01 09:00", metric="rows_per_call")
    assert per_run.is_per_run(rows) and per_run.shown(rows) == "40"


def test_overlapping_periods_and_point_readings_keep_the_per_moment_listing():
    overlap = _span("E8", 3.0, "2030-01-01 10:00:00", "2030-01-01 12:00:00")
    for rows in ([BEFORE, overlap], [_point("E1", 1.2, "2030-01-02 09:00:00"), _point("E2", 3.0, "2030-01-02 10:00:00")]):
        lines = readings.moment_lines(rows)
        assert len(lines) == 1 and OLD_NOTE in lines[0] and "前一时段" not in lines[0]


def test_totals_and_counts_keep_their_rules():
    calls = [_span("E1", 4000, "2030-01-01 08:00:00", "2030-01-01 11:00:00", metric="calls"),
             _span("E2", 3000, "2030-01-02 08:00:00", "2030-01-02 10:10:00", metric="calls")]
    total = [_span("E3", 900.5, "2030-01-01 08:00:00", "2030-01-01 11:00:00", metric="total_sec"),
             _span("E4", 2900.5, "2030-01-02 08:00:00", "2030-01-02 10:10:00", metric="total_sec")]
    for rows in (calls, total):
        lines = readings.moment_lines(rows)
        assert len(lines) == 1 and OLD_NOTE in lines[0] and "倍" not in lines[0]


def test_zero_and_tiny_ratios_are_not_compared():
    zero = _span("E1", 0, "2030-01-01 08:00:00", "2030-01-01 11:00:00")
    tiny = _span("E2", 0.01, "2030-01-02 08:00:00", "2030-01-02 10:10:00")
    assert per_run.pair([zero, AFTER]) is None
    assert per_run.pair([BEFORE, tiny]) is None
    assert per_run.pair([BEFORE, AFTER, _span("E5", 2.0, "2030-01-03 08:00", "2030-01-03 09:00")]) is None


def test_the_sentence_replaces_the_old_line_without_growing_the_material():
    old = "- Top SQL（时段增量） 1234567 的 avg_ms：%s 为 1.2（E7）；%s 为 3.0（E9）。各写各的时刻，不拼成一句，也不写成时段。" % (
        BEFORE.ts, AFTER.ts)
    (line,) = readings.moment_lines([BEFORE, AFTER])
    assert len(line.encode("utf-8")) <= len(old.encode("utf-8"))
