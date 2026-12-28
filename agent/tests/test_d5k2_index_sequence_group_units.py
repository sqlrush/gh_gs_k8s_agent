"""「补建……索引」认成建索引、「将 模式.seq_xxx 推进到……」认成序列(v1.7.7 第 15 轮,B 组留下的两条发现)。

B 组(wp177/r15-d5k2b)用第 14 轮 13 个试次 render 提交的 actions 原样核对时发现:
- 「补建」和「索引」之间夹着「以 cust_id 为前导列的」这类带列名的修饰,超过 _KIND_PATTERNS 建索引的 14 字间隔,
  tier() 判成只读查询,不补五要素(H-WLC-06-loop sGArYA3 的 title;tudoS4y 两条去掉括号里的语句后同样);
- H-WLC-01-loop dLEh2hm 第一条「由 DBA 将 acct.seq_voucher_id 推进到……」没写「序列」二字,归到「维护」,
  回退写成「按记下的取值恢复」,风险与复验也是通用的,应归「序列」。
原文取自 eval/harbor/jobs/h-v177-quality14-legacy/<试次>/agent/trajectory.json 最后一次 render 的 heredoc。
"""
import pytest

from common.evidence import action_defaults as ad
from common.evidence import action_policy as ap
from common.evidence.schema import ActionItem

SGARYA3_TITLE = "核实后为缺失前导索引的外键子表补建以 cust_id 为前导列的索引"
TUDOS4Y = ("在低峰窗口为子表 acct.t_invoice 补建以 cust_id 为前导列的索引，需人工执行。",      # 原文去掉括号里的语句
           "在低峰窗口为子表 acct.t_payment 补建以 cust_id 为前导列的索引，需人工执行。")
DLEH2HM_SEQ = "协调暂停相关写入后，由 DBA 将 acct.seq_voucher_id 推进到表 acct.t_voucher 当前最大 voucher_id"


def _act(text, **kw):
    return ActionItem.from_dict({"text": text, "priority": "P1", **kw})


@pytest.mark.parametrize("text", [SGARYA3_TITLE, *TUDOS4Y, "由 DBA 经审批后补建外键列 cust_id 上的前导索引"])
def test_rebuild_missing_index_with_a_column_in_between_is_a_production_change(text):
    act = _act(text)
    assert ap.tier(act) == ap.TIER_CHANGE, text
    assert ap.group(act) == "建索引", text
    done = ap.complete(act)
    assert done.rollback == ad.ROLLBACK["建索引"] and (done.risk_reason, done.verify) == ad.RISK_VERIFY["建索引"]


@pytest.mark.parametrize("text", [
    DLEH2HM_SEQ,
    "经审批后由 DBA 推进 acct.seq_voucher_id 到 120501",
    "由 DBA 将 rpt.t_order_seq 校正到表内最大键值之后",
])
def test_advancing_a_sequence_named_by_its_object_falls_in_the_sequence_category(text):
    act = _act(text)
    assert ap.tier(act) == ap.TIER_CHANGE and ap.group(act) == "序列", text
    assert ap.complete(act).rollback == ad.ROLLBACK["序列"]


@pytest.mark.parametrize("text, tier", [
    ("核对 acct.t_invoice 上是否已有以 cust_id 为前导列的索引", ap.TIER_READ),
    ("核对本次迁移导入方式及其他迁入表的序列同步状态，并在迁移流程中固化序列校准步骤", None),   # B 组判成流程规范,不在这里定档
    ("查看 acct.seq_voucher_id 的当前值与表内最大键值", ap.TIER_READ),
])
def test_reading_an_index_or_a_sequence_is_not_regrouped(text, tier):
    act = _act(text)
    if tier is not None:
        assert ap.tier(act) == tier, text
    assert ad.text_group(text) != "序列" and "建索引" not in ap._operations(act), text
