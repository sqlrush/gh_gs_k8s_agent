"""证据门:白名单同一行按原因分项的计数作因果闭环(v1.7.2 rc7 收紧)。

守这几条:
  · 只认 readings.CHAIN_FAMILIES(= cumulative.CAUSE_SPLITS)登记的族;最大一项不少于 CHAIN_MIN_TOP,同一行同族
    至少 CHAIN_MIN_PARTS 项,且不少于其余各项之和的 CHAIN_DOMINANCE 倍;
  · 累计值可能是旧账:增长这条路要故障时段内确实主要是它在增长 —— 同一行时段内前后两次读数之间主要是它在增加
    (两行各带的 stats_reset 不同时不比),或这一行自己的 stats_reset 就在故障时段前后、早于读数,
    且读数在时段内取(最晚到结束后 CHAIN_READ_GRACE_MINUTES 分钟);别的库的重置、变更概况里各库最晚的那次重置都不算;
    只有一次累计读数、又走不了统计区间覆盖那条路(见 test_gate_coverage_units.py)时不闭环;
  · 还要另有一条时间吻合的实测,不能是这条读数本身,也不能出自同一次取数;
  · 对象不同、时间对不上时照样退回;
  · 退回说明只在台账里真有分项悬殊的读数时才提这条路,文字不写具体场景;
  · 开关 grounding.SEPARATES_CLOSES_CHAIN 关掉时,这一条和 rc6 一样(不看分项,退回说明逐字相同);
  · 写作素材的「远多于其余各项」提示用自己的 DOMINANCE,不受这个开关影响。
"""
from common.evidence import grounding, readings
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8021 冲突计数"
AT = "2026-12-16 14:05:00"
LATER = "2026-12-16 14:20:00"
DB = "datname=orders"
GOOD_ROW = "datname=orders，confl_snapshot=520，confl_lock=3，confl_bufferpin=2"
GREW_ROW = "datname=orders，confl_snapshot=540，confl_lock=3，confl_bufferpin=2"
WINDOW = {"mode": "window", "begin": "2026-12-16 13:50:00", "end": "2026-12-16 14:30:00"}
CHAIN = "confirm_check.chain_closed_ids"
RC6_CHAIN_MESSAGE = "需要将该对象和实际症状连起来的实测记录"      # rc6 的退回说明原文


def _row(eid, metric, value, row=GOOD_ROW, obj=DB, ts=AT):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：%s 的 %s = %s（整行：%s）" % (ts, obj, metric, value, row),
                        category=ENTRY, metric=metric, value=value, objects=(obj,), ts=ts)


def _later(eid="E7", row=GREW_ROW, obj=DB, value=540):
    return _row(eid, "confl_snapshot", value, row=row, obj=obj, ts=LATER)


def _timely(eid="E5", ts="2026-12-16 14:03:00"):
    return EvidenceItem(eid, "triage.replication", "备库上的查询 %s 起陆续被取消" % ts[-8:-3], category="replication",
                        metric="canceled_queries", value=17, objects=(DB,), ts=ts)


def _reset(ts):
    """变更概况里的统计重置时刻:各库 stats_reset 里最晚的一个,不说明某个库自己什么时候重置。"""
    return EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % ts,
                        category="变更概况", metric=readings.RESET_METRIC, value=ts, objects=("实例",), ts=ts)


def _reset_row(reset, row=GOOD_ROW):
    """整行带上这个库自己的 stats_reset。"""
    return row + "，stats_reset=" + reset


RECENT = "2026-12-16 13:30:00"          # 故障时段(13:50 起)开始前 20 分钟


QUERY = "备库上的报表查询老被取消，帮我看看原因"
SINGLE = "备库上今天下午那次报表查询被取消了，帮我看看原因"     # 单次的问法:统计区间覆盖那条路不确证


def _ledger(*items, window=None, query=QUERY):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                          query_text=query, eval_window=dict(window or WINDOW))


def _root(eid, timed=("E5",), obj=DB):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": obj, "title": "备库回放冲突取消查询", "evidence_ids": [eid],
        "confirm_check": {"exists_ids": [eid], "time_match_ids": list(timed), "magnitude_ids": [eid],
                          "chain_closed_ids": [eid]}}]}).confirmed_root_causes()[0]


def _errors(root, ledger):
    return list(grounding.proof_errors(root, ledger))


def _fields(root, ledger):
    return [field for field, _ in _errors(root, ledger)]


# ── 能闭环的 ──────────────────────────────────────────────────────

def test_a_dominant_item_that_kept_growing_in_the_window_closes_the_chain():
    reading = _row("E2", "confl_snapshot", 520)
    assert readings.separates(reading)
    assert _errors(_root("E2"), _ledger(reading, _later(), _timely())) == []


