"""证据门:统计区间覆盖故障时期的分项读数作确证(v1.7.2 rc7 复盘)。

按原因拆开的互斥计数,统计区间(自上次统计重置起)覆盖了故障时期时,其余各项在整个区间里的次数就是它们在故障时期里
次数的上界。守这几条:
  · 只认 separates 的读数(CAUSE_SPLITS 登记的族、分项够多、最大一项远多于其余);
  · 统计区间的起点取这一行自己的 stats_reset,没有时取实例上最近一次统计重置(只会把区间算短,偏保守);
    起点不晚于故障开始、读数不早于故障开始;没给故障开始时区间至少 CHAIN_COVERAGE_MIN_HOURS 小时;
  · 其余各项全为 0,或用户说的是反复出现的问题、其余各项平均每天不到 CHAIN_REST_PER_DAY 次,才确证;
    旧账大头占优但其余各项不少、统计重置晚于故障开始、单次问法而其余各项不为 0,都不确证;
  · 时间吻合可以引统计重置时刻那条记录(它的对象是实例,只在这条路上免对象核对),也可以引另一次取数的时间吻合实测;
  · 只有合计冲突数、没有分项的读数走不了这条路,照旧只能交潜在根因;
  · breakdown_proof 给出按这个组合核对过证据门的(读数, 重置记录),退回提示照着它写。
"""
from common.evidence import grounding, readings
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8021 冲突计数"
AT = "2026-12-16 14:05:00"
DB = "datname=orders"
ROW = "datname=orders，confl_snapshot=412，confl_lock=3，confl_bufferpin=0，confl_deadlock=0"
ZERO_REST = "datname=orders，confl_snapshot=412，confl_lock=0，confl_bufferpin=0，confl_deadlock=0"
OLD_BULK = "datname=orders，confl_snapshot=5000，confl_lock=400，confl_bufferpin=0，confl_deadlock=0"
RESET = "2026-12-07 06:53:00"             # 读数前约 9.3 天
MONTH_AGO = "2026-11-16 14:05:00"         # 读数前 30 天
WINDOW = {"mode": "window", "begin": "2026-12-16 13:50:00", "end": "2026-12-16 14:30:00"}
NO_BEGIN = {"mode": "current"}
RECURRING_Q = "这几天备库上的报表查询老是被取消，帮我看看原因"
SINGLE_Q = "备库上今天下午那次报表查询被取消了，帮我看看原因"
CHAIN = "confirm_check.chain_closed_ids"
TIME = "confirm_check.time_match_ids"


def _row(eid, value=412, row=ROW, metric="confl_snapshot", obj=DB, ts=AT):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：%s 的 %s = %s（整行：%s）" % (ts, obj, metric, value, row),
                        category=ENTRY, metric=metric, value=value, objects=(obj,), ts=ts)


def _reset(ts=RESET, eid="E9"):
    return EvidenceItem(eid, "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % ts,
                        category="变更概况", metric=readings.RESET_METRIC, value=ts, objects=("实例",), ts=ts)


def _timely(eid="E5", ts="2026-12-16 14:03:00"):
    return EvidenceItem(eid, "triage.replication", "备库上的查询 %s 起陆续被取消" % ts[-8:-3], category="replication",
                        metric="canceled_queries", value=17, objects=(DB,), ts=ts)


def _ledger(*items, window=None, query=RECURRING_Q):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                          query_text=query, eval_window=dict(WINDOW if window is None else window))


def _root(eid, timed=("E9",), obj=DB):
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": obj, "title": "备库回放冲突取消查询", "evidence_ids": [eid],
        "confirm_check": {"exists_ids": [eid], "time_match_ids": list(timed), "magnitude_ids": [eid],
                          "chain_closed_ids": [eid]}}]}).confirmed_root_causes()[0]


def _errors(root, ledger):
    return list(grounding.proof_errors(root, ledger))


def _fields(root, ledger):
    return [field for field, _ in _errors(root, ledger)]


def _covers(item, ledger):
    return readings.covers_fault_period(item, ledger.items, str(ledger.eval_window.get("begin") or ""), ledger.query_text)


# ── 能确证的 ──────────────────────────────────────────────────────

