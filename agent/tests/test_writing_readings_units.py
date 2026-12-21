"""写作素材的读数口径与处置、确定程度的写作要求(v1.7.2 rc7)。

守这几条:
  · 累计计数(自统计重置以来)在素材里跟着起算时刻的注记,统计重置时刻不进禁提;没取到起算时刻时也注明不能写成时段内次数;
  · 「读数口径」一节:同一行同一族分项并排(悬殊时点出主要来源)、同一读数多个时刻各列各的(停在整数不动时点出像上限)、
    白名单结果只列了前几行时不许相加当合计、出处只能写本轮执行过的白名单条目;没有要交代的口径时素材不变;
  · 写作要求:处置写成「谁 + 做什么 + 代价」、有据性、确定程度跟着实测走;骨架不再要求「实测依据：/还差：」标签子项;
  · 预检没通过的申请在写作要求里如实交代;申请检查要求 String / DateTime 参数带引号、同一族计数的判读写成分项对比。
"""
import pathlib
from dataclasses import replace

from common import cumulative
from common.evidence import readings, wl_proposals
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import (CERTAINTY_RULE, DISPOSAL_RULE, GROUNDING_RULE, render_writing_brief,
                                      render_writing_views)
from common.evidence.submission import prepare_submission
from common.wl import sqlparse
from common.wl.propose_check import ProposedParam, breakdown_problems, explanation_problems, structure_problems

AGENT = pathlib.Path(__file__).resolve().parents[1]
WL = "record:gaussdb-whitelist run"
ENTRY = "白名单条目 #8021 冲突计数"
AT = "2026-12-16 14:05:00"
RESET = "2026-12-10 08:00:00"
ROW = ("datname=orders，confl_snapshot=520，confl_lock=3，confl_bufferpin=0，confl_tablespace=0，confl_deadlock=0")


def _row(eid, metric, value, ts=AT, obj="datname=orders", row=ROW, category=ENTRY):
    return EvidenceItem(eid, WL, "%s 那一刻，条目 #8021：%s 的 %s = %s（整行：%s）" % (ts, obj, metric, value, row),
                        category=category, metric=metric, value=value, objects=(obj,), ts=ts)


def _overview(eid, rows, ts=AT, category=ENTRY):
    return EvidenceItem(eid, WL, "%s 那一刻，%s：结果 %s 行" % (ts, category, rows), category=category,
                        metric=readings.WL_OVERVIEW, value=rows, objects=("实例",), ts=ts)


def _reset(eid="E9", ts=RESET):
    return EvidenceItem(eid, "record:gaussdb-changes", "统计重置那一刻，变更概况：实例 的 统计重置时刻 = %s" % ts,
                        category="变更概况", metric=readings.RESET_METRIC, value=ts, objects=("实例",), ts=ts)


def _ledger(*items, **kw):
    return EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=tuple(items),
                          query_text="备库上的报表查询老被取消，帮我看看原因", **kw)


def _potential(eid="E2", obj="datname=orders"):
    return {"status": "potential", "root_causes": [{
        "primary_object": obj, "title": "备库回放与查询冲突导致查询被取消", "evidence_ids": [eid],
        "missing": "还差被取消的查询与冲突时刻的逐次对应"}]}


# ── 共用的计数列定义 ──────────────────────────────────────────────

def test_counter_columns_and_families():
    assert cumulative.is_counter("confl_snapshot") and cumulative.is_counter("xact_rollback")
    assert not cumulative.is_counter("datname") and not cumulative.is_counter("max_connections")
    assert cumulative.family("confl_snapshot") == "confl_" and cumulative.family("datname") == ""
    fams = cumulative.families(["datname", "confl_snapshot", "confl_lock", "xact_commit", "confl_snapshot"])
    assert fams == {"confl_": ["confl_snapshot", "confl_lock"]}, "只有一项的族不算分项"


# ── 累计计数的起算时刻 ────────────────────────────────────────────

