"""写作素材 · 用户子问题必答槽位与变更归因核对(common/evidence/asked.py)。

钉住:
- 问题里显式的「会不会再来 / 要不要回滚 / 影响多大 / 要不要处理」逐一列成必答项,引用用户原话那一小句;
  潜在根因出口下「会不会再来」的口径是原因确认前仍可能再来,并给不依赖确证的防复发措施,不许「现在正常所以不会再来」;
- 用户把问题归到上线 / 变更上且有已确证根因时,拿变更类读数点名的对象(DDL、参数,不含统计 / 回收更新)与根因对象比对:
  不相交 → 只说变更清单里没看到直接涉及根因对象的项、要对照变更单核对,不断言回滚无效(统计类根因写明统计信息不随
  应用版本回滚);相交 → 变更与根因相关;
  用到的变更读数编号返回给调用方,算已引用(不整体列进正文禁提);潜在根因出口、题面没说变更时不给。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import asked  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import ConfirmCheck, RootCause  # noqa: E402


def _item(eid, source, category, objects, summary="示例"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "summary": summary, "value": 1, "objects": list(objects)})


def _ledger(query, items):
    return EvidenceLedger(ledger_id="L-test", instance_key="k", env_summary="", items=tuple(items), query_text=query)


def _root(obj, eids, title="示例根因"):
    return RootCause(title=title, app_view="", db_mechanism="", primary_object=obj, evidence_ids=tuple(eids),
                     confirm_check=ConfirmCheck(exists_ids=tuple(eids)), id="RC1")


def test_sub_questions_follow_the_order_in_the_question_and_quote_the_clause():
    qs = asked.sub_questions("昨天下午库很慢，影响多大？当时什么原因，会不会再来")
    assert [q.kind for q in qs] == ["impact", "recurrence"]
    assert qs[1].quote == "会不会再来" and qs[0].quote == "影响多大"


def test_no_sub_question_no_section():
    assert asked.sub_question_lines("现在为什么慢", potential=True) == []


def test_recurrence_under_potential_cannot_say_it_will_not_come_back():
    lines = asked.sub_question_lines("当时什么原因，还会不会再出现？", potential=True)
    assert lines[1].startswith("### 用户问到的子问题")
    assert "原因确认前仍可能再来" in lines[2] and "不能因为现在已恢复就说不会再来" in lines[2]
    confirmed = asked.sub_question_lines("当时什么原因，还会不会再出现？", potential=False)
    assert "根因不消除就会再来" in confirmed[2]


def test_rollback_and_handle_questions_are_slots():
    kinds = [q.kind for q in asked.sub_questions("上线后变慢了，要不要回滚？需不需要重启")]
    assert kinds == ["rollback", "handle"]


def test_change_objects_without_root_object_say_rollback_does_not_help():
    items = [_item("E1", "record:gaussdb-changes", "DDL 变更", ["public.t_other"]),
             _item("E2", "record:gaussdb-changes", "统计/回收更新", ["public.t_demo"]),
             _item("E3", "triage.stats_skew", "统计信息失真", ["public.t_demo"])]
    ledger = _ledger("下午上线后今天明显变慢，要不要回滚", items)
    lines, used, changed = asked.change_attribution(ledger, [_root("public.t_demo", ["E3"])], potential=False)
    assert "public.t_other" in lines[2] and "public.t_demo" in lines[2]
    assert "不含根因对象" in lines[3] and "统计信息不随应用版本回滚" in lines[3]
    assert used == {"E1"} and changed == ["public.t_other"]    # 统计 / 回收更新不算「改了哪个对象」


def test_change_objects_overlapping_the_root_say_they_are_related():
    items = [_item("E1", "record:gaussdb-changes", "DDL 变更", ["public.t_demo"]),
             _item("E2", "triage.lock_chain", "lock", ["pid=4321"])]
    ledger = _ledger("发版之后就卡住了", items)
    lines, used, _ = asked.change_attribution(ledger, [_root("pid=4321", ["E2"], "持锁会话挡住了 public.t_demo 的写入"),
                                                       _root("public.t_demo", ["E2"])], potential=False)
    assert "变更涉及根因对象 public.t_demo" in lines[3]
    assert used == {"E1"}


def test_no_attribution_for_potential_or_when_the_question_is_not_about_a_change():
    items = [_item("E1", "record:gaussdb-changes", "DDL 变更", ["public.t_other"]),
             _item("E3", "triage.stats_skew", "统计信息失真", ["public.t_demo"])]
    roots = [_root("public.t_demo", ["E3"])]
    assert asked.change_attribution(_ledger("上线后变慢", items), roots, potential=True) == ([], set(), [])
    assert asked.change_attribution(_ledger("为什么变慢", items), roots, potential=False) == ([], set(), [])
    assert asked.change_attribution(_ledger("上线后变慢", items[1:]), roots, potential=False) == ([], set(), [])


def _ddl_event(kind, obj):
    return {"ts": "2030-01-01 10:00:00", "summary": "DDL 对象目录(%s): %s" % (kind, obj), "objects": [obj]}


def _triage_ledger(query, timeline, root_item):
    """首诊自己的变更证据(triage.changes,对象是 DDL 目录里的对象),不依赖 record。"""
    changes = _item("E1", "triage.changes", "change", ["public.t_new", "public.pk_t_new", "public.idx_t_any"])
    return EvidenceLedger(ledger_id="L-test", instance_key="k", env_summary="", items=(changes, root_item),
                          query_text=query, timeline=tuple(timeline))


def test_triage_change_objects_are_compared_without_record():
    timeline = [_ddl_event("r", "public.t_new"), _ddl_event("i，主键索引", "public.pk_t_new")]
    root = _item("E2", "triage.lock_chain", "lock", ["public.t_demo"])
    ledger = _triage_ledger("昨晚上线以后今天交易卡住，要不要回滚", timeline, root)
    lines, used, changed = asked.change_attribution(ledger, [_root("public.t_demo", ["E2"])], potential=False)
    assert used == {"E1"} and "变更清单里没看到直接涉及根因对象的项" in lines[3]
    assert "解决不了" not in lines[3] and "对照变更单或审计日志核对" in lines[3]
    assert changed[:2] == ["public.t_new", "public.pk_t_new"]


def test_non_primary_index_in_the_change_blocks_the_rollback_verdict():
    timeline = [_ddl_event("r", "public.t_new"), _ddl_event("i，非主键索引", "public.idx_t_any")]
    root = _item("E2", "triage.lock_chain", "lock", ["public.t_demo"])
    ledger = _triage_ledger("上线后变慢，要不要回滚", timeline, root)
    lines, _, _ = asked.change_attribution(ledger, [_root("public.t_demo", ["E2"])], potential=False)
    assert "非主键索引 public.idx_t_any" in lines[3] and "先核对再判断回滚是否有效" in lines[3]
    assert "回滚这次变更解决不了" not in lines[3]


def test_root_objects_are_listed_once():
    root = _item("E2", "triage.stats_skew", "统计信息失真", ["public.t_demo", "T_DEMO", "public.t_demo"])
    ledger = _triage_ledger("上线后变慢", [_ddl_event("r", "public.t_new")], root)
    lines, _, _ = asked.change_attribution(ledger, [_root("public.t_demo", ["E2"])], potential=False)
    assert lines[2].endswith("根因对象=public.t_demo")


def test_change_notes_carry_the_rebuild_and_change_ticket_points_for_statement_roots():
    root = _item("E2", "triage.cpu_sessions", "sql", ["1001"])
    ledger = _triage_ledger("昨晚上线以后这条查询变慢了，是这次变更引起的吗", [], root)
    lines = asked.change_notes(ledger, [_root("1001", ["E2"])])
    assert lines[1].startswith("### 变更解读要点")
    assert "对照上线变更单" in lines[2] and "CREATE INDEX CONCURRENTLY" in lines[3] and "DBA 人工执行" in lines[3]
    assert not lines[2].startswith("- -") and not lines[3].startswith("- -")


def test_no_change_notes_for_stats_or_lock_roots_or_unrelated_questions():
    stats = _item("E2", "triage.stats_skew", "统计信息失真", ["public.t_demo"])
    lock = _item("E2", "triage.lock_chain", "lock", ["pid=4321"])
    assert asked.change_notes(_triage_ledger("上线后变慢", [], stats), [_root("public.t_demo", ["E2"])]) == []
    assert asked.change_notes(_triage_ledger("加索引的上线操作卡住", [], lock), [_root("pid=4321", ["E2"])]) == []
    sql = _item("E2", "triage.cpu_sessions", "sql", ["1001"])
    assert asked.change_notes(_triage_ledger("这条查询为什么慢", [], sql), [_root("1001", ["E2"])]) == []


def test_sql_prefixed_and_bare_statement_ids_are_one_root_object():
    root = _item("E2", "triage.cpu_sessions", "sql", ["1001", "app-x", "public.t_demo", "T_DEMO"])
    ledger = _triage_ledger("上线后变慢", [_ddl_event("r", "public.t_new")], root)
    lines, _, _ = asked.change_attribution(ledger, [_root("SQL 1001", ["E2"])], potential=False)
    assert lines[2].endswith("根因对象=SQL 1001、app-x、public.t_demo")