def test_a_recurring_problem_with_a_rare_rest_closes_with_the_reset_record_as_time_match():
    reading, reset = _row("E2"), _reset()
    ledger = _ledger(reading, reset)
    assert readings.separates(reading) and _covers(reading, ledger)
    assert _errors(_root("E2"), ledger) == [], "其余 3 次摊在 9.3 天里,每天不到一次;时间吻合引统计重置那条记录"
    assert grounding.breakdown_proof(ledger) == (reading, reset)
    assert _errors(_root("E2"), _ledger(reading, reset, window=NO_BEGIN)) == [], "没给故障开始时,区间够一天也算覆盖"


def test_another_timely_measurement_also_carries_the_time_match():
    reading = _row("E2", row=ROW + "，stats_reset=" + RESET)
    ledger = _ledger(reading, _timely())
    assert _errors(_root("E2", timed=("E5",)), ledger) == [], "这一行自己带 stats_reset,时间吻合另引一条实测"
    assert grounding.breakdown_proof(ledger) is None, "台账里没有统计重置那条记录时不给现成组合"


def test_all_other_items_zero_closes_even_for_a_single_incident():
    reading = _row("E2", row=ZERO_REST)
    assert _errors(_root("E2"), _ledger(reading, _reset(), query=SINGLE_Q)) == []


def test_the_rows_own_reset_wins_over_the_instance_wide_one():
    reading = _row("E2", row=ROW + "，stats_reset=2026-12-16 14:00:00")
    ledger = _ledger(reading, _reset())
    assert readings.coverage_start(reading, ledger.items) == "2026-12-16 14:00:00"
    assert not _covers(reading, ledger), "这一行自己的重置晚于故障开始,实例上那次更早也不算"
    bare = _row("E2")
    assert readings.coverage_start(bare, [bare, _reset()]) == RESET, "行里没带时用实例上最近一次"


# ── 不能确证的 ────────────────────────────────────────────────────

def test_an_old_bulk_with_a_recent_minority_is_not_confirmed():
    reading = _row("E2", 5000, row=OLD_BULK)
    ledger = _ledger(reading, _reset(MONTH_AGO), _timely())
    assert readings.separates(reading), "5000 对 400 仍算分项悬殊"
    assert not _covers(reading, ledger), "其余 400 次摊在 30 天里,每天十几次:近期可能正是少数那一类"
    assert CHAIN in _fields(_root("E2"), ledger)
    assert CHAIN in _fields(_root("E2", timed=("E5",)), ledger)
    assert grounding.breakdown_proof(ledger) is None


def test_a_reset_after_the_fault_began_does_not_cover():
    after = _reset("2026-12-16 14:00:00")
    reading = _row("E2", row=ZERO_REST)
    ledger = _ledger(reading, after, _timely())
    assert not _covers(reading, ledger), "统计重置晚于故障开始,覆盖不住故障时期,其余各项为 0 也不算"
    assert CHAIN in _fields(_root("E2", timed=("E5",)), ledger)
    assert grounding.breakdown_proof(ledger) is None
    early = _row("E2", row=ZERO_REST, ts="2026-12-16 13:40:00")
    assert not _covers(early, _ledger(early, _reset())), "读数早于故障开始"


def test_a_single_incident_with_other_items_nonzero_is_not_confirmed():
    reading = _row("E2")
    ledger = _ledger(reading, _reset(), _timely(), query=SINGLE_Q)
    assert not _covers(reading, ledger), "单次的问法:那一次可能就是其余各项里的某一次"
    assert CHAIN in _fields(_root("E2", timed=("E5",)), ledger)
    assert grounding.breakdown_proof(ledger) is None


def test_without_a_fault_start_the_span_must_reach_a_day():
    reading = _row("E2", row=ZERO_REST)
    short = _ledger(reading, _reset("2026-12-15 18:05:00"), window=NO_BEGIN)
    assert not _covers(reading, short), "20 小时"
    assert CHAIN in _fields(_root("E2"), short)


def test_the_rest_must_average_below_the_daily_limit():
    ten_days = "2026-12-06 14:05:00"
    at_limit = _row("E2", row="datname=orders，confl_snapshot=412，confl_lock=10，confl_bufferpin=0，confl_deadlock=0")
    below = _row("E2", row="datname=orders，confl_snapshot=412，confl_lock=9，confl_bufferpin=0，confl_deadlock=0")
    assert not _covers(at_limit, _ledger(at_limit, _reset(ten_days))), "10 天 10 次:每天一次,不算少"
    assert _covers(below, _ledger(below, _reset(ten_days)))