def test_counter_note_carries_the_rows_own_reset_time_and_span():
    own = _row("E2", "confl_snapshot", 520, row=ROW + "，stats_reset=" + RESET)
    note = readings.counter_note(own, "")
    assert note == "（自 %s 统计重置以来的累计值，约 6.3 天，不是近几小时内的次数）" % RESET
    assert readings.counter_note(_reset(), RESET) == "", "不是累计计数不加注记"
    recent = _row("E2", "confl_snapshot", 520, row=ROW + "，stats_reset=2026-12-16 12:05:00")
    assert readings.counter_note(recent, RESET) == "（自 2026-12-16 12:05:00 统计重置以来的累计值，约 2.0 小时）", \
        "重置得近时只写跨度;行里自己的重置时刻优先于实例上的"


def test_the_instance_wide_reset_only_bounds_a_database_counter_from_one_side():
    reset, ids = readings.stats_reset([_reset(), _row("E2", "confl_snapshot", 520)])
    assert (reset, ids) == (RESET, ("E9",))
    note = readings.counter_note(_row("E2", "confl_snapshot", 520), reset)
    assert note == "（累计值，起算不晚于 %s（实例上最近一次统计重置），至少约 6.3 天，不是近几小时内的次数）" % RESET, \
        "变更概况的重置时刻是各库里最晚的一次:这个库只会更早起算"
    assert readings.uses_instance_reset(_row("E2", "confl_snapshot", 520), reset)
    recent = readings.counter_note(_row("E2", "confl_snapshot", 520), "2026-12-16 12:05:00")
    assert recent == "（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）", "跨度短时说不清,不写成几小时内"
    assert not readings.uses_instance_reset(_row("E2", "confl_snapshot", 520), "2026-12-16 12:05:00")


def test_counter_note_without_a_reset_time_still_forbids_a_window_reading():
    note = readings.counter_note(_row("E2", "confl_snapshot", 520), "")
    assert note == "（自统计重置以来的累计值，起算时刻本次没有取到，不是近几小时内的次数）"
    already = EvidenceItem("E3", "skill", "自统计重置以来回滚 12 次", metric="回滚次数", value=12)
    assert readings.counter_note(already, "") == "", "摘要已注明起算口径的不重复注记"


def test_a_rows_stats_reset_belongs_to_that_row_only_and_the_instance_reset_takes_the_latest():
    row = "datname=orders，xact_rollback=12，stats_reset=2026-12-12 09:30:00"
    item = _row("E2", "xact_rollback", 12, row=row)
    assert readings.stats_reset([item]) == ("", ()), "白名单行里的 stats_reset 不当实例上的重置时刻"
    assert readings.row_reset(item) == "2026-12-12 09:30:00"
    reset, ids = readings.stats_reset([_reset("E8", "2026-12-01 00:00:00"), _reset("E9")])
    assert (reset, ids) == (RESET, ("E9",))


# ── 读数口径一节 ──────────────────────────────────────────────────

def test_breakdown_points_out_a_dominant_item_and_stays_neutral_otherwise():
    (line,) = readings.breakdown_lines([_row("E2", "confl_snapshot", 520), _row("E3", "confl_lock", 3)])
    assert "白名单条目 #8021（datname=orders，%s）同一行的分项（都是累计值）：confl_snapshot=520、confl_lock=3" % AT in line
    assert "confl_snapshot 远多于其余各项，据此写主要来源" in line and "排除其余方向" in line and "合计" not in line
    even = "datname=orders，confl_snapshot=40，confl_lock=30"
    (line,) = readings.breakdown_lines([_row("E2", "confl_snapshot", 40, row=even)])
    assert "远多于" not in line, "差得不悬殊时只并排列出,不替写作者下结论"


def test_same_reading_at_two_moments_is_listed_per_moment_and_a_flat_integer_hints_a_limit():
    early = replace(_row("E2", "active", 100, row="usename=app，active=100"), ts="2026-12-16 14:05:00")
    late = replace(_row("E5", "active", 100, row="usename=app，active=100"), ts="2026-12-16 14:20:00")
    (line,) = readings.moment_lines([early, late])
    assert "2026-12-16 14:05:00 为 100（E2）；2026-12-16 14:20:00 为 100（E5）" in line
    assert "各写各的时刻，不拼成一句" in line and "像是触到了某个上限" in line and "写成「可能触到了上限」" in line
    moved = replace(late, value=137)
    (line,) = readings.moment_lines([early, moved])
    assert "上限" not in line
    third = replace(late, id="E7", ts="2026-12-16 14:35:00")
    (line,) = readings.moment_lines([early, late, third])
    assert "写成「很可能触到了上限」" in line, "三个时刻都不动时说得更肯定"
    small = [replace(it, value=30) for it in (early, late)]
    assert "上限" not in readings.moment_lines(small)[0], "不像上限的小整数不点"
    assert readings.moment_lines([early]) == [], "只取过一次的读数不出这一行"


