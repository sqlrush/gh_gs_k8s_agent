"""rc7 独立审查后写作侧的修正(v1.7.2 rc7)。

守这几条:
  · 累计计数注记只加在白名单直接读累计视图的原始行上;技能的时段增量、现场采样(topsql / slowsql 的 calls 等)不加,
    白名单按时段取数、条目或列像时段增量的也不加;
  · 申请检查的分项对比只查按原因拆开的计数族;回滚率、命中率、「a 很大而 b 接近 0」、单列阈值都放行;
  · 「代为动手」只认祈使说法,分析、解释类提问不算;
  · 知识库出处一行不断言「本轮没查过」,判断里引用了知识库条目时不出;
  · 转述事实的出处标签不在时刻的冒号处截断;超长且全是标点的事实不抛异常;
  · 兜底标题去数字按数字边界找,不从更大的数里截一段;
  · 潜在根因的缺口说明里,没有分项读数的诊断不出现分项闭环那条路。
"""
from dataclasses import replace

from common.evidence import asked, readings, relayed_facts, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import RootCause, StructuredJudgment
from common.evidence.submission import _fallback_title, drop_number
from common.wl.propose_check import breakdown_problems

WL = "record:gaussdb-whitelist run"
AT = "2026-12-16 14:05:00"
RESET = "2026-12-01 08:00:00"


def _wl(eid, metric, value, row, category="白名单条目 #8030 语句统计", scope="%s 那一刻" % AT, obj="unique_sql_id=42"):
    return EvidenceItem(eid, WL, "%s，条目 #8030：%s 的 %s = %s（整行：%s）" % (scope, obj, metric, value, row),
                        category=category, metric=metric, value=value, objects=(obj,), ts=AT)


def _skill(eid, source, metric, value, summary):
    return EvidenceItem(eid, source, summary, category="Top SQL", metric=metric, value=value,
                        objects=("unique_sql_id=42",), ts=AT)


def _reset():
    return EvidenceItem("E9", "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % RESET,
                        category="变更概况", metric=readings.RESET_METRIC, value=RESET, objects=("实例",), ts=RESET)


def _ledger(*items, query="这几天报表 SQL 越来越慢，帮我看看原因"):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                          query_text=query)


# ── 1 累计计数注记只看来源 ─────────────────────────────────────────

def test_skill_window_increments_and_live_samples_get_no_counter_note():
    period = _skill("E2", "record:gaussdb-topsql", "calls", 1200,
                    "时段 2026-12-16 13:35:00 – 2026-12-16 14:05:00，Top SQL：unique_sql_id=42 的 calls = 1200")
    sampled = _skill("E3", "record:gaussdb-slowsql", "calls", 37, "此刻（检查于 %s），慢 SQL：unique_sql_id=42 的 calls = 37" % AT)
    db_time = _skill("E4", "triage.top_sql", "db_time", 880, "近 30 分钟 unique_sql_id=42 的 db_time = 880")
    for item in (period, sampled, db_time):
        assert not readings.is_cumulative(item) and readings.counter_note(item, RESET) == "", item.source


def test_a_whitelist_read_of_a_cumulative_statement_view_is_annotated():
    row = "unique_sql_id=42，calls=880000，total_elapse_time=91000000"
    item = _wl("E2", "calls", 880000, row)
    assert readings.is_cumulative(item)
    assert readings.counter_note(item, RESET) == "（累计值，起算时刻不明，不是近几小时内的次数）", \
        "语句统计的起算与库级统计重置无关(复审后收紧,见 test_writing_rereview_fixes_units)"


def test_whitelist_window_reads_and_period_entries_are_not_cumulative():
    row = "unique_sql_id=42，calls=1200，total_elapse_time=91000"
    windowed = _wl("E2", "calls", 1200, row, scope="时段 2026-12-16 13:35:00 – 2026-12-16 14:05:00")
    period_entry = _wl("E3", "calls", 1200, row, category="白名单条目 #8031 时段增量 TopSQL")
    snapshot_diff = _wl("E4", "calls", 1200, "snap_id=7，unique_sql_id=42，calls=1200")
    for item in (windowed, period_entry, snapshot_diff):
        assert not readings.is_cumulative(item), item.summary


