"""rc7 第二轮复审后写作侧的修正(v1.7.2 rc7)。

守这几条:
  · 累计计数的注记只写这列计数自己那个视图的起算时刻:库级计数用这一行的 stats_reset,只有实例上的(各库里最晚的)
    重置时刻时只写「不晚于」「至少」;后台写计数只认自己那行的 stats_reset;语句统计、表统计不拉库级重置时刻,
    注明起算时刻不明;条目名带「近一小时」「最近」这类时段词的不加注;
  · 「代为动手」要祈使框架加动作词,发问和陈述过去的事都不算;
  · 申请检查里「哪一项最大」「远大于其余各项」「哪个多」这类说法算分项对比;
  · 兜底标题去数字时,时刻里的分钟、日期里的月日不算独立的数。
证据门走统计重置那条路的修正在 test_gate_separating_reading_units.py。
"""
from common import cumulative
from common.evidence import asked, readings, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import drop_number, prepare_submission
from common.wl.propose_check import breakdown_problems

WL = "record:gaussdb-whitelist run"
AT = "2026-12-17 14:05:00"
OLD_RESET = "2026-12-01 23:41:00"          # 读数前约 15.6 天
NEAR_RESET = "2026-12-17 11:35:00"         # 读数前 2.5 小时


def _wl(eid, metric, value, row, category="白名单条目 #8030 语句统计", obj="unique_sql_id=42"):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8030：%s 的 %s = %s（整行：%s）" % (AT, obj, metric, value, row),
                        category=category, metric=metric, value=value, objects=(obj,), ts=AT)


def _instance_reset(ts):
    return EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % ts,
                        category="变更概况", metric=readings.RESET_METRIC, value=ts, objects=("实例",), ts=ts)


UNKNOWN = "（累计值，起算时刻不明，不是近几小时内的次数）"
NOT_TAKEN = "（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）"


# ── 累计计数的起算时刻按视图分 ────────────────────────────────────

def test_counters_are_classified_by_the_view_they_start_counting_from():
    for col in ("xact_commit", "xact_rollback", "blks_read", "blks_hit", "tup_returned", "conflicts", "confl_snapshot",
                "temp_bytes", "temp_files", "deadlocks"):
        assert cumulative.reset_scope(col) == cumulative.SCOPE_DATABASE, col
    for col in ("buffers_alloc", "buffers_backend", "checkpoints_timed", "checkpoints_req", "maxwritten_clean"):
        assert cumulative.reset_scope(col) == cumulative.SCOPE_BGWRITER, col
    for col in ("calls", "total_time", "db_time", "cpu_time", "n_calls", "total_elapse_time", "seq_scan",
                "heap_blks_read", "idx_tup_fetch", "n_tup_ins", "datname"):
        assert cumulative.reset_scope(col) == "", col


def test_statement_counters_never_borrow_the_database_reset_time():
    calls = _wl("E2", "calls", 5000, "unique_sql_id=42，calls=5000，db_time=88000")
    for reset in (OLD_RESET, NEAR_RESET, ""):
        assert readings.counter_note(calls, reset) == UNKNOWN, reset
        assert not readings.uses_instance_reset(calls, reset)
    with_reset = _wl("E3", "calls", 5000, "unique_sql_id=42，calls=5000，stats_reset=%s" % NEAR_RESET)
    assert readings.counter_note(with_reset, NEAR_RESET) == UNKNOWN, "行里的 stats_reset 也不是语句统计的起算点"


def test_bgwriter_counters_only_take_their_own_reset():
    plain = _wl("E2", "buffers_backend", 90000, "buffers_checkpoint=50，buffers_clean=10，buffers_backend=90000",
                category="白名单条目 #8040 后台写", obj="实例")
    assert readings.counter_note(plain, OLD_RESET) == NOT_TAKEN, "库级重置时刻与后台写无关"
    assert not readings.uses_instance_reset(plain, OLD_RESET)
    own = _wl("E3", "buffers_backend", 90000, "buffers_backend=90000，buffers_alloc=120000，stats_reset=%s" % NEAR_RESET,
              category="白名单条目 #8040 后台写", obj="实例")
    assert readings.counter_note(own, OLD_RESET) == "（自 %s 统计重置以来的累计值，约 2.5 小时）" % NEAR_RESET


def test_a_row_mixing_views_does_not_lend_its_stats_reset():
    mixed = _wl("E2", "xact_commit", 700, "datname=orders，xact_commit=700，calls=5000，stats_reset=%s" % NEAR_RESET,
                category="白名单条目 #8050 库与语句", obj="datname=orders")
    assert readings.row_reset(mixed) == "", "行里混着语句统计的计数,分不清 stats_reset 是谁的"


def test_a_database_counter_with_only_the_instance_reset_gets_a_lower_bound():
    rollback = _wl("E2", "xact_rollback", 12, "datname=orders，xact_commit=700，xact_rollback=12",
                   category="白名单条目 #8004 库级统计", obj="datname=orders")
    assert readings.counter_note(rollback, OLD_RESET) == (
        "（累计值，起算不晚于 %s（实例上最近一次统计重置），至少约 15.6 天，不是近几小时内的次数）" % OLD_RESET)
    assert readings.counter_note(rollback, NEAR_RESET) == NOT_TAKEN, "2.5 小时前的实例重置不说明这个库的计数只有 2.5 小时"


