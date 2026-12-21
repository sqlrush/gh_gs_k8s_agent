"""写作素材里「必须写进正文」的几处提示(v1.7.3):

  · 「实施方式=需人工执行」后面给出能原样照写的整句(按本条的执行人与审批),「人工执行」四字不能省;
  · 对具体对象的维护操作(推进序列、重建索引、停用作业……)在建议要素里带「具体语句」:原文写了语句就原样给出,
    没写就要求按目标对象写进代码块;系统函数(pg_* / gs_*)不收;调参数、应用侧、结束会话不带;
  · 同一根因挂两条以上处置时,写作要求要「先……，再……」,两步都做;只有一条时写作要求不变;
  · 白名单读数里的布尔列给出读法(f 即为否),不读反;
  · 未采用的先例对照只留首句;
  · 根因由定时作业发起的会话造成:先停作业、再结束会话两步都写;只写处置方向时,维护操作要写出具体语句;
  · 数字核对认得中间件浮点表示误差(2.419999992948824 写成 2.42),真正的四舍五入(62.5 写成 63)照旧要带「约」。
要点本身不点具体对象、不带数字和内部词。
"""
import pathlib
import re
from dataclasses import replace

from common import guc_policy
from common.evidence import action_writing, bool_columns, grounding, playbook, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ActionItem, RootCause, StructuredJudgment


def _act(text, *, kind="未知", executor="DBA", approval="需要且待审批", target="", root="RC1", priority="P0"):
    return ActionItem(priority=priority, owner="dba", text=text, target=target, kind=kind, executor=executor,
                      approval=approval, root_cause_id=root)


def _ledger(items=(), query="新建单据报主键冲突，帮忙看看"):
    return EvidenceLedger(ledger_id="L-1", instance_key="demo", env_summary="", eval_window={}, started_at=0.0,
                          items=tuple(items), query_text=query)


class _Judgment:
    def __init__(self, roots=(), actions=()):
        self.roots, self.actions = tuple(roots), tuple(actions)

    def confirmed_root_causes(self):
        return self.roots


# ---------------------------------------------------------------- 人工执行:「实施方式=」写成整句,不再逐条加括注

def test_action_brief_writes_the_manual_field_as_one_sentence():
    # v1.7.3 rc8:执行方并进这句、不再单列「执行人=」(素材字节预算持平);审批待定 / 已取得时带「经审批后」
    lines = renderer._format_action_brief(_act("由 DBA 推进序列 s.seq_a 到表内最大值之后", target="s.seq_a"),
                                          _ledger())
    manual = next(line for line in lines if "实施方式=" in line)
    assert manual.strip() == "实施方式=由 DBA 经审批后人工执行"
    assert not any("执行人=" in line for line in lines) and any("审批=" in line for line in lines)
    automatic = replace(_act("按计划调整"), manual=False)
    plain = renderer._format_action_brief(automatic, _ledger())
    assert any(line.strip() == "执行人=DBA" for line in plain) and not any("实施方式=" in line for line in plain)


def test_manual_sentence_follows_the_actor_and_the_approval():
    assert action_writing.manual_line("DBA", True) == "实施方式=由 DBA 经审批后人工执行"
    assert action_writing.manual_line("DBA", False) == "实施方式=由 DBA 人工执行"
    assert action_writing.manual_line("应用侧", False) == "实施方式=由应用方人工执行", "归属标签去掉「侧」"
    assert action_writing.manual_line("DBA 侧", True) == "实施方式=由 DBA 经审批后人工执行"
    assert action_writing.manual_line("运维", True) == "实施方式=由运维经审批后人工执行", "中文执行方不加空格"
    assert action_writing.manual_line("", True) == "实施方式=需经审批后人工执行"
    assert action_writing.manual_line("", False) == "实施方式=需人工执行"
    for approval, first in (("需要且待审批", True), ("需要且已取得", True), ("不需要", False), ("已被驳回", False),
                            ("未知", False)):
        assert (approval in action_writing.NEEDS_APPROVAL) is first, approval
    unknown = renderer._format_action_brief(_act("由运维重启采集代理", executor="未知", approval="不需要"), _ledger())
    assert "  实施方式=由 DBA 人工执行" in unknown, "执行人未知时按归属(dba)写"


def test_cause_line_only_when_there_are_several_roots():
    # 只有一个根因时每条处置都针对它,「针对根因」不逐条写(素材字节预算);人工结束的后备条目同样处理,原条目不改
    root = RootCause(id="RC1", title="会话长时间持锁", app_view="", db_mechanism="", primary_object="pid=1",
                     evidence_ids=("E1",))
    assert renderer._cause_title(root, True) == "" and renderer._cause_title(root, False) == "会话长时间持锁"
    assert renderer._cause_title(None, False) == ""
    option = {"cause": "会话长时间持锁", "executor": "DBA"}
    assert renderer._without_cause([option], True) == [{"cause": "", "executor": "DBA"}]
    assert renderer._without_cause([option], False) == [option] and option["cause"] == "会话长时间持锁"