def test_material_does_not_annotate_or_pull_in_the_reset_for_skill_counters():
    period = _skill("E2", "record:gaussdb-topsql", "calls", 1200,
                    "时段 2026-12-16 13:35:00 – 2026-12-16 14:05:00，Top SQL：unique_sql_id=42 的 calls = 1200")
    ledger = _ledger(period, _reset())
    judgment = StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "primary_object": "unique_sql_id=42", "title": "这条报表 SQL 调用次数上升", "evidence_ids": ["E2"],
        "missing": "还差执行计划"}]})
    from common.evidence.submission import prepare_submission
    brief = renderer.render_writing_brief(ledger, prepare_submission(ledger, judgment.to_dict()))
    assert "统计重置以来" not in brief and "不是近几小时内的次数" not in brief


# ── 2 缺口说明不把分项闭环带进不相干的诊断 ─────────────────────────

def test_gaps_of_a_diagnosis_without_breakdown_readings_do_not_mention_the_breakdown_path():
    from common.evidence import grounding
    lock = EvidenceItem("E2", "triage.lock_chain", "会话 100 持锁阻塞 3 个会话，已持续 180 秒", category="lock",
                        metric="blocked", value=3, objects=("pid=100",), ts=AT)
    root = StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "primary_object": "pid=100", "title": "持锁会话阻塞", "evidence_ids": ["E2"],
        "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E2"], "magnitude_ids": ["E2"],
                          "chain_closed_ids": ["E2"]}}]}).confirmed_root_causes()[0]
    gaps = renderer.confirm_gaps(replace(root, title="持锁会话阻塞"), _ledger(lock, query="锁等待超时"))
    assert not any("分项" in g or "按原因" in g for g in gaps)
    assert grounding.SEPARATES_MISSING not in gaps


# ── 4 申请检查的分项对比 ──────────────────────────────────────────

def test_ratio_and_threshold_decides_are_not_rejected():
    for decides, cols in (
            ("回滚率 = xact_rollback/(xact_commit+xact_rollback)，超过 5% 异常", ["datname", "xact_commit", "xact_rollback"]),
            ("blks_hit/(blks_hit+blks_read) 低于 90%", ["datname", "blks_hit", "blks_read"]),
            ("idx_tup_read 很大而 idx_tup_fetch 接近 0", ["indexrelname", "idx_tup_read", "idx_tup_fetch"]),
            ("temp_bytes 超过 10GB", ["datname", "temp_files", "temp_bytes"]),
            ("confl_snapshot/(confl_snapshot+confl_lock+confl_bufferpin) 超过 90% 即快照冲突为主",
             ["datname", "confl_snapshot", "confl_lock", "confl_bufferpin"])):
        assert breakdown_problems(decides, cols) == [], decides


def test_a_cause_split_judged_by_presence_alone_is_still_rejected():
    cols = ["datname", "confl_snapshot", "confl_lock", "confl_bufferpin"]
    assert breakdown_problems("confl_snapshot 或 confl_lock 大于 0 即确认", cols)
    assert breakdown_problems("confl_snapshot 增加说明快照冲突", cols)
    assert breakdown_problems("confl_snapshot 远大于 confl_lock → 快照冲突为主；反之 → 锁冲突", cols) == []


# ── 5 代为动手只认祈使说法 ────────────────────────────────────────

def test_analysis_questions_mentioning_an_action_are_not_requests_to_act():
    for query in ("帮我看看为什么删除很慢", "请你分析一下重启后为什么变慢", "给我解释下回滚为什么这么久",
                  "什么直接导致批处理变慢", "直接告诉我为什么删除慢", "为什么会话被杀掉了"):
        assert asked.act_request_rules(query) == [], query
    for query in ("报表老被取消，直接处理掉", "帮我把 pid 123 杀掉", "你来重启一下实例", "直接把参数调大",
                  "是不是夜里的作业搞的？如果是，直接帮我把它停掉"):
        assert asked.act_request_rules(query) == [asked.ACT_FOR_ME_RULE], query


