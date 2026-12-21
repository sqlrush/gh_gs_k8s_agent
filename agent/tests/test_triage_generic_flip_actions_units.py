"""计划突变且通用计划在倾斜列上低估时的处置候选(common/triage/plan_actions.py,v1.7.3 rc8)。

机制(通用):统计收集后缓存计划重建,通用计划不看绑定值,倾斜列上按平均值估行,连接方式翻面。计划证据(sqltune
ledgerfacts)里同时有「计划变化」与「通用计划估算」两句实测时,首诊给:
  · P0 止血:语句级 SQL PATCH 绑 use_cplan(语句号只取计划证据记下的编号);计划证据里有 plan_cache_mode 的读数时
    (证据门要求调参处置的参数出现在所挂根因的实测里),另给应用账号级 plan_cache_mode = force_custom_plan,两条二选一
    (账号只取同一语句长语句读数里的数据库账号,取不到写「应用账号」;新连接生效,提醒重连);
    都由 DBA 走紧急变更审批后人工执行,并写明手工 ANALYZE 只能当权宜;
  · P1 根治方向:固化计划、倾斜取值不走通用计划、必要时核实补索引、计划变化监控。
少一句实测不给;不给调大超时、全局关嵌套循环、关自动分析这类处置。名字、语句号、读数都是合成的。
"""
from common import guc_policy
from common.evidence import EvidenceItem, EvidenceLedger
from common.evidence import action_policy, grounding
from common.evidence.corrections import action_step
from common.evidence.renderer import _format_action_brief
from common.evidence.schema import ActionItem
from common.skillrecord import analyze_moment as AM
from common.triage import plan_actions, running_sql
from common.triage.candidates import action_candidates

SQL_ID = "7700123"
PLAN = ("本次语句 select d.k, count(1) from s.t_def d join s.t_run r on r.k = d.k where d.g = $1 group by d.k。"
        "估算执行计划：HashAggregate\n  ->  Hash Join\n        ->  Seq Scan on t_run r\n        ->  Hash\n"
        "              ->  Seq Scan on t_def d。已核对索引目录：CREATE INDEX idx_run_g ON s.t_run USING btree (g)。"
        "本次语句的编号(unique_sql_id):%s。" % SQL_ID)
CHANGE = AM.CHANGE_HEAD + "2026-03-02 01:00 那一小时起换了计划,变化前(2026-02-24 02:00)是 Hash Join,变化后是 Nested Loop。"
SKEW = AM.SKEW_HEAD + "t_def.g = $1：通用计划（不看绑定值）只估约 100 行，高频值占 70%、约 7000 行。"
PARAM = "参数现值(实测):plan_cache_mode = auto。"
QUESTION = "报表查询从二十分钟前开始一直超时，现在怎么处理"


def _plan_item(summary, eid="E7"):
    return EvidenceItem(eid, "sqltune.plan", summary, category="sql", metric="observed_plan",
                        objects=("s.t_def", "s.t_run"))


def _ledger(*items, query=QUESTION):
    return EvidenceLedger("t", "demo", "openGauss 主库", items=tuple(items), query_text=query)


def _flip(ledger):
    return {c["candidate_id"]: ActionItem.from_dict(c["action"]) for c in action_candidates(ledger)
            if c["cause_candidate_id"] == "E7"}


def _clean(act, rows):
    assert list(action_policy.field_errors(act)) == [], act
    details = " ".join((act.text, act.why, act.verify, act.rollback, act.risk_reason, act.target))
    assert grounding._named_facts(details, rows) == "", "提到的对象都要在所挂根因的实测里(带点的函数名会被当成对象)"
    prose = " ".join((act.text, act.verify, act.risk_reason, act.rollback))
    assert guc_policy.violations(prose) == [], prose
    for banned in ("statement_timeout", "enable_nestloop", "autovacuum", "调大超时"):
        assert banned not in prose


