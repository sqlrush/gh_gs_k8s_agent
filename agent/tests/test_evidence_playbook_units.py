"""按现象挂的领域写作要点(common/evidence/playbook.py,v1.7.2)。

钉住:只在认出「备库查询被恢复冲突取消」时给要点(原话认出,或台账里有首诊读到的这类参数);
参数现值带台账编号、没有的写「当前值本次未核对」;两类冲突各自成立的条件、「参数分不出是哪一类」、
有分项计数时按计数写、没有时按条件排可能性;方向与代价、交 DBA 评估;不点任何具体对象。
"""
import re
from dataclasses import replace

from common.evidence import playbook
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import standby_cancel

QUESTION = "备库上的报表查询隔一阵就报 canceling statement due to conflict with recovery，怎么处理"


def _ledger(items=(), query=QUESTION):
    return EvidenceLedger(ledger_id="L-1", instance_key="demo", env_summary="", eval_window={}, started_at=0.0,
                          items=tuple(items), query_text=query)


PARAMS = EvidenceItem("E4", standby_cancel.SOURCE, standby_cancel.LEAD + "hot_standby_feedback=off；"
                      "max_standby_streaming_delay=3000ms（3 秒）；max_standby_archive_delay=3000ms（3 秒）；"
                      "vacuum_defer_cleanup_age=0", category="config", metric=standby_cancel.METRIC,
                      objects=standby_cancel.PARAMS)
SHOWN = EvidenceItem("E9", "record:gaussdb-config", "此刻，参数现值：max_standby_streaming_delay 的 现值 = 3000ms",
                     metric="现值", objects=("max_standby_streaming_delay",))
WL = "record:gaussdb-whitelist run"


def _count(eid, metric, value, row):
    return EvidenceItem(eid, WL, "2026-12-16 14:05:00 那一刻，条目 #8021：datname=appdb 的 %s = %s（整行：%s）"
                        % (metric, value, row), metric=metric, value=value, objects=("datname=appdb",))


LOPSIDED = "datname=appdb，confl_snapshot=520，confl_lock=3，confl_bufferpin=0，confl_tablespace=0，confl_deadlock=0"
EVEN = "datname=appdb，confl_snapshot=40，confl_lock=30，confl_bufferpin=0，confl_tablespace=0，confl_deadlock=0"
COUNTS = _count("E12", "confl_snapshot", 40, EVEN)
SEPARATING = _count("E14", "confl_snapshot", 520, LOPSIDED)
GUESS = EvidenceItem("E13", "branch", "hot_standby_feedback 可能是 off", kind="inferred")


def _text(rules):
    return "\n".join(rules)


def test_other_questions_get_no_rules():
    assert playbook.rules(_ledger(query="主库 CPU 打满了")) == []
    assert playbook.rules(_ledger(query="")) == []


def test_recognized_from_question_or_from_triage_parameters():
    assert playbook.standby_cancel_asked(_ledger())
    assert playbook.standby_cancel_asked(_ledger([PARAMS], query="帮我看看备库"))
    assert len(playbook.rules(_ledger([PARAMS], query="帮我看看备库"))) == 4


def test_parameter_values_are_cited_by_ledger_id():
    params = playbook.rules(_ledger([PARAMS, SHOWN, GUESS]))[0]
    assert "hot_standby_feedback 为 off（见 [E4]）" in params          # (v1.7.2 rc9)读得出的值写进要点
    assert "max_standby_streaming_delay 为 3000ms（见 [E4]、[E9]）" in params
    assert "[E13]" not in params                                  # 推断不算读数
    assert "vacuum_defer_cleanup_age 为 0（见 [E4]）" in params


def test_without_reads_the_value_is_said_unchecked():
    params = playbook.rules(_ledger())[0]
    assert playbook.UNCHECKED in params and "本次读到的：" not in params
    assert "hot_standby_feedback" in params and "max_standby_streaming_delay" in params