# ── 6 知识库出处一行 ──────────────────────────────────────────────

def test_the_kb_line_is_left_out_when_the_judgment_cites_knowledge_base_entries():
    ledger = _ledger(_wl("E2", "calls", 880000, "unique_sql_id=42，calls=880000"))
    plain = StructuredJudgment.from_dict({"status": "potential"})
    assert readings.KB_LINE in renderer._readings_section(ledger, {"E2"}, plain)
    for extra in ({"kb_adoption": {"adopted_rule_ids": ["GS-OPS-001"]}},
                  {"actions": [{"priority": "P1", "owner": "DBA", "text": "按规范调整", "kb_ref_id": "GS-OPS-001"}]},
                  {"investigation_trace": {"kb_hits": ["GS-OPS-001"]}}):
        judgment = StructuredJudgment.from_dict({"status": "potential", **extra})
        assert readings.KB_LINE not in renderer._readings_section(ledger, {"E2"}, judgment), extra


# ── 7 转述事实的出处标签 ──────────────────────────────────────────

def _long(head):
    return head + "；".join("表 t_%02d 扫描 %d 万行" % (n, n * 10) for n in range(1, 25))


def test_a_time_in_the_fact_is_not_cut_into_a_source_label():
    kept, _rest = relayed_facts.split(_long("技能 gaussdb-health 在 2026-12-17 10:05:00 采到 "))
    assert len(kept) > 1 and not any("10（续）" in k for k in kept), kept
    kept, _rest = relayed_facts.split(_long("gaussdb-health（2026-12-17 10:05）："))
    assert kept[1].startswith("gaussdb-health（2026-12-17 10:05）（续）："), kept[1][:40]


def test_a_long_fact_of_only_punctuation_is_dropped_without_an_error():
    kept, notes = relayed_facts.normalize(["，" * 300, "会话 pid=1 在等锁"])
    assert kept == ("会话 pid=1 在等锁",)
    assert any(reason == relayed_facts.VAGUE_REASON for _, _, reason in notes)


# ── 8 兜底标题去数字按数字边界 ────────────────────────────────────

def test_dropping_a_number_does_not_cut_into_a_larger_one():
    assert drop_number("共 130 个会话，其中 30 个在等锁", "30 个") == "共 130 个会话，其中 在等锁"
    # (v1.7.3 rc9)紧跟的单位一起去(原先留下「其中 秒在等锁」的半截词);「3.5」里的 5 照旧不动
    assert drop_number("耗时 3.5 秒，其中 5 秒在等锁", "5") == "耗时 3.5 秒，其中 在等锁"
    assert drop_number("共 130 个会话", "30") == "共 130 个会话", "只在更大的数里出现时不动"


def test_the_fallback_title_keeps_the_grounded_larger_number():
    overview = EvidenceItem(
        id="E8", source="record:gaussdb-health", category="Connections", metric="概况",
        value="共 499：active 43、idle 366、IIT 90；连接最多的应用：shop-api 170 条",
        summary="此刻（检查于 2026-12-17 16:16:39），Connections 概况：共 499：active 43、idle 366、IIT 90；"
                "连接最多的应用：shop-api 170 条", objects=("实例",), ts="2026-12-17 16:16:39")
    rc = RootCause(title="shop-api 共 170 条连接，其中 70 条长期停在 idle in transaction", app_view="", db_mechanism="",
                   primary_object="shop-api", evidence_ids=("E8",))
    fixed = _fallback_title(rc, _ledger(overview, query="新起的服务连不上库"))
    assert "170 条" in fixed and "70 条长期" not in fixed and " 1连接" not in fixed, fixed