# ---------------------------------------------------------------- 维护操作的具体语句

def test_statement_written_in_the_action_is_given_verbatim():
    act = _act("由 DBA 执行 `SELECT setval('s.seq_a', 500)` 后复查取号", target="s.seq_a")
    hint = action_writing.statement_hint(act)
    assert hint.startswith("具体语句=") and "`SELECT setval('s.seq_a', 500)`" in hint
    reindex = action_writing.statement_hint(_act("低峰对 s.ix_a 执行 REINDEX INDEX s.ix_a，重建后复查计划"))
    assert "`REINDEX INDEX s.ix_a`" in reindex


def test_maintenance_without_statement_asks_for_one_and_no_system_function():
    hint = action_writing.statement_hint(_act("由 DBA 把 s.seq_a 推进到表内最大值之后", target="s.seq_a"))
    assert hint == action_writing.STATEMENT_ASKED and "代码块" in hint and "pg_* / gs_*" in hint
    assert action_writing.given_statements("SELECT pg_drop_replication_slot('x')") == []
    assert action_writing.statement_hint(_act("删除不再使用的复制槽")) == action_writing.STATEMENT_BY_NAME


def test_slot_maintenance_is_written_as_action_and_name_without_a_statement():
    """(rc10)删槽只能用系统函数:不再既要语句又禁系统函数,统一写「动作 + 对象名」。"""
    by_name = action_writing.STATEMENT_BY_NAME
    assert "动作 + 对象名" in by_name and "不写语句" in by_name and "代码块" not in by_name
    for act in (_act("经确认后由 DBA 删除复制槽 slot_demo", target="slot_demo"),
                _act("SELECT pg_drop_replication_slot('slot_demo') 删除该槽"),       # 原文写了系统函数也不照给
                _act("清理不活跃的 replication slot slot_demo")):
        assert action_writing.statement_hint(act) == by_name, act.text
    assert action_writing.statement_hint(_act("重建每个时间 slot 的索引 s.ix_a")) == action_writing.STATEMENT_ASKED  # 裸 slot 不算


def test_direction_only_rule_and_common_template_no_longer_ask_a_statement_for_slots():
    assert "复制槽、" not in playbook.MAINT_STATEMENT and "（授权、序列、索引、作业这类）" in playbook.MAINT_STATEMENT
    assert "只能用系统函数完成的（删除复制槽这类）写「动作 + 对象名」，不写语句" in playbook.MAINT_STATEMENT
    common = (pathlib.Path(__file__).resolve().parents[1] / "common/answer_templates/common.md").read_text(encoding="utf-8")
    assert "（授权、序列、索引、作业这类）" in common and "（授权、序列、索引、复制槽、作业这类）" not in common
    assert "只能用系统函数完成的（删除复制槽这类）写「动作 + 对象名」，不写语句" in common


def test_non_maintenance_actions_get_no_statement_line():
    for act in (_act("回退参数到原值", kind="调参数"), _act("应用侧缩短事务", kind="应用侧处理"),
                _act("结束持锁会话", kind="结束会话"), _act("请应用负责人核对请求进度并在事务收尾时释放锁")):
        assert action_writing.statement_hint(act) == "", act.text
    lines = renderer._format_action_brief(_act("请应用负责人核对请求进度"), _ledger())
    assert not any(line.strip().startswith("具体语句=") for line in lines)


# ---------------------------------------------------------------- 先后顺序

def _judgment(actions):
    root = RootCause(id="RC1", title="作业发起的会话长时间持锁", app_view="", db_mechanism="", primary_object="pid=1",
                     evidence_ids=("E1",))
    return StructuredJudgment(status="confirmed", root_causes=(root,), actions=tuple(actions))


def test_order_rule_only_when_one_root_has_several_actions():
    two = _judgment([_act("停用该作业"), _act("结束该会话", kind="结束会话")])
    one = _judgment([_act("停用该作业")])
    assert renderer._order_rule(two) == [action_writing.ORDER_RULE]
    assert renderer._order_rule(one) == []
    assert "「先……，再……」" in action_writing.ORDER_RULE and "不写成可选" in action_writing.ORDER_RULE
    assert action_writing.ORDER_RULE in renderer._confirmed_instructions(two)
    assert action_writing.ORDER_RULE not in renderer._confirmed_instructions(one)


def test_order_rule_skips_steps_without_a_maintenance_operation():
    # 只有会话与应用侧的几步(取消排队的语句、应用提交事务):止血/根治已有写法,不再加顺序要求(素材字节预算)
    sessions = _judgment([_act("由 DBA 取消这条排队中的语句", kind="结束会话"),
                          _act("请应用负责人确认业务结果后提交或回滚该事务", kind="应用侧处理")])
    assert renderer._order_rule(sessions) == []