def test_two_kinds_have_their_own_conditions_and_parameters_do_not_split_them():
    text = _text(playbook.rules(_ledger()))
    assert "持排他锁的回放操作（TRUNCATE、DROP、ALTER、VACUUM 截断表尾等）" in text
    assert "时刻要和查询被取消的时刻对得上" in text
    assert "hot_standby_feedback 关、等待上限短、备库上又有长查询时是常态" in text
    assert "参数只说明有没有发生冲突的条件，分不出是快照冲突还是锁冲突" in text
    assert "按冲突类型拆开的库级冲突计数" in text


def test_counts_decide_when_present_otherwise_rank_by_conditions():
    with_counts = _text(playbook.rules(_ledger([COUNTS])))
    assert playbook.COUNTS_SEEN % "[E12]" in with_counts and playbook.COUNTS_MISSING not in with_counts
    without = _text(playbook.rules(_ledger([PARAMS])))
    assert playbook.COUNTS_MISSING in without
    assert "开头写更可能的那一类和依据" in without
    assert "「还差」里写明缺的就是这份按冲突类型拆开的库级冲突计数" in without


def test_separating_counts_skip_the_ranking_advice():
    """计数已分出主次(与已确证的写法一致)时,不再出「没有计数时怎么排可能性」那几句。"""
    text = _text(playbook.rules(_ledger([PARAMS, COUNTS, SEPARATING])))
    assert playbook.COUNTS_SEPARATE % "[E14]" in text
    assert playbook.COUNTS_MISSING not in text and "排可能性" not in text


def test_rules_carry_no_internal_words_or_view_columns():
    text = _text(playbook.rules(_ledger([PARAMS])))
    assert not re.search(r"首诊|素材|证据门|检查码|台账|confl_|pg_stat", text)


def test_actions_put_the_application_side_first_and_leave_parameters_to_dba_review():
    actions = playbook.rules(_ledger())[-1]
    assert actions.index("长报表拆小") < actions.index("参数放最后") < actions.index("hot_standby_feedback")
    assert "挪到专门跑报表的备库" in actions and "请 DBA 评估取舍后人工执行" in actions
    assert "hot_standby_feedback 为 on 时" in actions and "主库清理被推迟、表可能膨胀" in actions
    assert "max_standby_streaming_delay / max_standby_archive_delay 越长" in actions and "备库数据滞后变大" in actions
    assert "取消只会更频繁" in actions


def test_rules_themselves_do_not_recommend_parameters_outside_the_policy():
    """这几项不在参数建议允许清单里:要点本身只写作用与代价、交 DBA 评估,守卫扫不出建议。"""
    from common import guc_policy
    for line in playbook.rules(_ledger([PARAMS, COUNTS])):
        assert guc_policy.violations(line) == [], line


def test_rules_name_no_concrete_object():
    text = _text(playbook.rules(_ledger([PARAMS, SHOWN, COUNTS])))
    assert "appdb" not in text
    assert not re.search(r"\b[a-z_]+\.[a-z_]+\b", text)          # 不出现 schema.table 这类具体对象


# ---------------------------------------------------------------- 接进写作要求(renderer 在「用户要直接动手」那几句之后追加)

def _potential(eid):
    return {"status": "potential", "root_causes": [{
        "primary_object": "datname=appdb", "title": "备库回放与查询冲突导致查询被取消", "evidence_ids": [eid],
        "missing": "还差按冲突类型拆开的库级冲突计数"}]}


def test_writing_brief_carries_the_rules_only_for_this_symptom():
    from common.evidence.renderer import render_writing_views
    from common.evidence.submission import prepare_submission
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(PARAMS, COUNTS),
                            query_text=QUESTION)
    _md, sections = render_writing_views(ledger, prepare_submission(ledger, _potential("E12")))
    assert sections, "提交应能过证据门、出写作素材"
    brief = "\n".join(sections)
    for line in playbook.rules(ledger):
        assert line in brief
    other = replace(ledger, items=(COUNTS,), query_text="主库 CPU 打满了")
    _md, sections = render_writing_views(other, prepare_submission(other, _potential("E12")))
    assert sections and playbook.STANDBY_KINDS not in "\n".join(sections)
