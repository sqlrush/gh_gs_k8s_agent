"""v1.7.3 rc5:先例门槛的四处调整(rc4 小批量 35 次里 13 次因先例没说清被收口成「还不能确定根因」)。名称、指标都是合成输入。

1. 会话状态同义写法:「处于 active」「active 会话」也算正在执行。
2. 实例级两侧读数(有没有锁等待、有没有 DDL、行锁还是对象锁):先例本案写了一侧,台账里有另一侧的实测、说明也写了,算反证;
   只按区分证据里说本案的段落定先例的一侧,对照别案的分句、假设句不算;规范条目不走这条。
3. 可核对特征本次没取到同类数据:按「针对这条先例的区别 + 相关实测」放行;已采用一条先例时其余先例同样按此放行。
4. 修正机会用完、只剩先例没说清:按「与先例的关系尚未核清」收口,不再整份换成「还不能确定根因」;确证条件已齐的不降级;
   其他退回项仍在时不放行。
"""
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, kb_policy, validate
from common.evidence import prepare_submission, render_writing_brief
from common.evidence.renderer import UNRESOLVED_PRECEDENT_TITLE
from common.evidence.schema import KbAdoption
from common.evidence.submission import DefectCloseOut, precedent_waiver

CASE = "S3-20240102-APP-未提交事务阻塞变更并耗尽连接"
TITLE = "未提交事务阻塞变更并耗尽连接"
FACTOR = "空闲事务持锁,变更等锁,业务会话排在变更之后"
OTHER = "S3-20240103-APP-遗留复制槽阻碍回收"

# 写法同真实案例:开头一段说本案关键读数,列表项是与别案的对照(含「若……」假设句、「那一案……」)
CHAIN = ("关键读数:阻塞链有三层,业务会话 → 等 AccessExclusiveLock 的 DDL 会话 → idle in transaction 会话;撤下 DDL,业务即恢复。\n\n"
         "- **与「空闲事务直接持锁」区分**:本案是三层。若业务会话直接指向空闲会话、链中没有 DDL,是空闲事务本身持锁。\n"
         "- **与「热点行争用」(S3-20240104-APP-热点行争用)区分**:那一案等的是 transactionid,链上没有 DDL。")


@pytest.fixture
def ledger():
    return EvidenceLedger(
        ledger_id="L-rc5", instance_key="test", env_summary="测试主库",
        eval_window={"begin": "09:10", "end": "09:18"},
        items=(
            EvidenceItem("E1", "事务中空闲按语句归并", "UPDATE app.orders 之后事务中空闲的会话 79 个",
                         category="session", objects=("app.orders",), metric="sessions", value=79,
                         contribution_pct=86.8, ts="09:13:27"),
            EvidenceItem("E2", "事务中空闲按语句归并", "同一类近 10 分钟新开 19 个,导致连接持续上涨", category="session",
                         objects=("app.orders",), metric="opened_10m", value=19, ts="09:13:27"),
            EvidenceItem("E3", "前台采样", "本次前台采样:活跃会话 80 个,等锁会话 0 个", category="session",
                         metric="waiting_sessions", value=0),
            EvidenceItem("E4", "近期变更", "近 24 小时:DDL 0 项 | 统计/回收更新 10 表", category="change",
                         metric="ddl_count", value=0),
        ),
    )


