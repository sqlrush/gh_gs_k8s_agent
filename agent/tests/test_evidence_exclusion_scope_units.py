"""写作素材 · 「正文禁提」不得与正文要写的内容冲突(common/evidence/asked.py、renderer.py,1.6.1-r2)。

机制:
  1. 快照号是口径(实际评估的是哪一段、基线取哪一段):快照对象、写着快照号的读数,引用没引用都不进禁提;
  2. 没被引用、却与已引用证据共用同一个带小数读数的条目(技能实测复述首诊的总耗时、增量等待类):是同一件事的另一种写法,
     不进禁提;读数不同的照旧列;
  3. 所问窗口内语句级实测没被采用时,禁提只写「不要把 SQL N 写成原因(理由)」,语句号与表名本身不禁;
     语句号就是根因对象时不写;别的来源(如 Top SQL)不再把同一个号单列成裸号;
  4. 根因在库外(读写量持平、单次 IO 变慢)时,「近 N 小时 DDL 0 项」这类库内变更读数是排除库内原因的依据,
     写进正文「已排除的库内原因」,不进禁提;根因在库内时照旧;
  5. 处置的选择理由「位于本次实测阻塞链的根部」只给锁链来源,别的候选给与证据相符的说法。
样例是通用假名字与虚构数值。
"""
from common.evidence import asked, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.triage import candidates
from common.triage import wait_event_delta as twed

LOCK_ROOT_TEXT = "该会话位于本次实测阻塞链的根部。"


def _item(eid, source, summary, metric="m", objects=(), value=1.0, category="time_model"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "summary": summary, "value": value, "objects": list(objects)})


def _ledger(*items, query="昨天下午那段时间为什么慢"):
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text=query, items=items)


def _judgment(*eids, title="", status="confirmed"):
    roots = [{"candidate_id": e} if not title else {"title": title, "primary_object": "x", "evidence_ids": [e],
                                                    "missing": "需主机侧监控确认"} for e in eids]
    return StructuredJudgment.from_dict({"status": status, "root_causes": roots})


ROOT = _item("E1", "triage.time_model", "故障段数据库总耗时 123456.7 ms，磁盘 IO 等待 45678.9 ms，为基线的 3 倍",
             metric="dominant_wait_delta_ms", objects=("DataFileRead",))


def test_snapshot_bearing_readings_are_scope_not_exclusions():
    window = _item("E2", "triage.window_wdr", "包住所问时段的 WDR 快照 31 → 快照 32 这一段回滚 7 次")
    other = _item("E3", "triage.other", "别的读数 5 次")
    lines = renderer._excluded_brief(_ledger(ROOT, window, other), _judgment("E1"), {"E1"}, ["10:00 快照 31 打点"])
    assert lines == ["- 别的读数 5 次"]


def test_restating_a_cited_reading_is_not_excluded_but_other_readings_are():
    same = _item("E2", "skill.wdr", "数据库总耗时：故障段 123456.7ms vs 基线段 99999.1ms")
    same_obj = _item("E3", "skill.wdr", "等待类", objects=("最大增量等待类 磁盘 IO 等待：45678.9ms",))
    differ = _item("E4", "skill.wdr", "数据库总耗时：另一段 555555.5ms")
    lines = renderer._excluded_brief(_ledger(ROOT, same, same_obj, differ), _judgment("E1"), {"E1"}, [])
    assert lines == ["- 数据库总耗时：另一段 555555.5ms"]


def _delta(eid, sid, calls, base_calls, avg, base_avg, metric="sql_window_total_ms"):
    return _item(eid, "triage.sql_delta",
                 "语句 %s：故障窗口与基线的累计耗时 1.0 / 1.0 ms，调用 %d / %d 次，单次 %.1f ms / %.1f ms；累计增加 1.0 ms"
                 % (sid, calls, base_calls, avg, base_avg), metric=metric, objects=(sid, "s1.t_demo", "t_demo"),
                 category="sql")