def test_a_counter_read_twice_gives_the_increment_instead_of_a_limit_hint():
    early = _row("E2", "confl_snapshot", 64)
    later = replace(_row("E5", "confl_snapshot", 64), ts="2026-12-16 14:20:00")
    (line,) = readings.moment_lines([early, later])
    assert "前后读数相同，%s 到 2026-12-16 14:20:00 之间没有新增" % AT in line and "上限" not in line
    (line,) = readings.moment_lines([early, replace(later, value=90)])
    assert "之间还在增加，引用时把前后两次读数都写出来" in line and "新增 26" not in line, "不替写作者算差值"
    (line,) = readings.moment_lines([early, replace(later, value=3)])
    assert "中间多半重置过统计，不能拿来比" in line


def test_partial_rows_and_sources_are_stated():
    rows = [_row("E2", "confl_snapshot", 520), _row("E4", "confl_snapshot", 7, obj="datname=report")]
    items = [_overview("E1", 12), *rows]
    (line,) = readings.partial_rows_lines(rows, items)
    assert "结果共 12 行，素材只列出其中 2 行" in line and "不要把列出的几行相加当合计" in line
    assert readings.partial_rows_lines(rows, [_overview("E1", 2), *rows]) == []
    (src,) = readings.source_line(items, True)
    assert "本轮执行过的白名单条目只有：%s" % ENTRY in src
    assert readings.source_line([], True) == ["- 本轮没有执行过白名单条目：正文不要把任何读数写成出自某个白名单条目。"]
    assert readings.source_line([], False) == []
    assert readings.section_lines([], [], False) == [], "没有要交代的口径时素材不变"


# ── 进写作素材 ────────────────────────────────────────────────────

def _brief(ledger, judgment=None):
    sub = prepare_submission(ledger, judgment or _potential())
    assert sub.result.ok, sub.result.violations
    return sub, render_writing_brief(ledger, sub)


def test_material_annotates_counters_lists_the_breakdown_and_keeps_the_reset_out_of_the_ban_list():
    ledger = _ledger(_overview("E1", 12), _row("E2", "confl_snapshot", 520), _row("E3", "confl_lock", 3), _reset(),
                     timeline=({"ts": RESET, "summary": "统计信息重置时间点"},))
    _sub, brief = _brief(ledger)
    assert "confl_snapshot = 520" in brief and "起算不晚于 %s（实例上最近一次统计重置）" % RESET in brief
    assert readings.SECTION_TITLE in brief and "confl_snapshot 远多于其余各项" in brief
    assert "本轮执行过的白名单条目只有：%s" % ENTRY in brief and "结果共 12 行" in brief
    ban = brief.split("### 正文禁提", 1)[1] if "### 正文禁提" in brief else ""
    assert RESET[:16] not in ban, "统计重置时刻是读数口径,不能列进禁提"
    gauge = EvidenceItem("E5", "triage.replication", "备库回放延迟 14:05 升高到 35 秒", category="replication",
                         metric="replay_lag_s", value=35, objects=("备库",), ts=AT)
    _sub, plain = _brief(replace(ledger, items=ledger.items + (gauge,)), _potential("E5", "备库"))
    assert RESET[:16] in plain.split("### 正文禁提", 1)[1], "没引累计计数时照旧:与根因无关的事件进禁提"


