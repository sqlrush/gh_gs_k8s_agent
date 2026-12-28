"""生产变更的类别与五要素底座(v1.7.7 第 15 轮 R5,action_defaults / action_policy.group / complete)。

现场(第 14 轮 D5 / K2 调查 r14-findings-d5k2.md S18):
- 「由 DBA 在维护窗口重建 acct.ux_trade_no」没带「索引」二字,被归成建索引,补的回退是「删除新建的索引」;
- 删复制槽(NR-05 drs_cdc_ora01)落到「维护」,回退写成「按记下的取值恢复」——删掉的槽恢复不了;
- 授权、连接上限、持久化改造没有自己的回退;应用发布、作业、序列、补数、重建索引、触发器、结束会话、连接上限
  只补回退、不补风险和复验(NR-04 uiMCQG2 的应用改写:Astra 两张判缺风险与上线后复验)。
固定句(兜底、收尾、白名单区块)写五要素时用 elements(类别),与 complete 补进处置的是同一份措辞。
"""
import pathlib
import re
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import action_defaults as ad  # noqa: E402
from common.evidence import action_policy as ap  # noqa: E402
from common.evidence.schema import ActionItem  # noqa: E402

# 现场 NR-04 uiMCQG2 render 提交里第二条处置的正文(原在 action 字段)
UIMCQG2_APP = ("在确认 mch.f_split_part_n 无副作用且同一查询内结果一致后，应用侧将过滤条件中的函数调用改为子查询提前计算一次"
               "或由应用代码提前拆分传参（需人工修改代码并走发版流程）。")
EMPTY_ROLLBACK = re.compile(r"回退方案|回退计划|评估[^。；]{0,12}回滚影响")


def _act(**kw):
    base = {"priority": "P1", "owner": "dba", "text": "", "evidence_ids": ["E1"]}
    return ActionItem.from_dict({**base, **kw})


PROBES = [   # (处置, 类别)
    (_act(text="由 DBA 在维护窗口重建 acct.ux_trade_no"), "重建索引"),
    (_act(text="经审批后由 DBA 重建 idx_t_order_cust（并发方式）"), "重建索引"),
    (_act(text="由 DBA 经审批后执行 SELECT pg_drop_replication_slot('drs_cdc_ora01')"), "删复制槽"),
    (_act(text="确认下游已废弃后，由 DBA 人工移除该槽"), "删复制槽"),
    (_act(text="由 DBA 经审批后执行 GRANT USAGE ON SCHEMA acct TO rpt_user"), "授权"),
    (_act(text="由 DBA 经审批后授予 rpt_user 对 acct.t_account 的 SELECT 权限"), "授权"),
    (_act(text="由 DBA 评估容量、审批后调整库级上限"), "连接上限"),
    (_act(text="经审批后执行 ALTER DATABASE coredb CONNECTION LIMIT 600"), "连接上限"),
    (_act(text="由 DBA 经审批在维护窗口新建普通表，迁移校验后切换表名"), "持久化改造"),
    (_act(text="把 rpt.t_daily_sum 改为普通表：ALTER TABLE rpt.t_daily_sum SET LOGGED"), "持久化改造"),
    (_act(kind="改语句", owner="app", target="2650917384", text=UIMCQG2_APP), "应用发布"),
]
# 调查点名要补风险与复验的类别(其余数据库侧几类原来就有)
RISK_VERIFY_KINDS = ("应用发布", "作业", "序列", "补数", "重建索引", "触发器", "结束会话", "连接上限",
                     "删复制槽", "授权", "持久化改造")


@pytest.mark.parametrize("act,kind", PROBES)
def test_probe_disposals_fall_in_their_own_category(act, kind):
    assert ap.tier(act) == ap.TIER_CHANGE
    assert ap.group(act) == kind


@pytest.mark.parametrize("act,kind", PROBES)
def test_complete_fills_risk_rollback_and_verify_for_every_probe(act, kind):
    done = ap.complete(act)
    assert done.rollback == ad.ROLLBACK[kind]
    assert done.risk_reason and done.verify, (kind, done.risk_reason, done.verify)
    assert not any(EMPTY_ROLLBACK.search(t) for t in (done.rollback, done.risk_reason, done.verify))


def test_every_named_category_has_its_own_rollback_risk_and_verify():
    for kind in RISK_VERIFY_KINDS:
        assert ad.ROLLBACK.get(kind), kind
        risk, verify = ad.RISK_VERIFY.get(kind, ("", ""))
        assert risk and verify, kind


def test_irreversible_changes_say_so_and_give_the_recovery_path():
    slot = ad.ROLLBACK["删复制槽"]
    assert "撤不回" in slot and "重建" in slot and "重新初始化" in slot, slot
    assert ad.ROLLBACK["删复制槽"] != ad.ROLLBACK["维护"]
    assert "撤不回" in ad.ROLLBACK["结束会话"]
    assert "catalog_xmin" in ad.RISK_VERIFY["删复制槽"][1]


@pytest.mark.parametrize("kind", RISK_VERIFY_KINDS + ("建索引", "调参数", "维护"))
def test_elements_sentence_carries_risk_rollback_and_verify_without_empty_words(kind):
    line = ad.elements(kind)
    assert "风险" in line and ad.stated(line) and re.search(r"复验|复查|核对", line), line
    assert ad.ROLLBACK[kind] in line and ad.RISK_VERIFY[kind][0] in line and ad.RISK_VERIFY[kind][1] in line
    assert not EMPTY_ROLLBACK.search(line), line
    assert not re.search(r"素材|台账|证据门|题号|评测", line), line


def test_existing_categories_keep_their_wording():
    """原有类别的回退、风险、复验一字不改(候选处置 A 形态现在 16 张全过,不动它们的措辞)。"""
    assert ad.ROLLBACK["建索引"].startswith("效果不佳或拖慢写入时删除新建的索引")
    assert ad.RISK_VERIFY["建索引"][0] == "建索引期间占用 IO 和 CPU，普通建索引会挡住这张表的写入"
    assert ap.group(_act(text="于维护窗口人工执行索引重建：REINDEX INDEX acct.ux_trade_no")) == "重建索引"
    assert ap.group(_act(kind="建索引", text="CREATE INDEX CONCURRENTLY idx_t_invoice_cust_id ON acct.t_invoice (cust_id)")) \
        == "建索引", "建索引语句里的 idx_ 名字不算重建"