def test_unadopted_window_statement_is_excluded_only_as_a_cause():
    flat_slower = _delta("E2", "7001", 1000, 1010, 3.0, 2.0)
    flat = _delta("E3", "7002", 500, 500, 2.0, 2.0)
    surge = _delta("E4", "7003", 900, 100, 2.0, 2.0, metric="sql_calls_surge")
    lines = renderer._excluded_brief(_ledger(ROOT, flat_slower, flat, surge), _judgment("E1"), {"E1"}, [])
    assert lines == ["- 不要把 SQL 7001 写成原因（它调用量持平、只受影响）",
                     "- 不要把 SQL 7002 写成原因（它调用量持平）",
                     "- 不要把 SQL 7003 写成原因（本次结论没有采用它）"]
    assert not any("t_demo" in line for line in lines)


def test_a_statement_already_excluded_as_a_cause_is_not_listed_again_as_a_bare_id():
    flat = _delta("E2", "7001", 500, 500, 2.0, 2.0)
    top = _item("E3", "skill.wdr", "Top SQL：7001 的 DB time 上升", objects=("7001",))
    named = _item("E4", "skill.wdr", "另一处写法", objects=("SQL 7001", "sql_id=7001"))
    other = _item("E5", "skill.wdr", "系统 SQL 合计", objects=("7999",))
    lines = renderer._excluded_brief(_ledger(ROOT, top, flat, named, other), _judgment("E1"), {"E1"}, [])
    assert lines == ["- 不要把 SQL 7001 写成原因（它调用量持平）", "- 7999"]
    assert asked.sql_key("SQL 7001") == asked.sql_key("sql_id=7001") == "7001" and asked.sql_key("s1.t_demo") == ""


def test_a_window_statement_that_is_the_root_object_is_not_excluded_at_all():
    root = _delta("E1", "7001", 900, 100, 2.0, 2.0, metric="sql_calls_surge")
    again = _delta("E2", "7001", 900, 100, 2.0, 2.0)
    assert renderer._excluded_brief(_ledger(root, again), _judgment("E1"), {"E1"}, []) == []
    assert asked.unadopted_statement(ROOT) is None


CHANGES = _item("E5", "triage.changes", "近 24 小时：DDL 0 项 ｜ 统计/回收更新 3 表 ｜ GUC 参数变化 0 项",
                metric="observed_changes", category="change")
SURGE = _item("E2", "triage.time_model", "IO 类等待事件两段对比：读写次数基本持平而单次 IO 耗时涨到基线的 3 倍",
              metric=twed.METRIC_SURGE, objects=("DataFileRead",))


def test_outside_root_moves_the_in_database_change_reading_into_the_body():
    judgment = _judgment("E2", title=twed.TITLE, status="potential")
    lines, excluded, _ = renderer._render_confirmed_brief(_ledger(ROOT, SURGE, CHANGES), judgment)
    text = "\n".join(lines)
    assert asked.OUTSIDE_HEAD in text and "- [E5] " + CHANGES.summary in text
    assert not any("DDL 0 项" in line for line in excluded)


def test_inside_root_keeps_the_change_reading_where_it_was():
    lines, excluded, _ = renderer._render_confirmed_brief(_ledger(ROOT, SURGE, CHANGES), _judgment("E1"))
    assert asked.OUTSIDE_HEAD not in "\n".join(lines)
    assert "- " + CHANGES.summary in excluded
    ddl = _item("E6", "triage.changes", "近 24 小时：DDL 2 项 ｜ GUC 参数变化 0 项", metric="observed_changes",
                category="change", objects=("s1.t_demo",))
    roots = _judgment("E2", title=twed.TITLE).confirmed_root_causes()
    assert asked.outside_db_lines(_ledger(SURGE, ddl), roots, set()) == ([], set())
    assert asked.outside_db_lines(_ledger(SURGE, CHANGES), roots, set())[1] == {"E5"}


def test_only_lock_chain_candidates_say_they_sit_at_the_root_of_the_blocking_chain():
    assert candidates._action_basis(SURGE) == twed.BASIS
    assert candidates._action_basis(_item("E7", "triage.window_wdr", "回滚 7 次")) == candidates.GENERIC_BASIS
    lock = _item("E8", "triage.lock_chain", "会话 41 持锁，挡住 3 个会话", metric="lock_root_waiters",
                 objects=("41", "app-x"), category="lock")
    assert candidates._action_basis(lock) == LOCK_ROOT_TEXT
    assert LOCK_ROOT_TEXT not in (candidates._action_basis(SURGE), candidates.GENERIC_BASIS)
