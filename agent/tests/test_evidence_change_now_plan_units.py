"""写作素材 · 变更归因核对写出「现在的计划改走哪个索引、什么列序」(common/evidence/asked.py,1.6.1-r2)。

机制:计划证据里「历史计划用过、现在索引目录里没有的索引」落在根因表上时,从同一条计划证据里解析现行计划的
「Index Scan / Index Only Scan / Bitmap Index Scan using <索引> on <表>」与索引目录里它的列序
(「CREATE INDEX <索引> ON …(<列>)」或「<索引>(<列>)」),结论写成「…被删…；现在的计划改走 <索引>（<列序>）」;
只取根因表上的索引,被删的索引本身不算;解析不到就保持原结论,不编。该计划证据算已引用。样例是通用假名字。
"""
from common.evidence import asked
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ConfirmCheck, RootCause

Q = "上线了一个版本之后越来越慢，是这次变更引起的吗"
LOST = "历史计划用过、现在索引目录里没有的索引(实测):idx_demo_old(表 t_demo,语句 1001 在某时刻用过)。"
PLAN = ("估算执行计划：Aggregate\n  ->  Index Scan using idx_demo_new on t_demo  (cost=0.00..1.00 rows=1 width=5)\n"
        "        Index Cond: (c_range >= x)。已核对索引目录：CREATE UNIQUE INDEX pk_demo ON s.t_demo USING btree (id)；"
        "CREATE INDEX idx_demo_new ON s.t_demo USING btree (c_range, c_eq) TABLESPACE pg_default。")


def _item(eid, source, category, objects, summary="示例"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "summary": summary, "value": 1, "objects": list(objects)})


def _root(obj, eids):
    return RootCause(title="示例根因", app_view="", db_mechanism="", primary_object=obj, evidence_ids=tuple(eids),
                     confirm_check=ConfirmCheck(exists_ids=tuple(eids)), id="RC1")


def _verdict(summary, *extra):
    plan = _item("E2", "sqltune.plan", "sql", ["s.t_demo"], summary)
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=(plan,) + extra, query_text=Q)
    lines, used, _ = asked.change_attribution(ledger, [_root("s.t_demo", ["E2"])], False)
    return lines[3], used


def test_the_current_plan_index_and_its_column_order_are_parsed_from_the_same_plan_evidence():
    verdict, used = _verdict(PLAN + LOST)
    assert "idx_demo_old（表 t_demo）" in verdict and "被删的索引在目录里看不到" in verdict
    assert "现在的计划改走 idx_demo_new（c_range, c_eq）" in verdict
    assert "变更与根因相关" in verdict and used == {"E2"}


def test_the_index_name_with_parenthesised_columns_also_gives_the_column_order():
    summary = PLAN.split("。已核对")[0] + "。索引目录：pk_demo(id)；idx_demo_new(c_range, c_eq)。" + LOST
    verdict, _ = _verdict(summary)
    assert "现在的计划改走 idx_demo_new（c_range, c_eq）" in verdict


def test_nothing_parsed_keeps_the_verdict_as_it_was():
    verdict, used = _verdict("估算执行计划（略）。" + LOST)
    assert "现在的计划改走" not in verdict
    assert "idx_demo_old（表 t_demo）" in verdict and "变更与根因相关" in verdict and used == {"E2"}


def test_an_index_without_a_catalog_entry_is_named_without_a_column_order():
    verdict, _ = _verdict(PLAN.split("。已核对")[0] + "。" + LOST)
    assert "现在的计划改走 idx_demo_new，变更与根因相关" in verdict


def test_with_several_indexes_only_the_root_table_ones_are_taken():
    summary = (PLAN + "  ->  Index Only Scan using idx_far_x on t_far  (cost=0.00..1.00 rows=1 width=5)。"
               "CREATE INDEX idx_far_x ON s.t_far USING btree (k)。"
               "  ->  Bitmap Index Scan using idx_demo_old on t_demo。" + LOST)
    verdict, _ = _verdict(summary)
    assert "现在的计划改走 idx_demo_new（c_range, c_eq），" in verdict
    assert "idx_far_x" not in verdict and "改走 idx_demo_old" not in verdict


def test_no_lost_index_means_no_current_plan_sentence():
    changes = _item("E1", "triage.changes", "change", ["s.t_new"])
    verdict, used = _verdict(PLAN, changes)
    assert "现在的计划改走" not in verdict and "E2" not in used