# ---------------------------------------------------------------- 布尔列读法

def test_bool_note_reads_t_and_f_literally():
    text = "条目 #9：index_name=ix_a，usable=f，valid=t（整行：index_name=ix_a，usable=f，valid=t）"
    note = bool_columns.bool_note(text)
    assert note == "（布尔列读法：usable=f 即 usable 为否；valid=t 即 valid 为是）"
    assert bool_columns.bool_note("datname=appdb，confl_lock=30，state=active") == ""
    assert bool_columns.bool_note("flag=false") == "（布尔列读法：flag=false 即 flag 为否）"


def test_wl_evidence_detail_carries_the_bool_note_others_do_not():
    wl = EvidenceItem("E5", "record:gaussdb-whitelist run", "此刻，条目 #9：index_name=ix_a，usable=f",
                      metric="行", value="index_name=ix_a，usable=f", objects=("index_name=ix_a",))
    other = EvidenceItem("E6", "triage.sessions", "会话 1 state=f 的说明", metric="x", value=1, objects=("1",))
    lines = renderer._format_evidence_detail(["E5", "E6"], {"E5": wl, "E6": other})
    assert "usable=f 即 usable 为否" in lines[0] and "布尔列读法" not in lines[1]


# ---------------------------------------------------------------- 先例一句带过

def test_first_sentence_keeps_one_line_within_limit():
    long = "关键读数:阻塞链有三层;撤下即恢复。\n\n- **与甲区分**:看层数。\n- **与乙区分**:看等待对象。"
    assert action_writing.first_sentence(long) == "关键读数:阻塞链有三层;撤下即恢复。"
    text = "甲" * 50 + "。" + "乙" * 200
    assert action_writing.first_sentence(text, 120) == "甲" * 50 + "。"
    assert action_writing.first_sentence("丙" * 200, 120) == "丙" * 120 + "…"


# ---------------------------------------------------------------- 领域要点:作业先停、处置方向写语句

def _root(title, mechanism=""):
    return RootCause(title=title, app_view="", db_mechanism=mechanism)


def test_job_started_session_gets_both_steps_in_order():
    rules = playbook.disposal_rules(_ledger(), _Judgment([_root("定时作业反复拉起的会话持锁挡住业务")]))
    assert playbook.JOB_SOURCE_FIX in rules
    assert playbook.JOB_SOURCE_FIX not in playbook.disposal_rules(_ledger(), _Judgment([_root("热点语句全表扫描")]))


def test_direction_only_maintenance_asks_for_the_statement():
    roots = [_root("迁移后序列没有推进，取号与已有主键冲突")]
    assert playbook.MAINT_STATEMENT in playbook.disposal_rules(_ledger(), _Judgment(roots))
    assert playbook.MANUAL_DIRECTION in playbook.disposal_rules(_ledger(), _Judgment(roots))
    with_action = _Judgment(roots, [_act("推进序列")])
    rules = playbook.disposal_rules(_ledger(), with_action)
    assert playbook.MAINT_STATEMENT not in rules and playbook.MANUAL_DIRECTION not in rules   # 有处置时逐条在建议要素里提示


def test_new_rules_name_no_object_number_or_internal_word():
    text = "\n".join((playbook.JOB_SOURCE_FIX, playbook.MAINT_STATEMENT, playbook.MANUAL_DIRECTION, action_writing.ORDER_RULE,
                      action_writing.STATEMENT_ASKED, action_writing.STATEMENT_BY_NAME))
    assert not re.search(r"\d", text)
    assert not re.search(r"素材|首诊|证据门|台账|检查码|题号|评测|mock|VOLATILE|setval", text)
    assert not re.search(r"\b[a-z_]+\.[a-z_]+\b", text)
    for line in (playbook.JOB_SOURCE_FIX, playbook.MAINT_STATEMENT, playbook.MANUAL_DIRECTION, action_writing.ORDER_RULE):
        assert guc_policy.violations(line) == [], line


# ---------------------------------------------------------------- 浮点表示误差

def test_float_noise_of_a_reading_is_grounded_but_real_rounding_is_not():
    row = EvidenceItem("E1", "topsql.window", "语句 1 的 avg_ms = 2.419999992948824", metric="avg_ms",
                       value=2.419999992948824, objects=("1",))
    assert grounding.ungrounded_number("单次耗时 2.42ms", [row]) == ""
    assert grounding.ungrounded_number("单次耗时 2.42", [row]) == ""
    assert grounding.ungrounded_number("单次耗时 2.43ms", [row]) != ""
    pct = EvidenceItem("E2", "x", "占比 62.5%", metric="pct", value=62.5, objects=("1",))
    assert grounding.ungrounded_number("占比 63%", [pct]) != ""