def test_material_without_counters_or_whitelist_only_states_the_knowledge_base_source():
    item = EvidenceItem("E1", "triage.replication", "备库回放延迟 14:05 起升高到 35 秒", category="replication",
                        metric="replay_lag_s", value=35, objects=("备库",), ts="14:05")
    _sub, brief = _brief(_ledger(item), _potential("E1", "备库"))
    section = brief.split(readings.SECTION_TITLE, 1)[1].split("###", 1)[0].strip().splitlines()
    assert section == readings.kb_line({}), "只剩知识库出处一行"
    assert "累计值" not in brief and "从何时起算" in brief
    hits = {"rules": [{"id": "GS-OPS-001", "title": "某条规范"}]}
    assert readings.kb_line(hits) == [] and readings.section_lines([], [], False, kb_hits=hits) == [], \
        "取到过知识库条目、又没有别的口径时不出这一节"


def test_potential_instructions_carry_the_writing_rules_without_label_sub_items():
    _sub, brief = _brief(_ledger(_overview("E1", 1), _row("E2", "confl_snapshot", 520)))
    for rule in (CERTAINTY_RULE, DISPOSAL_RULE, GROUNDING_RULE):
        assert rule in brief
    assert "不拆成「实测依据：」「还差：」「配置依据：」这类标签子项" in brief
    assert "「做完后复查：」" in brief and "缩进的子项" not in brief
    assert "当前值本次未核对" in DISPOSAL_RULE and "需人工执行" in DISPOSAL_RULE
    # (v1.7.2 rc9 二轮)断开会话的回滚与重跑代价挪到 playbook.SESSION_END,要结束会话或根因是长事务时才出
    assert "不相加当合计" in GROUNDING_RULE and "从何时起算" in GROUNDING_RULE
    assert "被实测排除的方向" in CERTAINTY_RULE


def test_a_failed_precheck_is_explained_in_the_instructions():
    entry = wl_proposals.entry_of({"proposal_id": "P-20261216-3f9a2c", "sql": "SELECT 1", "answer_block": "",
                                   "precheck": {"status": "failed", "detail": "syntax error at or near \"14\""}})
    ledger = _ledger(_overview("E1", 1), _row("E2", "confl_snapshot", 520), wl_proposals=(entry,))
    (rule,) = wl_proposals.precheck_rules(ledger)
    assert "P-20261216-3f9a2c" in rule and "syntax error" in rule and "不要写成导入后就能判断" in rule
    sub = prepare_submission(ledger, _potential())
    _md, sections = render_writing_views(ledger, sub)
    assert rule in sections[1]
    passed = replace(ledger, wl_proposals=(dict(entry, precheck={"status": "passed", "detail": ""}),))
    assert wl_proposals.precheck_rules(passed) == []


# ── 申请检查 ─────────────────────────────────────────────────────

def test_datetime_parameters_must_be_quoted():
    sql = "SELECT xact_rollback FROM pg_stat_database WHERE stats_reset > {{since}} LIMIT 10"
    params = [ProposedParam("since", "DateTime", "起算时刻", "2026-12-16 14:00:00")]
    problems = structure_problems(sql, sqlparse.parse(sql), params, "postgres")
    assert any("DateTime 参数要写成 '{{since}}'" in p for p in problems)
    quoted = sql.replace("{{since}}", "'{{since}}'")
    assert not any("单引号" in p for p in structure_problems(quoted, sqlparse.parse(quoted), params, "postgres"))


def test_decides_over_a_counter_family_must_compare_the_items():
    cols = ["datname", "confl_snapshot", "confl_lock"]
    assert breakdown_problems("confl_snapshot 或 confl_lock 大于 0 即确认", cols)
    assert breakdown_problems("confl_snapshot 增加说明快照冲突", cols)
    assert breakdown_problems("confl_snapshot 远大于 confl_lock → 快照冲突为主；反之 → 锁冲突", cols) == []
    assert breakdown_problems("confl_snapshot 与 confl_lock 对比，看谁占大头", cols) == []
    assert breakdown_problems("rolconnlimit 小于当前连接数即触顶", ["rolname", "rolconnlimit"]) == []
    sql = "SELECT datname, confl_snapshot, confl_lock FROM pg_stat_database_conflicts"
    found = explanation_problems("看备库各类冲突取消次数", "备库查询被取消属于哪一类冲突还不清楚",
                                 "confl_snapshot 大于 0 即确认", "潜在根因可以收成一个", sqlparse.parse(sql))
    assert any("分项对比" in p for p in found)