def test_unregistered_families_do_not_take_this_path():
    for metric, value, row in (("tup_returned", 9000000, "datname=orders，tup_returned=9000000，tup_fetched=3000，tup_inserted=10"),
                               ("blks_hit", 990000, "datname=orders，blks_read=0，blks_hit=990000，blk_read_time=0")):
        reading = _row("E2", value, row=row, metric=metric)
        ledger = _ledger(reading, _reset())
        assert not readings.separates(reading) and not _covers(reading, ledger), metric
        assert CHAIN in _fields(_root("E2"), ledger), metric
        assert grounding.breakdown_proof(ledger) is None, metric


def test_a_total_conflicts_count_without_parts_stays_potential():
    total = "datname=orders，numbackends=12，xact_commit=88000，xact_rollback=40，conflicts=415，deadlocks=0，temp_files=0"
    reading = _row("E2", 415, row=total, metric="conflicts")
    for ledger in (_ledger(reading, _reset(), _timely()), _ledger(reading, _reset(), _timely(), query=SINGLE_Q)):
        assert not readings.separates(reading) and not _covers(reading, ledger), "只有合计、没有分项:排除不了别的原因"
        assert CHAIN in _fields(_root("E2"), ledger)
        assert CHAIN in _fields(_root("E2", timed=("E5",)), ledger)
        assert grounding.breakdown_proof(ledger) is None


def test_the_reset_record_stands_in_for_time_only_on_this_path():
    reading = _row("E2", 5000, row=OLD_BULK)
    errors = _errors(_root("E2"), _ledger(reading, _reset(MONTH_AGO)))
    fields = [field for field, _ in errors]
    assert TIME in fields, "覆盖不住时,统计重置时刻早于故障时段,不算时间吻合"
    assert any(text.startswith(grounding.CROSS_OBJECT) for _field, text in errors), "也不免对象核对"
    covered = _errors(_root("E2"), _ledger(_row("E2"), _reset()))
    assert not any(text.startswith(grounding.CROSS_OBJECT) for _field, text in covered)


def test_one_reading_still_cannot_carry_all_four_conditions_for_a_single_incident():
    """v1.7.7 P3 起:问总体主因 / 反复出现的问题时,这一行累计分项本身可以承担时段依据(见
    test_gate_cumulative_scope_units);问到某一次事件时,照旧要另引统计重置那条或另一次取数。"""
    reading, sibling = _row("E2", row=ZERO_REST), _row("E3", 0, row=ZERO_REST, metric="confl_lock")
    ledger = _ledger(reading, sibling, _reset(), query=SINGLE_Q)
    assert CHAIN in _fields(_root("E2", timed=("E2",)), ledger), "时间也只引用这条读数本身"
    assert CHAIN in _fields(_root("E2", timed=("E3",)), ledger), "同一次取数的另一列不算另一条实测"
    assert _fields(_root("E2"), ledger) == [], "引了统计重置那条照旧能确证"
    overall = _ledger(_row("E2"), _row("E3", 3, metric="confl_lock"), _reset())
    assert _fields(_root("E2", timed=("E2",)), overall) == [], "问的是反复出现的问题:累计分项本身就是时段依据"


def test_a_reading_of_another_object_does_not_close():
    other = _row("E2", row=ROW.replace("orders", "reports"), obj="datname=reports")
    assert "primary_object" in _fields(_root("E2"), _ledger(other, _reset()))


def test_switching_it_off_disables_this_path(monkeypatch):
    monkeypatch.setattr(grounding, "SEPARATES_CLOSES_CHAIN", False)
    reading = _row("E2")
    ledger = _ledger(reading, _reset())
    assert CHAIN in _fields(_root("E2"), ledger)
    assert grounding.breakdown_proof(ledger) is None


def test_recurring_phrasing_and_constants():
    for text in (RECURRING_Q, "报表查询经常被取消", "每天晚上都会被取消", "最近几天反复出现"):
        assert readings.RECURRING.search(text), text
    for text in (SINGLE_Q, "刚才 14 点那个查询被取消了", "下午两点出过一次"):
        assert not readings.RECURRING.search(text), text
    assert readings.CHAIN_COVERAGE_MIN_HOURS == 24 and readings.CHAIN_REST_PER_DAY == 1