@pytest.fixture
def judgment():
    return {
        "status": "confirmed", "root_causes": [{
            "id": "R1", "title": "app.orders 更新后事务不提交", "primary_object": "app.orders",
            "app_view": "连接越来越多", "db_mechanism": "事务中空闲的会话大多停在同一类更新之后",
            "impact": "79 个会话", "evidence_ids": ["E1", "E2"], "confirm_check": {
                "exists_ids": ["E1"], "time_match_ids": ["E2"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E1", "E2"]},
        }],
        "kb_adoption": {"precedent_matched": False, "precedent_id": CASE},
        "actions": [{"root_cause_id": "R1", "priority": "P1", "text": "联系应用修正事务边界、及时提交",
                     "target": "app.orders", "evidence_ids": ["E1"], "why": "事务不提交使会话堆积",
                     "verify": "复查事务中空闲会话数", "risk_reason": "只改应用侧事务边界", "manual": True}],
    }


def case(cid=CASE, title=TITLE, **fields):
    return {"id": cid, "title": title, "primary_factor": FACTOR, "score": 0.84, "conclusion": "已确认", **fields}


def with_cases(ledger, *cases):
    return replace(ledger, kb_hits={"precedents": list(cases)})


def blocked(ledger, judgment):
    result = validate(ledger, StructuredJudgment.from_dict(judgment))
    return {v.rule for v in result.violations} & {"gate4.precedent_not_adopted", "gate4.refutation"}


# ---- 1 / 2:同义写法与实例级两侧读数 ----

@pytest.mark.parametrize("reason,allowed", [
    ("该先例是变更等锁的三层阻塞链;本次没有锁等待(E3)、近 24 小时 DDL 0 项(E4),是更新后事务不提交", True),
    ("本次等锁会话 0 个,不是阻塞链", True),
    ("本次 DDL 为 0,与先例不同", True),
    # 只说「不同」、没写另一侧的读数:同样是空闲事务,按原规则拿不出相反实测
    ("先例是未提交事务阻塞变更;本次是更新后事务不提交(E1)", False),
])
def test_chain_precedent_refuted_by_ledger_wide_reading(ledger, judgment, reason, allowed):
    """rc4:空闲事务的现场撞上「空闲事务 → DDL → 业务」三层链的先例。会话状态同侧,区别在有没有锁等待、有没有 DDL。"""
    judgment["kb_adoption"]["not_adopted_reason"] = reason
    assert (not blocked(with_cases(ledger, case(distinguishing_evidence=CHAIN)), judgment)) == allowed


def test_reason_in_precedent_note_counts(ledger, judgment):
    judgment["kb_adoption"] = {"precedent_matched": False, "precedent_id": CASE,
                               "precedent_note": "先例是三层阻塞链;本次等锁会话 0 个(E3),没有 DDL"}
    assert not blocked(with_cases(ledger, case(distinguishing_evidence=CHAIN)), judgment)


def test_side_only_in_contrast_clause_does_not_count(ledger, judgment):
    """「有锁等待」只出现在说别案的分句里:不按它定先例的一侧,也就不能拿「没有锁等待」反证(原规则不变)。"""
    contrast = ("本案根会话 state=idle in transaction,会话打满前一直在新建连接。\n"
                "- 与「某案」(S3-20240105-APP-某案)区分:那一案阻塞链很长、等锁会话持续上涨。")
    judgment["kb_adoption"]["not_adopted_reason"] = "本次等锁会话 0 个(E3),没有锁等待"
    assert blocked(with_cases(ledger, case(distinguishing_evidence=contrast)), judgment)


def test_active_synonyms_refute_idle_precedent(ledger, judgment):
    active = EvidenceItem("E5", "锁链", "根会话处于 active 状态,正在更新 app.orders", category="lockwait",
                          objects=("app.orders",), metric="root_state", value="active")
    ledger = replace(ledger, items=ledger.items + (active,))
    judgment["kb_adoption"].update(not_adopted_reason="本次根会话处于 active(E5),不是空闲事务",
                                   rejected_precedent_evidence_ids=["E5"])
    assert not blocked(with_cases(ledger, case(distinguishing_evidence="根会话 state=idle in transaction")), judgment)


def test_lock_type_dimension(ledger, judgment):
    rows = EvidenceItem("E6", "锁链", "172 个会话排在 app.seq 同一行的 tuple 锁上", category="lockwait",
                        objects=("app.orders",), metric="waiters", value=172)
    ledger = replace(ledger, items=ledger.items + (rows,))
    precedent = case(distinguishing_evidence="关键读数:等的是对象锁(AccessExclusiveLock),根会话 idle in transaction。")
    judgment["kb_adoption"]["not_adopted_reason"] = "先例等的是对象锁;本次是 tuple 行锁排队(E6)"
    assert not blocked(with_cases(ledger, precedent), judgment)


def test_ledger_dims_do_not_relax_mandatory_rules(ledger, judgment):
    """规范条目不走实例级两侧读数:规范写了阻塞链,「本次没有锁等待」不算反证(规范条目不放宽)。"""
    hits = {"rules": [{"id": "GS-LOCK-001", "title": "阻塞链上的 DDL 必须先撤下", "rule": "阻塞链上的 DDL 必须先撤下",
                       "severity": "error", "score": 0.9}]}
    judgment["kb_adoption"] = {"precedent_note": "知识库无匹配先例",
                               "not_adopted_reason": "本次没有锁等待(E3),DDL 0 项(E4)",
                               "rejected_precedent_evidence_ids": ["E3", "E4"]}
    result = validate(replace(ledger, kb_hits=hits), StructuredJudgment.from_dict(judgment))
    assert "gate4.rule_not_adopted" in {v.rule for v in result.violations}


# ---- 3:可核对特征没取到同类数据 / 已采用一条先例 ----

SLOT = ("关键读数:清理下限等于一个复制槽的 catalog_xmin。\n"
        "- **与长事务区分**:本案没有对应会话;本案复制槽 active = f,与主备复制无关。")


@pytest.mark.parametrize("reason,allowed", [
    ("该先例是遗留复制槽阻碍回收;本次是更新后事务不提交(E1),与复制槽无关", True),
    ("先例不适用", False),
])
def test_unmeasured_checkable_feature_falls_back_to_specific_reason(ledger, judgment, reason, allowed):
    """rc4:锁冲突现场撞上「复制槽 active = f」的先例,本次根本没取复制槽:按针对性说明放行,空话照样拦。"""
    judgment["kb_adoption"] = {"precedent_matched": False, "precedent_id": OTHER, "not_adopted_reason": reason}
    precedent = case(OTHER, "遗留复制槽阻碍回收", distinguishing_evidence=SLOT, primary_factor="复制槽遗留,回收下限推不动")
    assert (not blocked(with_cases(ledger, precedent), judgment)) == allowed


def test_measured_checkable_feature_still_strict(ledger, judgment):
    """同类数据本次取到了(事务中空闲),没采用任何先例:针对性再强的文字也不够(原规则不变)。"""
    judgment["kb_adoption"]["not_adopted_reason"] = "该先例是未提交事务阻塞变更;本次是更新后事务不提交(E1)"
    assert blocked(with_cases(ledger, case(distinguishing_evidence="根会话 state=idle in transaction")), judgment)


@pytest.mark.parametrize("reason,allowed", [
    ("未提交事务阻塞变更这条先例不采用:本次是更新后事务不提交(E1、E2),已采用另一条先例", True),
    ("", False),
])
def test_anchored_judgment_relaxes_other_precedents(ledger, judgment, reason, allowed):
    """rc4:已采用对的案例,仍被同类高分先例卡住。已采用一条时,其余按针对性说明放行;一句没写照样退回。"""
    adopted = case(OTHER, "遗留复制槽阻碍回收", primary_factor="复制槽遗留")
    judgment["kb_adoption"] = {"precedent_matched": True, "precedent_id": OTHER, "not_adopted_reason": reason,
                               "precedent_note": "本次与该案同类"}
    strict = case(distinguishing_evidence="根会话 state=idle in transaction")
    rules = blocked(with_cases(ledger, adopted, strict), judgment)
    assert (not rules) == allowed


# ---- 4:收口 ----

def test_pending_precedents_parsed_from_violations(ledger, judgment):
    result = validate(with_cases(ledger, case(distinguishing_evidence="根会话 state=idle in transaction")),
                      StructuredJudgment.from_dict(judgment))
    assert kb_policy.pending_precedents(result.violations) == (CASE,)


def test_model_cannot_declare_unresolved(judgment):
    judgment["kb_adoption"]["unresolved_precedent_ids"] = [CASE]
    assert StructuredJudgment.from_dict(judgment).kb_adoption.unresolved_precedent_ids == ()
    assert "unresolved_precedent_ids" not in KbAdoption(unresolved_precedent_ids=(CASE,)).to_dict()


def test_waived_precedent_not_required(ledger, judgment):
    j = StructuredJudgment.from_dict(judgment)
    j = replace(j, kb_adoption=replace(j.kb_adoption, unresolved_precedent_ids=(CASE,)))
    result = validate(with_cases(ledger, case(distinguishing_evidence="根会话 state=idle in transaction")), j)
    assert "gate4.precedent_not_adopted" not in {v.rule for v in result.violations}


STRICT = "根会话 state=idle in transaction"


def test_close_out_keeps_confirmed_root_and_notes_unresolved_precedent(ledger, judgment):
    """rc4:根因与处置都对,只因先例没说清被整份换成「还不能确定根因」。收口改为保留结论、写明异同尚未核实。"""
    led = with_cases(ledger, case(distinguishing_evidence=STRICT))
    failed = prepare_submission(led, judgment)
    assert {v.rule for v in failed.result.violations} == {kb_policy.NOT_ADOPTED_RULE}
    closed = DefectCloseOut(led, failed)()
    assert closed is not None and closed.result.ok, closed and closed.result.violations
    assert closed.judgment.status == "confirmed"
    assert closed.judgment.kb_adoption.unresolved_precedent_ids == (CASE,)
    assert any(c.field == "kb_adoption.unresolved_precedent_ids" for c in closed.corrections)
    brief = render_writing_brief(led, closed)
    assert UNRESOLVED_PRECEDENT_TITLE in brief and TITLE in brief


def test_close_out_refuses_when_other_violations_remain(ledger, judgment):
    """先例之外还有退回项(这里是引用了台账里没有的编号):不放行,仍按「还不能确定根因」收口。"""
    judgment["root_causes"][0]["evidence_ids"] = ["E1", "E9"]
    judgment["root_causes"][0]["confirm_check"] = {"exists_ids": ["E9"], "time_match_ids": ["E9"],
                                                   "magnitude_ids": ["E9"], "chain_closed_ids": ["E9"]}
    judgment["actions"][0]["evidence_ids"] = ["E9"]
    led = with_cases(ledger, case(distinguishing_evidence=STRICT))
    failed = prepare_submission(led, judgment)
    assert {v.rule for v in failed.result.violations} - {kb_policy.NOT_ADOPTED_RULE}
    assert precedent_waiver(led, failed) is None


def test_waiver_not_needed_when_precedent_explained(ledger, judgment):
    judgment["kb_adoption"]["not_adopted_reason"] = "本次等锁会话 0 个(E3),DDL 0 项(E4),不是三层阻塞链"
    led = with_cases(ledger, case(distinguishing_evidence=CHAIN))
    sub = prepare_submission(led, judgment)
    assert sub.result.ok, sub.result.violations
    assert UNRESOLVED_PRECEDENT_TITLE not in render_writing_brief(led, sub)


@pytest.mark.parametrize("reason,allowed", [
    ("先例是未提交事务阻塞变更;本次连接集中在库级上限,无长事务/空闲事务(E7),与未提交事务场景不同", True),
    ("本次事务中空闲会话 0 个(E7),不是空闲事务持锁", True),
    ("本次连接集中在库级上限(E7),机制不同", False),       # 没写空闲事务那一侧:同类数据取到了,按原规则拦
])
def test_idle_presence_dimension(ledger, judgment, reason, allowed):
    """rc4:库级连接上限打满,台账写着「IIT 0」,说明写「无空闲事务」;原先只认空闲 / 活跃一对,否定写法不算。"""
    conns = EvidenceItem("E7", "连接概况", "共 314:active 50、idle 264、IIT 0;coredb 连接 300 已到库级上限",
                         category="connection", metric="iit", value=0)
    led = replace(ledger, items=tuple(it for it in ledger.items if it.id not in ("E1", "E2")) + (
        conns, replace(ledger.items[0], summary="coredb 连接 300 恰好触达 datconnlimit=300", objects=("coredb",)),
        replace(ledger.items[1], summary="近 10 分钟新开连接 19 个,导致库级上限打满", objects=("coredb",))))
    judgment["root_causes"][0].update(title="coredb 连接触达库级上限", primary_object="coredb")
    judgment["kb_adoption"].update(not_adopted_reason=reason, rejected_precedent_evidence_ids=["E7"])
    assert (not blocked(with_cases(led, case(distinguishing_evidence=CHAIN)), judgment)) == allowed


def test_retry_message_names_key_reading(ledger, judgment):
    """退回时附上先例的关键读数(区分证据开头那一段),模型改的时候知道该对哪条读数;编号照旧能解析。"""
    result = validate(with_cases(ledger, case(distinguishing_evidence=CHAIN)), StructuredJudgment.from_dict(judgment))
    msg = next(v.message for v in result.violations if v.rule == kb_policy.NOT_ADOPTED_RULE)
    assert "该先例的关键读数:阻塞链有三层" in msg.replace("：", ":") and msg.endswith("（E 编号）")
    assert kb_policy.pending_precedents(result.violations) == (CASE,)
    plain = validate(with_cases(ledger, case(distinguishing_evidence="")), StructuredJudgment.from_dict(judgment))
    assert all("关键读数" not in v.message for v in plain.violations if v.rule == kb_policy.NOT_ADOPTED_RULE)


HOT_PAGE = ("本案连接耗尽前,慢 SQL 集中在一张小表上、等待事件为 BufferContentLock,且这些操作都在自治事务里。\n\n"
            "- 与「未提交事务阻塞变更」(S3-20240102-APP-未提交事务阻塞变更并耗尽连接)区分:那一案的等待是 acquire lock,"
            "根阻塞会话 idle in transaction,阻塞的是 DDL;本案没有 DDL,等待是轻量锁 BufferContentLock。")


@pytest.mark.parametrize("text,state", [
    (HOT_PAGE, ""),                             # idle in transaction 只出现在说别案的分句里
    (CHAIN, "idle in transaction"),             # 本案开头那段写了
    ("本案根会话 state=active,持锁不放", "active"),
])
def test_precedent_root_state_reads_own_clauses_only(text, state):
    """rc4:采用了对的「小表热点 + 自治事务」先例,却因区分证据里对照别案的「根会话 idle in transaction」
    被判与本次 active 的根会话「状态相反」(gate4.refutation),收口也放不过去。"""
    from common.triage.knowledge import _case_state
    assert _case_state({"title": "合成先例", "distinguishing_evidence": text}) == state