def test_entries_named_after_a_recent_period_are_not_cumulative():
    row = "unique_sql_id=42，calls=5000，db_time=88000"
    for name in ("近一小时语句统计", "最近 30 分钟 Top SQL", "每分钟调用次数", "今日执行次数", "recent statements"):
        item = _wl("E2", "calls", 5000, row, category="白名单条目 #8031 %s" % name)
        assert not readings.is_cumulative(item) and readings.counter_note(item, OLD_RESET) == "", name


def test_material_for_a_statement_counter_has_no_reset_span():
    calls = _wl("E2", "calls", 5000, "unique_sql_id=42，calls=5000，db_time=88000")
    ledger = EvidenceLedger("20261217-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(calls, _instance_reset(NEAR_RESET)),
                            query_text="这条报表 SQL 最近越来越慢，帮我看看原因")
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "primary_object": "unique_sql_id=42", "title": "这条报表 SQL 调用次数多", "evidence_ids": ["E2"],
        "missing": "还差执行计划"}]})
    brief = renderer.render_writing_brief(ledger, prepare_submission(ledger, judgment.to_dict()))
    assert UNKNOWN in brief and "约 2.5 小时" not in brief and "统计重置以来的累计值，约" not in brief


# ── 代为动手 ──────────────────────────────────────────────────────

def test_questions_and_past_events_are_not_requests_to_act():
    for query in ("直接重启会不会有影响？", "能直接回滚吗？", "昨天有人直接重启了数据库，之后就变慢了",
                  "应用直接断开了连接，为什么", "清理掉的数据还能恢复吗"):
        assert asked.act_request_rules(query) == [], query


def test_imperative_requests_with_a_frame_are_requests_to_act():
    for query in ("请帮我终止 pid 4242 的会话", "帮我 kill 掉阻塞的会话", "你帮我改一下 work_mem 吧", "麻烦把慢 SQL 停掉",
                  "帮我看看为什么删除很慢，然后直接处理掉"):
        assert asked.act_request_rules(query) == [asked.ACT_FOR_ME_RULE], query


# ── 申请检查的分项对比 ────────────────────────────────────────────

def test_ranking_and_against_the_rest_wordings_count_as_a_comparison():
    cols = ["datname", "confl_snapshot", "confl_lock", "confl_bufferpin"]
    for decides in ("看 confl_snapshot、confl_lock、confl_bufferpin 哪一项最大",
                    "confl_snapshot 远大于其余各项 → 快照冲突为主",
                    "confl_snapshot 和 confl_lock 哪个多就是哪类冲突"):
        assert breakdown_problems(decides, cols) == [], decides
    assert breakdown_problems("confl_snapshot 或 confl_lock 大于 0 即确认", cols), "只看有无的照旧退回"


# ── 兜底标题去数字 ────────────────────────────────────────────────

def test_minutes_in_a_time_and_parts_of_a_date_are_not_separate_numbers():
    # (v1.7.3 rc9)紧跟的量词一起去:原先留下「起 个会话」这类半截词
    assert drop_number("2026-12-17 10:30 起 30 个会话", "30") == "2026-12-17 10:30 起 会话"
    assert drop_number("2026-12-17 起 12 个会话", "12") == "2026-12-17 起 会话"
    assert drop_number("10:30 起持续", "30") == "10:30 起持续", "只出现在时刻里时不动"
    assert drop_number("等锁 30：其中 5 个超时", "30") == "等锁 ：其中 5 个超时", "冒号后面不是数字时,冒号前的数照样能去"
    assert drop_number("共 130 个会话，其中 30 个在等锁", "30 个") == "共 130 个会话，其中 在等锁", "上一轮的数字边界照旧"


def test_dropping_a_number_takes_its_comparison_word_and_unit_along():
    """(v1.7.3 rc9)只去数字会留下「超 被」「timeout= 取消」「秒」「以上」这类半截词:比较词、等号、单位、量词一起去。"""
    title = "单次执行超 30 秒被 job_user 的 demo_timeout=30 取消"
    once = drop_number(title, "30")
    assert once == "单次执行被 job_user 的 demo_timeout=30 取消"
    assert drop_number(once, "30") == "单次执行被 job_user 的 demo_timeout 取消"
    assert drop_number("单次执行超 30s 被取消", "30s") == "单次执行 被取消"
    assert drop_number("CPU 85% 以上", "85") == "CPU"
    assert drop_number("耗时约 2.4ms 涨到 6.6ms", "6.6") == "耗时约 2.4ms"
    assert drop_number("超时 30 次", "30") == "超时", "「超时」不是比较词「超」"
    assert drop_number("耗时 30 sessions", "30") == "耗时 sessions", "英文单词开头的 s 不当单位"