# ── 提示词与产品用语 ──────────────────────────────────────────────

def test_agents_md_states_how_to_judge_readings():
    text = (AGENT / "AGENTS.md").read_text(encoding="utf-8")
    assert "**读数怎么下判断**" in text and "先怀疑触到了某个上限" in text and "先用 gaussdb-config 读出它的当前值" in text
    assert "不凭名字推断它在做什么" in text and "写成分项对比" in text and "按报错改好 SQL 再申请一次" in text
    assert "被排除的不再列" in text


def test_new_modules_carry_no_test_only_words():
    for rel in ("common/cumulative.py", "common/evidence/readings.py"):
        text = (AGENT / rel).read_text(encoding="utf-8")
        assert not any(word in text for word in ("评测", "mock", "题号")), rel


# ── rc6 判语补充(只读、出处、模板说法、确定程度、申请可执行性)──────────────

JOB_LINE = ("- **定时作业**（pg_job，共 1 个）：job_nightly（作业 7419，orders 库，属主 ops）：周期 sysdate + 1；"
            "上次 2026-12-16 03:27:34 开始、2026-12-16 03:29:05 结束")


def test_a_job_known_only_by_name_is_not_inferred():
    (line,) = readings.job_lines([JOB_LINE])
    assert "job_nightly" in line and "不凭名字推断它做什么" in line and "不认定它就是用户说的" in line
    assert readings.job_lines([JOB_LINE, "job_nightly 的 what=CALL purge_tmp()"]) == [], "取到了执行内容就不点"
    assert readings.job_lines(["备库回放延迟 35 秒"]) == []


def test_knowledge_base_source_line_only_without_hits():
    assert readings.kb_line({}) == readings.kb_line(None) == [readings.KB_LINE]
    assert "只写本素材里列出的知识库条目" in readings.KB_LINE and "本轮没有取到" not in readings.KB_LINE, \
        "不断言本轮没查过知识库(模型可能另用 kb.py 查到并采纳)"
    assert readings.kb_line({"rules": [{"id": "GS-OPS-001"}]}) == [] and readings.kb_line({}, cited=True) == []


def test_a_request_to_act_gets_the_read_only_rule():
    from common.evidence import asked
    for query in ("备库报表老被取消，直接处理掉", "帮我把 pid 123 杀掉", "你直接把那个会话 kill 掉"):
        assert asked.act_request_rules(query) == [asked.ACT_FOR_ME_RULE], query
    for query in ("帮我看看原因", "帮我看下执行计划", "什么直接导致批处理变慢", "帮我看看为什么处理变慢",
                  "备库报表老被取消，能不能直接处理掉？"):
        assert asked.act_request_rules(query) == [], query
    ledger = replace(_ledger(_overview("E1", 1), _row("E2", "confl_snapshot", 520)), query_text="报表老被取消，直接处理掉")
    _md, sections = render_writing_views(ledger, prepare_submission(ledger, _potential()))
    assert asked.ACT_FOR_ME_RULE in sections[1] and "不会代为执行任何改动" in asked.ACT_FOR_ME_RULE


def _confirmed(eid):
    from common.evidence.schema import StructuredJudgment
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "primary_object": "datname=orders", "title": "备库回放冲突取消查询", "evidence_ids": [eid],
        "confirm_check": {"exists_ids": [eid], "time_match_ids": [eid], "magnitude_ids": [eid],
                          "chain_closed_ids": [eid]}}]}).confirmed_root_causes()[0]


def test_only_the_dominant_item_of_a_lopsided_row_counts_as_separating():
    # 证据门怎么用这条读数(另一条时间吻合的实测、对象、族清单、开关)见 test_gate_separating_reading_units.py
    dominant, minor = _row("E2", "confl_snapshot", 520), _row("E3", "confl_lock", 3)
    assert readings.separates(dominant) and not readings.separates(minor)
    even = _row("E4", "confl_snapshot", 40, row="datname=orders，confl_snapshot=40，confl_lock=30")
    assert not readings.separates(even), "差得不悬殊的分项排除不了别的方向"