def test_the_rows_own_reset_right_before_the_window_also_shows_the_count_is_recent():
    reading = _row("E2", "confl_snapshot", 520, row=_reset_row(RECENT))
    assert _errors(_root("E2"), _ledger(reading, _timely())) == []
    late = _row("E2", "confl_snapshot", 520, row=_reset_row(RECENT), ts="2026-12-16 14:55:00")
    assert _errors(_root("E2"), _ledger(late, _timely())) == [], "时段结束后 CHAIN_READ_GRACE_MINUTES 分钟内取的也算"


# ── 不能闭环的 ────────────────────────────────────────────────────

def test_a_single_cumulative_reading_may_be_old_and_does_not_close():
    reading = _row("E2", "confl_snapshot", 520)
    assert CHAIN in _fields(_root("E2"), _ledger(reading, _timely()))
    weeks_ago = _row("E2", "confl_snapshot", 520, row=_reset_row("2026-11-20 08:00:00"))
    assert CHAIN in _fields(_root("E2"), _ledger(weeks_ago, _timely(), query=SINGLE)), \
        "几周前重置的、问的是单次:那一次可能就是其余各项里的某一次"


def test_only_the_same_rows_reset_counts_not_another_database_or_the_instance_wide_one():
    reading = _row("E2", "confl_snapshot", 520)
    assert CHAIN in _fields(_root("E2"), _ledger(reading, _timely(), _reset(RECENT))), \
        "变更概况的重置时刻是各库里最晚的一次,可能是别的库"
    other_db = _row("E3", "confl_snapshot", 4, obj="datname=testdb",
                    row=_reset_row(RECENT, "datname=testdb，confl_snapshot=4，confl_lock=0，confl_bufferpin=0"))
    assert CHAIN in _fields(_root("E2"), _ledger(reading, other_db, _timely())), "别的库刚重置过,不说明这个库"


def test_a_reset_after_the_reading_or_a_reading_long_after_the_window_does_not_close():
    after_reading = _row("E2", "confl_snapshot", 520, row=_reset_row("2026-12-16 14:20:00"), ts="2026-12-16 13:55:00")
    assert CHAIN in _fields(_root("E2"), _ledger(after_reading, _timely())), "重置晚于读数"
    read_late = _row("E2", "confl_snapshot", 520, row=_reset_row("2026-12-16 14:20:00"), ts="2026-12-16 20:00:00")
    assert CHAIN in _fields(_root("E2"), _ledger(read_late, _timely())), "读数在时段结束很久以后才取"
    just_late = _row("E2", "confl_snapshot", 520, row=_reset_row(RECENT), ts="2026-12-16 15:05:00")
    assert CHAIN in _fields(_root("E2"), _ledger(just_late, _timely())), "超过结束后 30 分钟"
    no_begin = {"mode": "window", "begin": "", "end": "2026-12-16 14:30:00"}
    reading = _row("E2", "confl_snapshot", 520, row=_reset_row(RECENT))
    assert CHAIN in _fields(_root("E2"), _ledger(reading, _timely(), window=no_begin)), "没给时段开始时不走重置这条路"


def test_an_old_dominant_item_does_not_close_when_another_item_is_the_one_growing():
    reading = _row("E2", "confl_snapshot", 520)
    lock_grew = _later(row="datname=orders，confl_snapshot=520，confl_lock=9，confl_bufferpin=2", value=520)
    assert CHAIN in _fields(_root("E2"), _ledger(reading, lock_grew, _timely()))
    reset_between = _later(row="datname=orders，confl_snapshot=12，confl_lock=0，confl_bufferpin=0", value=12)
    assert CHAIN in _fields(_root("E2"), _ledger(reading, reset_between, _timely())), "中间重置过的不能比"
    before = _row("E2", "confl_snapshot", 520, row=_reset_row("2026-12-01 08:00:00"))
    reset_and_grew = _later(row=_reset_row("2026-12-16 14:10:00", GREW_ROW))
    assert CHAIN in _fields(_root("E2"), _ledger(before, reset_and_grew, _timely(), query=SINGLE)), \
        "两行的 stats_reset 不同:中间重置过,重置后的值再大也不能比"


def test_one_reading_cannot_carry_all_four_conditions():
    reading, sibling = _row("E2", "confl_snapshot", 520), _row("E3", "confl_lock", 3)
    ledger = _ledger(reading, sibling, _later(), _timely())
    assert CHAIN in _fields(_root("E2", timed=("E2",)), ledger), "时间也只引用这条读数本身"
    assert CHAIN in _fields(_root("E2", timed=("E3",)), ledger), "同一次取数的另一列不算另一条实测"


def test_small_totals_and_too_few_parts_do_not_close():
    for row, value in (("datname=orders，confl_snapshot=12，confl_lock=1，confl_bufferpin=0", 12),
                       ("datname=orders，confl_snapshot=10，confl_lock=0，confl_bufferpin=0", 10),
                       ("datname=orders，confl_snapshot=520，confl_lock=3", 520)):
        reading = _row("E2", "confl_snapshot", value, row=row)
        assert not readings.separates(reading), row
        recent = _row("E2", "confl_snapshot", value, row=_reset_row(RECENT, row))
        assert CHAIN in _fields(_root("E2"), _ledger(recent, _timely())), row


