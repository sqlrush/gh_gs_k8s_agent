"""重建索引的处置句按原句采用(v1.7.3)。

曾经:写作投影只认「建索引 / 创建」这类动词。「由 DBA 在低峰窗口重建 <表> 的全局唯一索引 <索引>(可执行 REINDEX INDEX
<索引>)」被判成「处置正文缺少可采用的做法」整条舍弃,处置方向只剩泛泛的提示。
现在:
  · 「重建(全局 / 唯一)索引 <对象>」「REINDEX INDEX <对象>」「ALTER INDEX <对象> REBUILD」在对象出现在所引索引读数里时
    按原句采用;对象写「模式.索引」或只写索引名都行;
  · 句首的执行人、「在低峰窗口 / 业务低峰时 / 经审批后」不改变动作,一并保留;
  · 对象不在读数里、括注给的是别的对象或别的语句、「若……则重建」这类真条件、删除等别的动作照旧不采用。
名称、数字都是合成输入。
"""
import time

import pytest

from common.evidence import corrections, index_rebuild
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ActionItem
from common.evidence.submission import prepare_submission
from common.skillrecord import whitelist as wlrec

COLS = ["nspname", "table_name", "index_name", "indisready", "indisvalid"]
ROWS = [["s1", "t_orders", "ix_orders_day", "t", "t"], ["s1", "t_orders", "ux_orders_no", "f", "t"]]
ORIGINAL = ("由 DBA 在低峰窗口重建 s1.t_orders 的全局唯一索引 ux_orders_no（可执行 REINDEX INDEX s1.ux_orders_no），"
            "恢复后按 order_no 查询重新走索引")


def _ledger():
    payload = {"entry": {"id": "9001", "name": "ext.probe_idx", "origin": "ours", "sources": ["pg_index", "pg_class"]},
               "params": {"schema_name": "s1", "table_name": "t_orders"}, "exec_db": "postgres", "raw_rows": 2,
               "truncated": False, "local_sql": None, "columns": COLS, "rows": ROWS, "row_count": 2,
               "saved_to": None, "fetched_at": "2030-01-02 10:00:00"}
    items = [EvidenceItem("E1", "triage.time_model", "本次前台采样：活跃会话 0 个，等锁会话 0 个", category="time_model",
                          metric="active_sessions", value=0, ts="2030-01-02 09:59:50")]
    readings = [it for it in wlrec.convert(payload) if it["metric"] != wlrec.OVERVIEW]
    for n, row in enumerate(readings, 2):
        items.append(EvidenceItem("E%d" % n, "record:gaussdb-whitelist run", row["summary"], category=row["category"],
                                  metric=row["metric"], value=row["value"], objects=tuple(row["objects"]), ts=row["ts"]))
    return EvidenceLedger("20300102-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=tuple(items),
                          started_at=time.time(), query_text="按单号查 s1.t_orders 变慢",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _rows():
    return [it for it in _ledger().items if it.id == "E3"]


def _step(text):
    act = ActionItem(priority="P1", owner="dba", text=text, target="s1.ux_orders_no")
    return corrections.action_step(text, _rows(), "", action=act)


def test_rebuild_with_a_window_and_a_statement_aside_is_adopted():
    # 句首执行人与低峰窗口保留,括注里同一对象的语句保留,句末的效果预测舍去
    assert _step(ORIGINAL) == ("由 DBA 在低峰窗口重建 s1.t_orders 的全局唯一索引 ux_orders_no"
                               "（可执行 REINDEX INDEX s1.ux_orders_no）")


@pytest.mark.parametrize("text", [
    "由 DBA 经审批后人工重建全局索引 s1.ux_orders_no",
    "经审批后，由 DBA 重建索引 ux_orders_no",
    "业务低峰时重建唯一索引 s1.ux_orders_no",
    "REINDEX INDEX s1.ux_orders_no",
    "在维护窗口内执行 ALTER INDEX ux_orders_no REBUILD",
    "由 DBA 重建索引 s1.ux_orders_no",
])
def test_rebuild_wordings_are_adopted_when_the_index_is_read(text):
    assert _step(text) == text


@pytest.mark.parametrize("text", [
    "由 DBA 在低峰窗口重建全局索引 s1.ux_other",
    "由 DBA 在低峰窗口重建 s1.t_other 的全局唯一索引 ux_orders_no",
    "由 DBA 在低峰窗口重建全局索引 s1.ux_orders_no（可执行 REINDEX INDEX s1.ux_other）",
    "由 DBA 在低峰窗口重建全局索引 s1.ux_orders_no（可执行 DROP INDEX s1.ux_orders_no）",
    "经审批后，由 DBA 重建索引 s1.ux_orders_no 并删除 s1.t_orders 的历史分区",
])
def test_rebuild_of_an_unread_object_or_with_extra_statements_is_dropped(text):
    assert _step(text) == ""


@pytest.mark.parametrize("text", [
    "若 s1.ux_orders_no 仍不可用则在低峰窗口重建全局索引 s1.ux_orders_no",
    "由 DBA 在低峰窗口删除 s1.t_orders 的全局唯一索引 ux_orders_no",
    "由 DBA 经审批后删除索引 s1.ux_orders_no",
])
def test_true_conditions_and_other_actions_keep_the_old_logic(text):
    assert not index_rebuild.rebuild_clause(text, _rows())
    assert _step(text) == ""


def test_qualifiers_only_lead_a_following_rebuild():
    rows = _rows()
    assert index_rebuild.leads_rebuild("经审批后，", ["由 DBA 重建索引 ux_orders_no"], rows)
    assert not index_rebuild.leads_rebuild("经审批后，", ["由 DBA 断开相关会话"], rows)
    assert not index_rebuild.leads_rebuild("若仍不可用，", ["由 DBA 重建索引 ux_orders_no"], rows)


def test_the_index_must_be_named_in_an_index_reading():
    other = [EvidenceItem("E9", "record:gaussdb-whitelist run", "条目 #9002：relname=t_orders，n_live_tup=10",
                          category="x", metric="n_live_tup", value=10, objects=("relname=t_orders",))]
    assert not index_rebuild.rebuild_clause("REINDEX INDEX t_orders", other)
    assert index_rebuild.rebuild_clause("REINDEX INDEX ux_orders_no", _rows())


def test_submission_keeps_the_rebuild_action_as_its_adopted_step():
    judgment = {"status": "potential", "root_causes": [{
        "id": "RC1", "title": "s1.t_orders 上的索引 s1.ux_orders_no 状态异常，按单号查询用不上它",
        "primary_object": "s1.t_orders", "evidence_ids": ["E3"], "missing": "还差故障时段的执行计划"}],
        "actions": [{"priority": "P1", "owner": "dba", "text": ORIGINAL, "evidence_ids": ["E3"],
                     "target": "s1.ux_orders_no", "manual": True, "root_cause_id": "RC1"}],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "知识库没有对应先例", "adopted_rule_ids": []}}
    checked = prepare_submission(_ledger(), judgment)
    assert not checked.result.violations, checked.result.violations
    (action,) = checked.judgment.actions
    assert action.text.startswith("由 DBA 在低峰窗口重建 s1.t_orders 的全局唯一索引 ux_orders_no")
    assert "REINDEX INDEX s1.ux_orders_no" in action.text and "恢复后" not in action.text