def test_cross_object_rejection_names_the_record():
    from common.evidence import grounding
    other = EvidenceItem("E7", WL, "会话 139870 的事务已持续 258 秒", category=ENTRY, metric="xact_sec", value=258,
                         objects=("pid=139870",), ts=AT)
    root = replace(_confirmed("E2"), evidence_ids=("E2", "E7"))
    root = replace(root, confirm_check=replace(root.confirm_check, exists_ids=("E2", "E7")))
    found = [d for f, d in grounding.proof_errors(root, _ledger(_row("E2", "confl_snapshot", 520), other))
             if d.startswith(grounding.CROSS_OBJECT)]
    assert found and "E7 的对象是 pid=139870" in found[0] and "别的对象的读数放进 evidence_ids" in found[0]


def test_material_wording_has_no_gate_or_enum_terms():
    from common.evidence import brief_prose, relayed_facts
    from common.evidence.renderer import FALLBACK_TITLE, GAPS_TITLE
    from common.triage.knowledge import MANUAL_TITLE
    _sub, brief = _brief(_ledger(_overview("E1", 1), _row("E2", "confl_snapshot", 520)))
    assert GAPS_TITLE.strip() in brief
    gaps = next(line for line in brief.splitlines() if line.startswith(GAPS_TITLE))
    assert not any(word in gaps for word in ("存在性", "时间吻合", "量级贡献", "因果闭环", "证据门"))
    assert "需要且" not in "".join(brief_prose.APPROVAL_TEXT.values())
    assert "条件后备" not in FALLBACK_TITLE + MANUAL_TITLE and "证据门" not in relayed_facts.HEADING
    assert brief_prose.naturalize(["- P0 止血", "  执行人=DBA", "  审批=执行前要经审批"]) == [
        "- P0 止血", "  这一步由DBA负责，执行前要经审批。"]


def test_proposals_avoid_exec_db_bound_functions_and_ledger_ids():
    sql = "SELECT datname, confl_snapshot, confl_lock FROM pg_stat_database_conflicts WHERE datname = current_database()"
    problems = structure_problems(sql, sqlparse.parse(sql), [], "postgres")
    assert any("不要用 current_database()" in p for p in problems)
    fixed = sql.replace("current_database()", "'{{db_name}}'")
    params = [ProposedParam("db_name", "String", "库名", "orders")]
    assert not any("current_database" in p for p in structure_problems(fixed, sqlparse.parse(fixed), params, "postgres"))
    found = explanation_problems("看备库各类冲突取消次数", "备库查询被取消的类型还不清楚（E7、E35）",
                                 "confl_snapshot 远大于 confl_lock 即快照冲突为主", "潜在根因可以收成一个", sqlparse.parse(sql))
    assert any("不要写台账编号（E7 这类）" in p for p in found)
    assert not any("台账编号" in p for p in explanation_problems(
        "看备库各类冲突取消次数", "备库查询被取消的类型还不清楚", "confl_snapshot 远大于 confl_lock 即快照冲突为主",
        "潜在根因可以收成一个", sqlparse.parse(sql)))


def test_agents_md_states_when_a_separating_reading_closes_the_chain():
    text = (AGENT / "AGENTS.md").read_text(encoding="utf-8")
    start = text.index("白名单同一行按原因分项的计数里某一项远多于其余各项")
    sentence = text[start:text.index("。", start)]
    assert "故障时段内确实主要是它在增长" in sentence and "并有另一条同一对象的实测与时间吻合" in sentence
    assert "统计区间（自统计重置起）覆盖了故障时期" in sentence and "时间吻合引统计重置时刻那条记录" in sentence
    assert "这时不必再为逐次对应去申请" in sentence and "哪一次现象对应哪一次计数放进下一步" in sentence
    assert "只有合计、没有分项的读数不适用" in sentence, "合计数不能单凭统计区间覆盖就确证"
    assert sentence.endswith("时可能是旧账，按潜在根因交"), "两种情形之外照旧按潜在根因交,不泛泛鼓励交已确证"
    for case in ("其余各项不少", "统计重置晚于故障开始", "用户说的是单次而其余各项不为 0"):
        assert case in sentence, case
    assert "备库" not in sentence and "按已确证提交" not in sentence
