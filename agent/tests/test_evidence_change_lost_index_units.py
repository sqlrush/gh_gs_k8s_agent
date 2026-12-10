"""写作素材 · 变更归因核对认「历史计划用过、现在没有的索引」(common/evidence/asked.py,1.6.1-r2)。

机制:变更对象原先只取自 DDL 对象目录,目录只列现存对象,被删的索引看不到;变更对象与根因对象不相交时还断言
「回滚解决不了」。现在计划证据里「历史计划用过、现在索引目录里没有的索引」落在根因表上时判相关(回滚应用版本带不回
被删的索引,要对照变更单核对后在线补回),该计划证据算已引用;其余不相交的只说变更清单里没看到直接涉及根因对象的项,
不断言回滚无效。统计类根因那一支不变。样例是通用假名字。
"""
from common.evidence import asked
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ConfirmCheck, RootCause

Q = "十来分钟前上线了一个版本，之后越来越慢，是这次变更引起的吗"
LOST = ("语句 1001 的计划证据。突然变慢:始于某时段。历史计划用过、现在索引目录里没有的索引(实测):"
        "idx_demo_a(表 t_demo,语句 1001 在某时刻用过);idx_far_b(表 t_far,语句 1002 在某时刻用过)。运行态计划(略)")


def _item(eid, source, category, objects, summary="示例"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "summary": summary, "value": 1, "objects": list(objects)})


def _root(obj, eids):
    return RootCause(title="示例根因", app_view="", db_mechanism="", primary_object=obj, evidence_ids=tuple(eids),
                     confirm_check=ConfirmCheck(exists_ids=tuple(eids)), id="RC1")


def _ledger(*items):
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=tuple(items), query_text=Q)


def test_a_lost_index_on_the_root_table_makes_the_change_related():
    changes = _item("E1", "triage.changes", "change", ["public.t_new", "public.pk_t_new"])
    plan = _item("E2", "sqltune.plan", "sql", ["public.t_demo"], LOST)
    lines, used, _ = asked.change_attribution(_ledger(changes, plan), [_root("public.t_demo", ["E2"])], False)
    verdict = lines[3]
    assert "idx_demo_a（表 t_demo）" in verdict and "idx_far_b" not in verdict
    assert "变更与根因相关" in verdict and "回滚应用版本带不回被删的索引" in verdict
    assert "解决不了" not in verdict and used == {"E1", "E2"}


def test_lost_index_counts_even_when_the_catalog_shows_no_change_objects():
    plan = _item("E2", "sqltune.plan", "sql", ["public.t_demo"], LOST)
    lines, used, changed = asked.change_attribution(_ledger(plan), [_root("public.t_demo", ["E2"])], False)
    assert "DDL 对象目录里没看到" in lines[2] and "变更与根因相关" in lines[3]
    assert used == {"E2"} and changed == []


def test_a_lost_index_on_another_table_does_not_count():
    changes = _item("E1", "triage.changes", "change", ["public.t_new"])
    plan = _item("E2", "sqltune.plan", "sql", ["public.t_other"], LOST.replace("t_demo", "t_x"))
    lines, used, _ = asked.change_attribution(_ledger(changes, plan), [_root("public.t_other", ["E2"])], False)
    assert "变更清单里没看到直接涉及根因对象的项" in lines[3] and "解决不了" not in lines[3]
    assert used == {"E1"}


def test_stats_root_keeps_the_rollback_does_not_restore_statistics_point():
    changes = _item("E1", "triage.changes", "change", ["public.t_new"])
    stats = _item("E2", "triage.stats_skew", "统计信息失真", ["public.t_demo"])
    lines, _, _ = asked.change_attribution(_ledger(changes, stats), [_root("public.t_demo", ["E2"])], False)
    assert "统计信息不随应用版本回滚" in lines[3]