def test_unlisted_families_do_not_close_even_when_lopsided():
    samples = (("blks_hit", 990000, "datname=orders，blks_read=9000，blks_hit=990000"),
               ("temp_bytes", 8000000, "datname=orders，temp_files=40，temp_bytes=8000000"),
               ("xact_commit", 500000, "datname=orders，xact_commit=500000，xact_rollback=120"),
               ("tup_returned", 9000000, "datname=orders，tup_returned=9000000，tup_fetched=3000，tup_inserted=10"),
               ("buffers_alloc", 900000, "datname=orders，buffers_checkpoint=50，buffers_clean=10，buffers_backend=20，"
                                         "buffers_alloc=900000"),
               ("buffers_backend", 90000, "datname=orders，buffers_checkpoint=50，buffers_clean=10，buffers_backend=90000"),
               ("checkpoints_req", 800, "datname=orders，checkpoints_timed=5，checkpoints_req=800"))
    for metric, value, row in samples:
        reading = _row("E2", metric, value, row=_reset_row(RECENT, row))
        assert not readings.separates(reading), metric
        assert CHAIN in _fields(_root("E2"), _ledger(reading, _timely())), metric


def test_a_reading_of_another_object_does_not_close():
    other_row = "datname=reports，confl_snapshot=520，confl_lock=3，confl_bufferpin=2"
    reading = _row("E2", "confl_snapshot", 520, row=other_row, obj="datname=reports")
    later = _later(row="datname=reports，confl_snapshot=540，confl_lock=3，confl_bufferpin=2", obj="datname=reports")
    assert readings.separates(reading)
    assert CHAIN in _fields(_root("E2"), _ledger(reading, later, _timely()))


def test_readings_outside_the_window_do_not_close():
    reading = _row("E2", "confl_snapshot", 520)
    late = {"mode": "window", "begin": "2026-12-16 10:00:00", "end": "2026-12-16 11:00:00"}
    fields = _fields(_root("E2"), _ledger(reading, _later(), _timely(), window=late))
    assert "confirm_check.time_match_ids" in fields and CHAIN in fields


# ── 退回说明与开关 ────────────────────────────────────────────────

def test_the_rejection_mentions_the_breakdown_path_only_when_such_a_reading_exists():
    reading = _row("E2", "confl_snapshot", 520)
    (message,) = [d for f, d in _errors(_root("E2"), _ledger(reading, _timely())) if f == CHAIN]
    assert message == grounding.SEPARATES_MISSING and message.startswith(RC6_CHAIN_MESSAGE)
    assert "备库" not in grounding.SEPARATES_MISSING and "冲突" not in grounding.SEPARATES_MISSING, "不写具体场景"
    small = _row("E2", "confl_snapshot", 12, row="datname=orders，confl_snapshot=12，confl_lock=1，confl_bufferpin=0")
    (message,) = [d for f, d in _errors(_root("E2"), _ledger(small, _timely())) if f == CHAIN]
    assert message == RC6_CHAIN_MESSAGE, "台账里没有分项悬殊的读数(锁等待、慢 SQL 这类诊断)时不提这条路"


def test_switching_it_off_restores_the_rc6_gate(monkeypatch):
    monkeypatch.setattr(grounding, "SEPARATES_CLOSES_CHAIN", False)

    def _never(*_args):
        raise AssertionError("开关关掉时证据门不该再看分项")

    monkeypatch.setattr(readings, "separates", _never)
    monkeypatch.setattr(readings, "grew_in_window", _never)
    reading = _row("E2", "confl_snapshot", 520)
    chain_messages = [d for f, d in _errors(_root("E2"), _ledger(reading, _later(), _timely())) if f == CHAIN]
    assert chain_messages == [RC6_CHAIN_MESSAGE]
    linked = EvidenceItem("E6", "triage.replication", "备库回放冲突导致 14:03 起的查询被取消", category="replication",
                          metric="canceled_queries", value=17, objects=(DB,), ts="2026-12-16 14:03:00")
    assert CHAIN not in _fields(_root("E6"), _ledger(linked, _timely())), "写明因果的记录照旧能闭环"
    (line,) = readings.breakdown_lines([reading])
    assert "confl_snapshot 远多于其余各项" in line, "写作素材的分项提示不受这个开关影响"


def test_the_thresholds_are_constants():
    from common import cumulative
    assert readings.CHAIN_FAMILIES == cumulative.CAUSE_SPLITS == ("confl_",), "族清单是数据,代码不认具体场景"
    assert (readings.CHAIN_MIN_TOP, readings.CHAIN_MIN_PARTS, readings.CHAIN_DOMINANCE) == (100, 3, 10)
    assert readings.CHAIN_RESET_SLACK_HOURS == 1 and readings.CHAIN_READ_GRACE_MINUTES == 30
    assert grounding.SEPARATES_CLOSES_CHAIN is True
