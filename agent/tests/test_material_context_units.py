"""返回列、时间、节点和处置边界，使用虚构对象。"""
from dataclasses import replace
from types import SimpleNamespace
from common.evidence import inspect_writing, key_readings, playbook
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.wl import fk_probe, render

SCOPE = EvidenceLedger("L", "test", "example")


def test_inventory_must_cover_the_columns_for_foreign_key_validation():
    def entry(cols, run=True):
        return SimpleNamespace(runnable=run, parsed=SimpleNamespace(
            sources=("pg_catalog.pg_constraint", "pg_index"), columns=cols))

    assert not fk_probe.can_compare(entry(("table_name", "index_cnt", "fk_cnt")))
    detailed = ("obj_type", "object_name", "table_name", "definition")
    assert not fk_probe.can_compare(entry(detailed, False))
    assert fk_probe.can_compare(entry(detailed))
    assert fk_probe.can_compare(entry(("child_table", "fk_column", "has_leading_index")))
    assert not fk_probe.can_compare(entry(("child_table", "fk_column")))


def test_local_session_advice_needs_real_columns_and_does_not_echo_input():
    cols = ("state", "usename", "query", "application_name", "xact_start", "secret", "datname")
    hint = render.activity_hint("空闲事务 'hello'", cols)
    assert "FROM t" in hint and "GROUP BY" in hint and "query" in hint and "xact_start" in hint
    assert "hello" not in hint and "secret" not in hint
    assert not render.activity_hint("普通查询", cols)
    assert not render.activity_hint("idle in transaction", cols[1:])
    assert not render.activity_hint("空闲事务", ["state", "application_name", "query_id"])


def test_only_index_peers_for_same_observation_in_same_schema():
    def index(id_, table, name):
        return EvidenceItem(id_, "record:gaussdb-whitelist run", "实测", category="条目 #33", metric="行", ts="10:20:15",
                            value=f"schema_name=demo，table_name={table}，index_name={name}，index_usable=f")
    x, other = index("E1", "sale", "a"), index("E2", "sale", "b")
    assert key_readings.index_peer(x, [other])
    for bad in (replace(other, ts=""), replace(other, ts="10:22:13"), replace(other, category="其他条目"),
                replace(other, value=other.value.replace("demo", "other")), index("E3", "item", "b"), x):
        assert not key_readings.index_peer(x, [bad])


def test_focused_guidance_never_promotes_possibility_to_fact():
    def guidance(question):
        return "".join(playbook.rules(replace(SCOPE, query_text=question)))
    assert "前导" in guidance("删除主表很慢，有外键")
    assert "写入" in guidance("触发器问题")
    assert "WAL" in guidance("重启以后中间表空了")
    assert "DDL" in guidance("分区维护以后查询变慢")
    assert "分组" in guidance("连接出现空闲事务")
    assert "独立" in guidance("空闲事务按应用统计")
    assert "重复" in guidance("迁移完成后写入报主键冲突")
    assert "JobWorker" not in guidance("缓存命中率")
    assert "持锁" in guidance("取号过程排队")
    assert "连接池" in guidance("数据库连接数超限")
    assert "下游" in guidance("报事务号容纳失败")
    assert not guidance("有哪些数据库")


def test_inspection_focus_selects_only_relevant_confirmed_samples():
    a = EvidenceItem("E1", "record:gaussdb-memanalyze snapshot", "读数", category="L2 内存上下文",
                     metric="占比", objects=("HashBatchContext",), ts="2026-01-02 10:00:00")
    b = replace(a, id="E2", ts="2026-01-02 09:55:00")
    c = replace(a, id="E3", confirmed=False, category="Replication / Standby")
    d = replace(a, id="E4", category="锁等待（此刻）", source="record:gaussdb-lockwait")
    assert not inspect_writing.focus_lines(SCOPE)
    led = replace(SCOPE, inspect={"sparse": True}, items=(a, b, c, d))
    text = "".join(inspect_writing.focus_lines(led))
    assert "E2" in text and text.index("E2") < text.index("E1")
    assert "E3" not in text and "E4" in text and "增长" in text and "排队" in text
    visible = "".join(inspect_writing.focus_lines(led, {"E4"}))
    assert "E1" not in visible and "E4" in visible
    assert "备库" not in text
    text = "".join(inspect_writing.focus_lines(replace(
        led, items=(replace(c, confirmed=True), replace(d, source="triage.window_sql", category="执行计划变化")))))
    assert "备库" in text and "采集" in text
