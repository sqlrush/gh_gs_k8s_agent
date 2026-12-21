"""v1.7.3:先例没写能逐项核对的鉴别特征时的反证(案例先例放宽,规范条目不放宽)。名称、指标和时间都是本文件的合成输入。

多数从现场记录整理的案例只有标题、主因、现象,没有「状态=…」这类可比对的鉴别特征,原先这类高分已确认先例只能硬采用;
现在区别说明(not_adopted_reason 或 precedent_note)确实针对这条先例写的、有与根因相关的实测(单列的反证编号,
没单列就取根因所引的实测),就按已反证放行。写了可核对鉴别特征的先例、规范条目都照原规则。正反两面都测。"""
from dataclasses import replace

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, kb_policy, validate
from common.kb import catalog

CASE = "S3-20240101-APP-外部缓存故障引发集中建连"
TITLE = "外部缓存故障与容器重启引发集中建连并挤占会话处理线程"
FACTOR = "缓存故障叠加业务高峰,应用节点同时大量新建连接,建连请求占满会话处理队列"
RULE = "GS-CONN-009"


@pytest.fixture
def ledger():
    return EvidenceLedger(
        ledger_id="L-unchecked", instance_key="test", env_summary="测试主库",
        eval_window={"begin": "09:10", "end": "09:18"},
        items=(
            EvidenceItem("E1", "事务中空闲按语句归并", "UPDATE app.orders 之后事务中空闲的会话 79 个",
                         category="session", objects=("app.orders",), metric="sessions", value=79,
                         contribution_pct=86.8, ts="09:13:27"),
            EvidenceItem("E2", "事务中空闲按语句归并", "同一类近 10 分钟新开 19 个", category="session",
                         objects=("app.orders",), metric="opened_10m", value=19, ts="09:13:27"),
            EvidenceItem("E3", "锁链", "此刻没有锁等待与阻塞链", category="lockwait", metric="waiters", value=0),
            EvidenceItem("E4", "巡检", "app.archive 有死元组", objects=("app.archive",),
                         category="table_bloat", metric="dead_tuples", value=38, contribution_pct=0),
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


def with_case(ledger, **fields):
    case = {"id": CASE, "title": TITLE, "primary_factor": FACTOR, "score": 0.84, "conclusion": "已确认", **fields}
    return replace(ledger, kb_hits={"precedents": [case]})


def rules(result):
    return {v.rule for v in result.violations}


def check(ledger, judgment):
    return validate(ledger, StructuredJudgment.from_dict(judgment))


SPECIFIC = "该先例是外部缓存故障与容器重启引发的集中建连；本次没有锁等待（E3）、也没有集中建连，而是同一类更新后事务不提交（E1、E2）"


BLOCKING = {"gate4.precedent_not_adopted", "gate4.refutation"}


@pytest.mark.parametrize("refs,reason,allowed", [
    (["E1", "E3"], SPECIFIC, True),                       # 针对这条先例写了区别、引了实测:放行
    ([], SPECIFIC, True),                                 # 没单列反证编号:取根因所引的实测(E1、E2)
    (["E1", "E3"], "先例不适用", False),                  # 空话:与先例标题主因没有相同片段
    (["E1", "E3"], "此次例外，按经验跳过", False),
    (["E1", "E99"], SPECIFIC, False),                     # 引了台账里没有的编号
    (["E4"], SPECIFIC, False),                            # 只引了与根因对象无关的实测
])
def test_unchecked_precedent_refutation(ledger, judgment, refs, reason, allowed):
    judgment["kb_adoption"].update(not_adopted_reason=reason, rejected_precedent_evidence_ids=refs)
    result = check(with_case(ledger), judgment)
    assert (not (BLOCKING & rules(result))) == allowed


@pytest.mark.parametrize("matched,note,allowed", [
    (None, SPECIFIC, True),                               # 区别写在核对结果里,根因引了实测:放行
    (False, SPECIFIC, True),
    (None, "<写实测同异>", False),                        # 照抄模板占位符
    (None, "核对过，与本次不同", False),                  # 空话
    (True, SPECIFIC, True),                               # 采用先例本来就过这一条
])
def test_unchecked_precedent_note(ledger, judgment, matched, note, allowed):
    judgment["kb_adoption"] = {"precedent_matched": matched, "precedent_id": CASE, "precedent_note": note}
    assert ("gate4.precedent_not_adopted" not in rules(check(with_case(ledger), judgment))) == allowed


def test_unchecked_precedent_without_root_evidence_still_asks(ledger, judgment):
    """根因没引实测、也没单列反证编号:没有实测撑着区别说明,仍要采用或反证。"""
    judgment["kb_adoption"] = {"precedent_matched": None, "precedent_id": CASE, "precedent_note": SPECIFIC}
    judgment["root_causes"][0].update(evidence_ids=[], confirm_check={})
    assert "gate4.precedent_not_adopted" in rules(check(with_case(ledger), judgment))


@pytest.mark.parametrize("kb", [
    {"not_adopted_reason": SPECIFIC, "rejected_precedent_evidence_ids": ["E1", "E3"]},
    {"precedent_matched": None, "precedent_note": SPECIFIC},
])
def test_checkable_precedent_still_needs_contradicting_measurement(ledger, judgment, kb):
    """先例写了可核对的鉴别特征(状态词):针对性再强的文字也不够,必须有相反的实测(原规则不变)。"""
    judgment["kb_adoption"] = {"precedent_matched": False, "precedent_id": CASE, **kb}
    case = with_case(ledger, distinguishing_evidence="根会话 state=idle in transaction")
    assert "gate4.precedent_not_adopted" in rules(check(case, judgment))


# 对照写法的区分证据:状态词只出现在描述被对照的别案的分句里
CONTRAST = ("本案的关键读数是:会话打满之前没有锁等待,先出现的是成批的新建连接。\n\n"
            "- **与「未提交事务耗尽连接」(S3-20230101-APP-未提交事务耗尽连接)区分**:那一案先有等锁会话上涨,"
            "阻塞链末端是 idle in transaction 会话;本案没有锁等待先行,建连先激增。\n"
            "- **与连接泄漏区分**:连接泄漏时空闲事务被应用持有,不会成批退出。")


@pytest.mark.parametrize("fields", [
    # rc2 小批量漏掉的:原案现场里顺带写了「业务高峰」「空闲事务」,不是鉴别条件,不能因此改按原规则要相反实测
    {"historical_observation": "某联机交易系统,上午业务活动期间出现业务高峰;同时外部缓存故障,约一半应用节点同时发起大量并发建连"},
    {"historical_observation": "连接打满前有一批空闲事务挂着", "rule": "业务高峰期不要只靠数据库侧操作恢复"},
    # 写了区分证据、但里面没有可核对的特征:同样无从比对
    {"distinguishing_evidence": "集中建连、容器批量重启"},
    # rc3 小批量漏掉的:状态词只在说别案的分句里
    {"distinguishing_evidence": CONTRAST},
])
def test_incidental_words_do_not_make_precedent_checkable(ledger, judgment, fields):
    judgment["kb_adoption"].update(not_adopted_reason=SPECIFIC, rejected_precedent_evidence_ids=["E1", "E3"])
    assert not (BLOCKING & rules(check(with_case(ledger, **fields), judgment)))


@pytest.mark.parametrize("text,checkable", [
    (CONTRAST, False),
    ("根会话 state=idle in transaction", True),                                     # 没点别案:就是本案的特征
    ("本案根会话 state=idle in transaction;与「某案」区分:那一案根会话正在执行", True),
    ("与「某案」区分:那一案根会话 state=active;本案根会话是空闲事务", True),        # 点了本案就转回来
    ("- 与 S3-20230101 区分:那一案根会话正在执行\n- 业务高峰期集中出现", True),       # 换行后不再承接别案
    ("- 与「某案」区分:那一案根会话正在执行,持锁会话 state=active", False),         # 同一行没点本案:仍是别案
])
def test_only_clauses_about_this_precedent_are_checkable(text, checkable):
    assert kb_policy._checkable({"distinguishing_evidence": text}) == checkable


def test_contrast_section_from_catalog_does_not_block_refutation(ledger, judgment):
    """真实流程里区分证据整段来自知识库目录(_source 合并),不在命中记录里:同样按本案分句判断(v1.7.3 rc3 小批量)。"""
    entry = catalog.Entry(id=CASE, type="case", title=TITLE, summary=FACTOR, file="cases/x.md",
                          verification="已确认", meta={"primary_factor": FACTOR, "sections": {"区分证据": CONTRAST}})
    cat = catalog.Catalog((entry,), ())
    judgment["kb_adoption"].update(not_adopted_reason=SPECIFIC, rejected_precedent_evidence_ids=["E1", "E3"])
    assert not (BLOCKING & rules(validate(with_case(ledger), StructuredJudgment.from_dict(judgment), catalog=cat)))
    checkable = {**entry.meta, "sections": {"区分证据": "本案根会话 state=active"}}
    cat = catalog.Catalog((replace(entry, meta=checkable),), ())
    assert "gate4.precedent_not_adopted" in rules(
        validate(with_case(ledger), StructuredJudgment.from_dict(judgment), catalog=cat))


def test_checkable_precedent_refuted_by_contradicting_measurement(ledger, judgment):
    """区分证据可核对、实测与之相反(原规则):照样算反证。"""
    active = EvidenceItem("E5", "状态", "UPDATE app.orders 的会话 state=active，正在执行", category="session",
                          metric="state", value="active", objects=("app.orders",))
    ledger = replace(ledger, items=ledger.items + (active,))
    judgment["kb_adoption"].update(not_adopted_reason="根会话实测 state=active，与空闲事务不符",
                                   rejected_precedent_evidence_ids=["E5"])
    case = with_case(ledger, distinguishing_evidence="根会话 state=idle in transaction")
    assert "gate4.precedent_not_adopted" not in rules(check(case, judgment))


def test_low_score_precedent_needs_no_decision(ledger, judgment):
    judgment["kb_adoption"] = {"precedent_matched": None, "precedent_id": CASE, "precedent_note": "核对过，不同"}
    assert "gate4.precedent_not_adopted" not in rules(check(with_case(ledger, score=0.2), judgment))


def test_mandatory_rule_not_relaxed(ledger, judgment):
    """规范条目不放宽:没有相反实测,文字说明再具体也要采用。"""
    hits = {"rules": [{"id": RULE, "title": "空闲事务连接必须由应用侧回收", "rule": "空闲事务连接必须由应用侧回收",
                       "severity": "error", "score": 0.9}]}
    judgment["kb_adoption"] = {"precedent_note": "知识库无匹配先例",
                               "not_adopted_reason": "空闲事务连接由应用侧回收这条与本次不同", "rejected_precedent_evidence_ids": ["E1"]}
    assert "gate4.rule_not_adopted" in rules(check(replace(ledger, kb_hits=hits), judgment))