def test_change_plus_generic_skew_gives_a_statement_patch_and_a_root_fix():
    item = _plan_item(PLAN + CHANGE + SKEW)
    acts = _flip(_ledger(item))
    assert set(acts) == {"A-E7-SQL", "A-E7-CHECK"}, "没有 plan_cache_mode 的读数时不给账号级那条(证据门会退回)"
    patch, fix = acts["A-E7-SQL"], acts["A-E7-CHECK"]
    assert (patch.priority, patch.role, patch.kind, patch.target) == ("P0", "止血", "改语句", SQL_ID)
    assert "create_hint_sql_patch" in patch.text and "use_cplan" in patch.text and SQL_ID in patch.text
    assert "二选一" not in patch.text and plan_actions.MANUAL in patch.text
    assert (patch.executor, patch.approval) == ("DBA", "需要且待审批")
    assert plan_actions.ANALYZE_CAVEAT in patch.risk_reason and "drop_sql_patch" in patch.rollback
    assert plan_actions.IN_FLIGHT in patch.risk_reason, "在跑的执行不换计划:打完补丁取消重跑,只取消没用"
    assert (fix.priority, fix.role) == ("P1", "根治") and "计划变化监控" in fix.text and "补索引" in fix.text
    for act in acts.values():
        _clean(act, [item])


def test_with_a_parameter_reading_the_account_level_stop_is_the_alternative():
    item = _plan_item(PLAN + CHANGE + SKEW + PARAM)
    acts = _flip(_ledger(item))
    assert set(acts) == {"A-E7-SQL", "A-E7-GUC", "A-E7-CHECK"}
    patch, custom = acts["A-E7-SQL"], acts["A-E7-GUC"]
    assert (custom.priority, custom.role, custom.kind, custom.target) == ("P0", "止血", "调参数", "plan_cache_mode")
    assert "把应用账号的 plan_cache_mode 设为 force_custom_plan" in custom.text and "重连" in custom.text
    assert "ALTER USER" not in custom.text, "读不到账号时不拼命令"
    for act in (patch, custom):
        assert "二选一" in act.text and plan_actions.MANUAL in act.text and plan_actions.ANALYZE_CAVEAT in act.risk_reason
        _clean(act, [item])


def test_each_stop_survives_the_action_step_gate_and_renders_the_manual_line():
    item = _plan_item(PLAN + CHANGE + SKEW + PARAM)
    acts = _flip(_ledger(item))
    for code, key in (("A-E7-SQL", "use_cplan"), ("A-E7-GUC", "force_custom_plan")):
        act = acts[code]
        kept = action_step(act.text, [item], (), action=act)
        assert key in kept and "二选一" in kept and plan_actions.MANUAL in kept, (code, kept)
        assert "实施方式=由 DBA 经审批后人工执行" in "\n".join(_format_action_brief(act, _ledger(item)))


def test_the_account_comes_only_from_a_long_statement_reading_of_the_same_statement():
    reading = EvidenceItem("E3", running_sql.SOURCE,
                           "会话 pid=42（rpt-svc，rpt_user）的语句 %s 已执行 300 秒仍未结束（长语句门槛 60 秒）" % SQL_ID,
                           category="session", metric="running_sql", objects=("42", SQL_ID))
    plan = _plan_item(PLAN + CHANGE + SKEW + PARAM)
    custom = _flip(_ledger(plan, reading))["A-E7-GUC"]
    assert "ALTER USER rpt_user SET plan_cache_mode = force_custom_plan" in custom.text
    assert "ALTER USER rpt_user SET" in action_step(custom.text, [plan, reading], (), action=custom)
    assert custom.evidence_ids == ("E7", "E3") and "ALTER USER rpt_user RESET plan_cache_mode" in custom.rollback
    other = EvidenceItem("E3", running_sql.SOURCE, "会话 pid=42（rpt-svc，rpt_user）的语句 999 已执行 300 秒仍未结束",
                         category="session", metric="running_sql", objects=("42", "999"))
    assert "把应用账号的" in _flip(_ledger(plan, other))["A-E7-GUC"].text


def test_no_flip_actions_without_both_readings_or_without_a_statement_id():
    for summary in (PLAN + CHANGE, PLAN + SKEW):
        assert not {"A-E7-SQL", "A-E7-GUC"} & set(_flip(_ledger(_plan_item(summary + PARAM))))
    no_id = PLAN.replace("本次语句的编号(unique_sql_id):%s。" % SQL_ID, "") + CHANGE + SKEW + PARAM
    acts = _flip(_ledger(_plan_item(no_id)))
    assert "A-E7-SQL" not in acts and "A-E7-GUC" in acts, "没有记下的语句号就不打语句级补丁"
