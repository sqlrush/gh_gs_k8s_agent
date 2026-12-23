from dataclasses import replace

from common.evidence.gate import GateViolation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from common.wl.answer import _handoff
from common.wl.render import search

AT = "2031-01-02 03:04:05"
START = "2031-01-02 02:21:09"
SOURCE = "record:gaussdb-changes"
STARTED = EvidenceItem("E4", SOURCE, "实例启动", metric="实例启动时刻", value=START, objects=("实例",))
TABLE = EvidenceItem("E6", SOURCE, "DDL 变更（类型=r，创建时刻=" + AT + "，账号=secret_user）",
                     metric="修改时刻", value=AT, objects=("orders.cache_42",))
MEM = EvidenceItem("E7", "record:gaussdb-memanalyze", "占用", metric="已用", category="L3 会话",
                   objects=("921.1",), value="71 MB")
QUESTION = "内存不足后自动重启，报表中间表 orders.cache_42 的数据都没了，别的表没事"
LEDGER = EvidenceLedger("ll", "node", "", items=(STARTED, TABLE, MEM), query_text=QUESTION)


def test_persistence_scope():
    text = render_degraded_inconclusive(LEDGER)
    assert all(x in text for x in ("orders.cache_42", AT, START, "relpersistence", "异常恢复", "重建", "重跑", "普通表"))
    assert all(x not in text for x in ("71 MB", "secret_user", "SET LOGGED", "已确认非日志表"))
    reset = replace(STARTED, metric="统计重置时刻")
    other = replace(TABLE, objects=("orders.cache_421",))
    s = render_degraded_inconclusive(replace(LEDGER, items=(reset, other)))
    assert AT not in s and START not in s and "orders.cache_421" not in s
    assert AT not in render_degraded_inconclusive(replace(LEDGER, items=(replace(TABLE, confirmed=False),)))


def test_trigger_diagnostic_distinguishes_missing_from_unchecked():
    q = "orders.cache_42 上的触发器升级后好像没生效，汇总表也没有新增行。"
    ledger = replace(LEDGER, query_text=q)
    reason = GateViolation("kb_adoption", "gate4.precedent_not_adopted", "待核")
    text = render_degraded_inconclusive(ledger, violations=(reason,))
    assert all(x in text for x in ("orders.cache_42", AT, "未恢复", "pg_trigger", "tgenabled", "去重", "审批"))
    assert all(x not in text for x in ("请核对相关规范或案例", "未找到触发器", "已禁用", "71 MB"))
    blocked = render_degraded_inconclusive(ledger, violations=(replace(reason, rule="gate4.rule_not_followed"),))
    assert "规范" in blocked and "ENABLE TRIGGER" not in blocked
    assert "ENABLE TRIGGER" not in render_degraded_inconclusive(ledger, violations=(replace(reason, rule="gate3.scope"),))
    assert "ENABLE TRIGGER" not in render_degraded_inconclusive(replace(ledger, query_text="触发器是什么"))


def test_catalog_guidance_is_for_the_specific_read():
    common = dict(catalog=dict(total=0, runnable=0, with_body=False, refreshed_at=""), candidates=[],
                  budget=dict(search_left=1, run_left=1, propose_left=1), propose_template="sql")
    def lookup(q):
        return search(dict(common, need=q, draft=dict(sources=[], columns=[], filters=[])))
    assert "tgenabled" in lookup("查询 pg_trigger 定义")
    assert "pg_temp" in lookup("核实表的 relpersistence")
    assert "relpersistence" not in lookup("查当前的 CPU")
    assert "重跑" in _handoff(dict(sql="select relpersistence from pg_class"))
    assert not _handoff(dict(sql="select relpersistence from pg_class", precheck={"status": "failed"}))

def test_incidental_upgrade_and_memory_do_not_mean_lost_data():
    from common.evidence.catalog_focus import topic
    assert not topic("重启后报表查询很慢，没有告警")
    assert not topic("升级以后数据表上的 SQL 怎么优化")
    assert topic("中间表是空的") == "table"
    assert topic("报表缓存表的内容全部丢失了") == "table"
