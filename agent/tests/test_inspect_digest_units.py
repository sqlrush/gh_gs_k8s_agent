"""压缩结论取材(common/inspect/digest.py):所问指标、问题与读数、处置、没取到什么。

样例是通用假名字。钉住:
  - 告警触发先回答告警本身(时刻、指标、此刻与峰值);一句话点名了指标的写所问时段读数,没取到的写明;
  - 根因标题没有读数时补上所引实测的对象与读数;标题是一串编号或为空时改用机制第一句;
  - 体检发现写「对象 + 读数」,不写检查码;同级的其他发现也给出短写法;
  - 处置取该根因优先级最高的一条,要审批的注明;体检发现的处置太长或只说「复查」时用按发现代码定好的做法;
  - 潜在根因标成初步判断;降级收口写已查实的读数;没切到业务库要说;平台没取到的归成一句。
"""
import re
import types

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import asked, closing, digest, digest_text, severity

SID, APP = "140213876543232", "demo-svc"


def _item(eid, source, metric, value, objects=(), summary="", **kw):
    return EvidenceItem(id=eid, source=source, summary=summary or "%s=%s" % (metric, value), metric=metric, value=value,
                        objects=tuple(objects), **kw)


def _health(eid, code, metric, value, objects):
    return _item(eid, "record:gaussdb-health", metric, value, objects,
                 "此刻（检查于 2030-01-03 09:00:00），体检：%s = %s（发现 %s，阈值 >1）" % (metric, value, code))


def _ledger(*items):
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=tuple(items),
                          inspect={"session_id": "s"})


def _root(title, ids, *, status="confirmed", obj="", mech="", actions=(), rid="RC1"):
    return StructuredJudgment.from_dict({
        "status": status, "actions": list(actions),
        "root_causes": [{"id": rid, "title": title, "primary_object": obj, "app_view": "", "db_mechanism": mech,
                         "evidence_ids": list(ids)}]})


def _action(text, priority="P0", approval="需要且待审批", rid="RC1"):
    return {"priority": priority, "owner": "DBA", "text": text, "root_cause_id": rid, "approval": approval}


def _decide(graded, status="issues", top="P1", verdict="n/a", human=()):
    return closing.Decision(status, top, verdict, tuple(human), tuple(graded))


def _g(title, level="P1", ids=(), code="", basis=""):
    return severity.Graded(title, level, level, bool(basis), tuple(ids), code, basis=basis)


def _build(ledger, judgment, decision, **state):
    return digest.build({"trigger": {}, **state}, ledger, judgment, decision)


IDLE = "阻塞根会话 %s(%s, state=idle in transaction，事务已持续 2422.3s，持锁方已空闲 2386.6s) 挡住 161 个等待会话" % (SID, APP)
LOCK = _item("E1", "triage.lock_chain", "root_waiters", 161, (SID, APP, "demo.t_order"), IDLE)


def test_root_cause_gets_the_object_and_reading_it_lacks():
    act = _action("由应用负责人核对持锁会话 pid=%s 对应的业务请求，确认业务结果后提交或回滚该事务。" % SID)
    got = _build(_ledger(LOCK), _root("空闲事务持锁阻塞后续请求", ["E1"], actions=[act]), _decide([_g("空闲事务持锁阻塞后续请求", "P0", ["E1"])], top="P0"))
    assert got["lead"][0] == "%s 会话 %s 空闲事务持锁 2422 秒，阻塞 161 个会话" % (APP, SID)
    assert got["action"][0] == "由应用负责人核对持锁会话对应的业务请求，确认业务结果后提交或回滚该事务（需审批）"   # 问题里写过的会话号不重复
    assert got["sure"] is True and got["others"] == 0


def test_lock_reading_only_supports_a_title_about_something_else():
    got = _build(_ledger(LOCK), _root("参数变更导致溢出", ["E1"]), _decide([_g("参数变更导致溢出", ids=["E1"])]))
    assert got["lead"][0].startswith("参数变更导致溢出（") and got["lead"][-1] == "参数变更导致溢出"


def test_a_running_lock_holder_is_not_called_idle():
    busy = _item("E1", "triage.lock_chain", "root_waiters", 3, (SID, APP), "阻塞根会话 %s(%s, state=active) 挡住 3 个" % (SID, APP))
    got = _build(_ledger(busy), _root("持锁阻塞", ["E1"]), _decide([_g("持锁阻塞", ids=["E1"])]))
    assert got["lead"][0] == "%s 会话 %s 持锁，阻塞 3 个会话" % (APP, SID)


def test_action_with_the_highest_priority_is_used_and_marked_when_it_needs_approval():
    acts = [_action("缩短事务边界", "P1"), _action("在业务低峰期回退参数 work_mem", "P0")]
    got = _build(_ledger(LOCK), _root("参数变更导致溢出", ["E1"], actions=acts), _decide([_g("参数变更导致溢出", ids=["E1"])]))
    assert got["action"][0] == "在业务低峰期回退参数 work_mem（需审批）"
    done = _build(_ledger(LOCK), _root("参数变更导致溢出", ["E1"], actions=[_action("核对参数变更前后的耗时", approval="不需要")]),
                  _decide([_g("参数变更导致溢出", ids=["E1"])]))
    assert done["action"][0] == "核对参数变更前后的耗时"


def test_title_that_is_only_an_internal_id_falls_back_to_the_mechanism():
    bid = "05d30a8d2964af18001863fa5e136526br14"
    got = _build(_ledger(LOCK), _root("", ["E9"], obj=bid, mech="自动备份在主机上占用 CPU，记在主机上；库内没有跟着涨"),
                 _decide([_g(bid, "P2", ["E9"])], top="P2"))
    assert got["lead"][0].startswith("自动备份在主机上占用 CPU") and bid not in str(got)


def test_potential_cause_is_not_presented_as_certain():
    judgment = _root("长时间执行的语句占着大量动态内存", ["E5", "E6"], status="potential")
    ledger = _ledger(_item("E5", "triage.running_mem", "running_sql_mem", 14917.0, (SID, "2846113907"),
                           "会话 pid=%s（%s，rpt_user）的语句 2846113907 已执行 1217 秒仍未结束" % (SID, APP)),
                     _item("E6", "triage.running_mem", "dynamic_memory_pct", 93.2))
    got = _build(ledger, judgment, _decide([_g("长时间执行的语句占着大量动态内存", "P0", ["E5", "E6"])], top="P0"))
    assert got["sure"] is False
    assert got["lead"][0] == "%s 会话 %s 的语句 2846113907 占用内存 14.6 GB，动态内存使用率 93.2%%" % (APP, SID)
    assert got["action"][0] == "与 %s 负责人确认语句能否取消，确认前不要直接结束会话" % APP


def test_title_that_already_has_a_reading_is_kept_as_is():
    title = "语句 2718406935 执行计划由 Hash Join 变为 Nested Loop（估算 1 行、实际 725000 行），单次耗时增至 6.5 倍"
    got = _build(_ledger(LOCK), _root(title, ["E1"]), _decide([_g(title, "P2", ["E1"])], top="P2"))
    assert got["lead"][0] == title and "阻塞" not in got["lead"][0]
    assert got["lead"][-1] == "语句 2718406935 执行计划由 Hash Join 变为 Nested Loop"


ISSUES = (_health("E21", "XACT_IDLE", "pid %s idle in transaction" % SID, "11561s", (SID,)),
          _health("E22", "WAL_SLOT_INACTIVE", "复制槽 cdc_slot", "未活跃，落后 376.1G", ("cdc_slot",)),
          _health("E23", "STORAGE_LARGE", "表空间 pg_default", "1498.1G", ("pg_default",)),
          _health("E24", "WAIT_LWLOCK_HEAVY", "LWLOCK_EVENT 耗时占 DB_TIME", "12.3%", ("实例",)))


def _issues(*rows):
    return StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": lv, "title": "", "impact": "", "action": act, "evidence_ids": [eid]} for eid, lv, act in rows]})


def test_health_findings_read_as_object_plus_reading():
    long = "先确认下游(备份软件 / 订阅方 / 备库)是否还需要这个槽 —— 断开期间也显示不活跃；确认链路已下线后才由 dba 经审批处理,删除不能是第一步" + "，并记录" * 12
    judgment = _issues(("E21", "P1", "复查pid %s" % SID), ("E22", "P1", long), ("E23", "P2", "复查"))
    graded = [_g("", "P1", ["E21"], "XACT_IDLE"), _g("", "P1", ["E22"], "WAL_SLOT_INACTIVE", "正在恶化"),
              _g("", "P2", ["E23"], "STORAGE_LARGE")]
    got = _build(_ledger(*ISSUES), judgment, _decide(graded))
    assert got["lead"][0] == "复制槽 cdc_slot 未活跃，落后 376.1G"          # 有恶化依据的排在前面
    assert got["more"] == ["会话 %s 空闲事务已持续 11561 秒" % SID] and got["others"] == 1
    assert "cdc_slot" in got["action"][0] and "删" in got["action"][0] and "确认" in got["action"][0]


def test_every_same_level_finding_has_a_short_form_without_internal_names():
    judgment = _issues(("E23", "P2", "复查"), ("E24", "P2", "复查"))
    got = _build(_ledger(*ISSUES), judgment, _decide([_g("", "P2", ["E23"], "STORAGE_LARGE"),
                                                     _g("", "P2", ["E24"], "WAIT_LWLOCK_HEAVY")], top="P2"))
    assert got["lead"][0] == "表空间 pg_default 占用 1498.1G" and got["more"] == ["轻量锁等待占数据库耗时 12.3%"]
    assert "复查" not in got["action"][0]


def test_slow_statement_finding_is_written_for_people():
    slow = _health("E31", "SLOWSQL_TOP", "慢 SQL", "Top1 avg 2514944ms ×9", ("实例",))
    got = _build(_ledger(slow), _issues(("E31", "P2", "复查")), _decide([_g("", "P2", ["E31"], "SLOWSQL_TOP")], top="P2"))
    assert got["lead"][0] == "最慢 SQL 平均 2514.9 秒、执行 9 次"


def test_statement_text_never_reaches_the_line():
    acts = [_action("或先仅对应用账号单独设置 ALTER ROLE demo_user SET work_mem = '64MB'")]
    got = _build(_ledger(), _root("参数变更导致溢出", [], actions=acts), _decide([_g("参数变更导致溢出")]))
    assert got["action"] and "ALTER" not in str(got)
    acts = [_action("在业务低峰期收集统计信息（ANALYZE demo.t_a）", approval="不需要")]
    assert _build(_ledger(), _root("统计滞后", [], actions=acts), _decide([_g("统计滞后")]))["action"][0].startswith("在业务低峰期收集统计信息")


def test_title_too_long_to_cut_is_left_to_the_caller_not_called_undecided():
    title = "题" * 90
    got = _build(_ledger(), _root(title, []), _decide([_g(title)]))
    assert got["lead"] == [] and got["action"] == []


def test_unknown_finding_code_still_yields_object_and_value():
    ledger = _ledger(_health("E30", "SOMETHING_NEW", "死元组占比", "45%", ("demo.t_a",)))
    got = _build(ledger, _issues(("E30", "P2", "对 demo.t_a 安排一次回收")), _decide([_g("", "P2", ["E30"], "SOMETHING_NEW")], top="P2"))
    assert got["lead"][0] == "demo.t_a 死元组占比 45%" and got["action"][0] == "对 demo.t_a 安排一次回收"


def test_missing_sync_standby_says_writes_are_blocked_only_when_measured():
    sync = _health("E18", "SYNC_COMMIT_NO_STANDBY", "同步提交无可用同步备",
                   "synchronous_commit=on、standby_names=dn_6002，但当前 0 个 sync 备库", ("dn_6002",))
    hot = _health("E19", "ACTIVE_SQL_HOT", "活跃集中在单条 SQL", "84% (180/215) 在: COMMIT", ("实例",))
    judgment, graded = _issues(("E18", "P0", "")), _decide([_g("", "P0", ["E18"], "SYNC_COMMIT_NO_STANDBY")], top="P0")
    assert _build(_ledger(sync, hot), judgment, graded)["lead"][0] == "同步备 dn_6002 不可用，写入提交受阻（180 个活跃会话停在 COMMIT）"
    assert _build(_ledger(sync), judgment, graded)["lead"][0] == "要求同步提交但没有可用的同步备 dn_6002"


ALERT = {"name": "主机 CPU 使用率过高", "metric": "host_cpu_usage", "value": "96%", "threshold": "90%",
         "starts_at": "2030-01-03 09:31:56+08:00"}


def _alert_ledger(host=35.1, db=34.7, now=35.8, peak=93.4):
    role = {"role": "alert_check"}
    return _ledger(_item("E1", "sql:env.os_runtime", "phenomenon", {"probe": "host_cpu", "value": host, "unit": "%", **role}),
                   _item("E2", "sql:health.live_counters", "phenomenon", {"probe": "db_cpu", "value": db, "unit": "%", **role}),
                   _item("E3", "api:api.tpops.monitor.metrics", "phenomenon", {"metric": "sys001_cpu_usage", "now": now, "peak": peak, **role}))


@pytest.mark.parametrize("verdict,ledger,want", [
    ("confirmed", _alert_ledger(host=95.2), "09:31 主机 CPU 告警属实（现 95.2%，阈值 90%）"),
    ("recovered", _alert_ledger(), "09:31 主机 CPU 告警已恢复（峰值 93.4%，现 35.1%）"),
    ("metric_mismatch", _alert_ledger(host=95.2, now=96.4), "09:31 主机 CPU 告警指标口径不一致（主机 96.4%，库内仅 34.7%）"),
    ("not_reproduced", _alert_ledger(peak=40.0), "09:31 主机 CPU 告警本次未复现（现 35.1%，阈值 90%）"),
    ("confirmed", _ledger(), "09:31 主机 CPU 告警属实"),
])
def test_alert_is_answered_first_with_time_metric_and_readings(verdict, ledger, want):
    got = _build(ledger, None, _decide([], verdict=verdict), trigger={"alert": ALERT}, alert_verdict=verdict)
    assert got["asked"][0] == want
    assert got["asked"][-1].startswith("09:31 主机 CPU 告警")


def test_named_metrics_answer_a_plain_sentence_and_missing_ones_are_said():
    values = {"role": asked.ROLE, "key": "db_cpu", "label": "CPU", "unit": "%", "peak": 93.4, "begin": "2030-01-03 10:05:00",
              "end": "2030-01-03 10:25:00", "asked_at": "2030-01-03 11:00:00"}
    ledger = _ledger(_item("E1", "api:api.tpops.monitor.metrics", "phenomenon", values))
    got = _build(ledger, None, _decide([]), trigger={"text": "10:15 CPU、内存异常"}, asked_missing=["内存"])
    assert got["asked"] == ["10:05–10:25 最高 CPU 93.4%，内存未取到读数", "所问时段最高 CPU 93.4%，内存未取到读数",
                            "所问时段最高 CPU 93.4%"]
    none = _build(_ledger(), None, _decide([]), trigger={"text": "10:15 内存异常"}, asked_missing=["内存"])
    assert none["asked"] == ["所问的内存没有取到读数"]


def _peak(eid, key, label, peak, unit=""):
    return _item(eid, "api:api.tpops.monitor.metrics", "phenomenon", {
        "role": asked.ROLE, "key": key, "label": label, "unit": unit, "peak": peak, "begin": "2030-01-03 10:05:00",
        "end": "2030-01-03 10:25:00", "asked_at": "2030-01-03 11:00:00"})


def test_three_named_metrics_root_cause_and_action_all_fit_in_one_line():
    """应用侧的典型问法:某时刻 CPU、内存、锁等待异常。三项读数、持锁对象和处置要能同时放下,不能为了字数丢掉所问的读数。"""
    act = _action("由应用负责人核对持锁会话 pid=%s 对应的业务请求，确认业务结果后提交或回滚该事务。" % SID)
    ledger = _ledger(LOCK, _peak("E2", "db_cpu", "CPU", 93.4, "%"), _peak("E3", "db_mem", "内存", 71.0, "%"),
                     _peak("E4", "lock_waits", "等锁会话", 161, "个"))
    got = _build(ledger, _root("空闲事务持锁阻塞后续请求", ["E1"], actions=[act]),
                 _decide([_g("空闲事务持锁阻塞后续请求", "P0", ["E1"])], top="P0"), trigger={"text": "10:15 CPU、内存、锁等待异常"})
    line = digest_text.compose(got, {"status": "issues", "top_severity": "P0", "unchecked": ["x"], "needs_human": 1, "fallback": False})
    assert len(line) <= digest_text.LIMIT
    for said in ("最高 CPU 93.4%、内存 71%、等锁会话 161 个", APP, "空闲事务持锁 2422 秒", "提交或回滚"):
        assert said in line, line


def test_alert_and_named_metrics_keep_both_when_shortened():
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", inspect={"session_id": "s"},
                            items=(*_alert_ledger(host=95.2).items, _peak("E9", "db_mem", "内存", 71.0, "%")))
    got = _build(ledger, None, _decide([], verdict="confirmed"), trigger={"alert": ALERT, "text": "内存也高"}, alert_verdict="confirmed")
    assert got["asked"][0] == "09:31 主机 CPU 告警属实（现 95.2%，阈值 90%）；10:05–10:25 最高内存 71%"
    assert got["asked"][1] == "09:31 主机 CPU 告警属实；所问时段最高内存 71%"


def test_asked_index_size_is_answered_with_the_measured_total():
    text = "核对 orderdb 里 demo.t_order 的全部索引合计占用是否超过 8,000,000,000 字节"
    size = _item("E41", "record:gaussdb-whitelist run", "index_bytes", 9000000000, ("demo.t_order",))
    got = _build(_ledger(size), None, _decide([]), trigger={"text": text})
    assert got["asked"][0] == "demo.t_order 索引合计 9,000,000,000 字节，超过 8,000,000,000 字节的阈值"
    over = _build(_ledger(size, *ISSUES), _issues(("E23", "P2", "复查")), _decide([_g("", "P2", ["E23"], "STORAGE_LARGE")], top="P2"), trigger={"text": text})
    assert over["action"][0] == "核对 demo.t_order 各索引的使用次数和重复项，列入容量复核"
    assert over["asked"] == [] and over["lead"][0] == got["asked"][0]              # 问的就是它、又确实超了:它就是最要紧的问题
    assert over["more"][0].startswith("表空间") and over["others"] == 1
    cited = _build(_ledger(size, *ISSUES), _issues(("E23", "P2", "复查"), ("E41", "P2", "")), trigger={"text": text}, decision=_decide(
        [_g("", "P2", ["E23"], "STORAGE_LARGE"), _g("", "P2", ["E41"])], top="P2"))
    assert cited["others"] == 1                                                     # 已经列成问题项的不重复计数
    small = _build(_ledger(_item("E41", "record:x", "index_bytes", 7, ("demo.t_order",))), None, _decide([]), trigger={"text": text})
    assert small["asked"][0] == "demo.t_order 索引合计 7 字节，没有超过 8,000,000,000 字节的阈值"
    gap = _build(_ledger(), None, _decide([]), trigger={"text": text})
    assert gap["lead"][0] == "demo.t_order 索引合计占用没有取到，不能判断是否超过阈值" and gap["asked"] == []
    assert gap["action"][0] == "补查 demo.t_order 全部索引的合计占用，再对照阈值判断"
    wl = [{"name": "gaussdb-whitelist run", "kind": "failed", "label": "x"}, {"name": "白名单补查 #1 超时，未取得可用读数", "kind": "failed", "label": "x"}]
    assert _build(_ledger(), None, _decide([]), trigger={"text": text}, call_gaps=wl)["gap"] == []


INDEX_ASK = {"text": "核对 orderdb 里 demo.t_order 的全部索引合计占用是否超过 8,000,000,000 字节"}
INDEX_GAP = "demo.t_order 全部索引合计占用未核实，无法判断是否超过阈值"


def _index_not_read(gaps, status="issues_found"):
    judgment = _issues(("E23", "P2", "复查")) if status == "issues_found" else types.SimpleNamespace(
        status=status, actions=(), root_causes=(), health_issues=(), inconclusive=None)
    graded = [_g("", "P2", ["E23"], "STORAGE_LARGE")] if status == "issues_found" else [_g("还不能确定", "P2")]
    return _build(_ledger(*ISSUES), judgment, _decide(graded, top="P2"), trigger=INDEX_ASK, call_gaps=[
        {"kind": "failed", "label": "x", "reason": "", **g} for g in gaps])


def test_unread_index_size_is_the_answer_and_other_findings_are_only_counted():
    """问的就是这一项、又没取到:它就是结论;别的发现只记条数,处置也只说补查它。"""
    got = _index_not_read([{"name": INDEX_GAP}])
    assert got["lead"] == ["demo.t_order 索引合计占用没有取到，不能判断是否超过阈值", "demo.t_order 索引合计占用没有取到"]
    assert (got["asked"], got["more"], got["others"]) == ([], [], 1)
    assert digest_text.compose(got, P2) == ("P2｜demo.t_order 索引合计占用没有取到，不能判断是否超过阈值；另有1项同级发现。"
                                            "请补查 demo.t_order 全部索引的合计占用，再对照阈值判断。")
    undecided = _index_not_read([{"name": INDEX_GAP}], status="inconclusive")
    assert undecided["lead"] == got["lead"] and undecided["asked"] == [] and undecided["others"] == 0


@pytest.mark.parametrize("gaps,why,step", [
    ([{"name": INDEX_GAP + "（本次补查关闭）"}], "巡检没有补查权限",
     "由 DBA 查询 demo.t_order 全部索引的合计占用，再对照阈值判断"),
    ([{"name": "待核实的白名单申请 P-20300103-77b001"}, {"name": INDEX_GAP + "（本次仅可申请）"}], "查询申请 P-20300103-77b001 待审批",
     "先审批这条查询申请，通过后补查全部索引的合计占用"),
    ([{"name": "白名单补查 #9371 超时，未取得可用读数", "reason": "timeout"}, {"name": INDEX_GAP}], "补查超时",
     "补查 demo.t_order 全部索引的合计占用，再对照阈值判断"),
])
def test_unread_index_size_says_why_it_was_not_read(gaps, why, step):
    got = _index_not_read(gaps)
    assert got["lead"][0] == "demo.t_order 索引合计占用没有取到（%s），不能判断是否超过阈值" % why
    assert got["action"][0] == step
    line = digest_text.compose(got, P2)
    assert why in line and step in line and len(line) <= digest_text.LIMIT


def test_alert_answer_is_kept_when_the_asked_index_size_was_not_read():
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", inspect={"session_id": "s"},
                            items=(*_alert_ledger(host=95.2).items, *ISSUES))
    got = _build(ledger, _issues(("E23", "P2", "复查")), _decide([_g("", "P2", ["E23"], "STORAGE_LARGE")], top="P2", verdict="confirmed"),
                 trigger={"alert": ALERT, **INDEX_ASK}, alert_verdict="confirmed")
    assert got["asked"][0].startswith("09:31 主机 CPU 告警属实") and got["lead"][0].startswith("demo.t_order 索引合计占用没有取到")


def _slot_ledger(count, *slots):
    said = "；".join("%s %s restart_lsn=0/14000000 保留 %.2f MiB（%d 字节）" % (n, a, b / (1 << 20), b) for n, a, b in slots)
    return _ledger(_item("E34", "record:gaussdb-health", "概况", "归档 on、复制槽 %d 个；%s" % (count, said), ("实例",),
                         category="Checkpoint / WAL / Archiving"))


@pytest.mark.parametrize("ledger,want", [
    (_slot_ledger(1, ("cdc_slot", "活跃", 33554432)), "复制槽 cdc_slot 活跃，保留日志 32 MB"),
    (_slot_ledger(3, ("cdc_slot", "活跃", 33554432), ("physical_1", "活跃", 0)), "复制槽 cdc_slot 活跃，保留日志 32 MB（3 个槽中最多）"),
])
def test_healthy_result_answers_a_question_about_replication_slots(ledger, want):
    healthy = types.SimpleNamespace(status="healthy", actions=(), root_causes=(), health_issues=())
    done = _decide([], status="healthy", top="none")
    got = _build(ledger, healthy, done, trigger={"text": "日检时检查复制槽保留日志的风险"})
    assert got["asked"] == [want]
    assert digest_text.compose(got, {"status": "healthy", "top_severity": "none"}) == (
        want + "；本次巡检未发现需处理的异常。请按原计划继续巡检。")
    assert _build(ledger, healthy, done, trigger={"text": "日检"})["asked"] == []          # 没问就不提
    assert _build(_ledger(), healthy, done, trigger={"text": "检查复制槽"})["asked"] == []   # 没有读数不编


def test_slot_named_in_the_question_is_the_one_reported():
    ledger = _slot_ledger(2, ("cdc_slot", "活跃", 33554432), ("dr_slot", "活跃", 1048576))
    healthy = types.SimpleNamespace(status="healthy", actions=(), root_causes=(), health_issues=())
    got = _build(ledger, healthy, _decide([], status="healthy", top="none"), trigger={"text": "看下复制槽 dr_slot"})
    assert got["asked"] == ["复制槽 dr_slot 活跃，保留日志 1 MB"]


def test_gaps_are_named_in_one_phrase():
    failed = [{"name": "api.x.%d" % i, "kind": "failed", "label": "平台接口 %d" % i} for i in range(12)]
    assert _build(_ledger(), None, _decide([]), call_gaps=failed)["gap"] == ["平台侧 12 项数据未取到"]
    one = [{"name": "api.tpops.monitor.metrics", "kind": "failed", "label": "TPOPS 查询监控指标"}]
    assert _build(_ledger(), None, _decide([]), call_gaps=one)["gap"] == ["平台监控指标未取到"]
    mixed = [{"name": "gaussdb-sqlfetch 2846113907", "kind": "failed", "label": "gaussdb-sqlfetch 2846113907"}]
    assert _build(_ledger(), None, _decide([]), call_gaps=mixed)["gap"] == ["库内 1 项取数没有做成"]
    assert _build(_ledger(), None, _decide([]))["gap"] == []


def test_database_that_was_not_reached_comes_before_other_gaps():
    note = "没有切到「orderdb」，读数取自 postgres，业务库里的表、索引与执行计划没有核实"
    got = _build(_ledger(), None, _decide([]), db_note=note, call_gaps=[{"name": "api.x", "kind": "failed", "label": "x"}])
    assert got["db"] == ["没有切到业务库 orderdb，库内对象未核实", "没有切到业务库 orderdb"] and got["gap"]
    assert _build(_ledger(), None, _decide([]), db_note="触发没有给库名，按 postgres 登录")["db"] == []


def test_undecided_result_reports_what_was_measured_instead_of_a_bare_reminder():
    got = _build(_ledger(LOCK), None, _decide([], top="P2"), trigger={"text": "下单卡住了"})
    assert got["lead"][0] == "根因尚未确定，已查实 %s 会话 %s 空闲事务持锁 2422 秒，阻塞 161 个会话" % (APP, SID) and got["sure"] is True
    daily = _build(_ledger(LOCK), None, _decide([], top="P2"))
    assert daily["lead"][0].startswith("本次没有形成经核实的结论，已查实 ")
    judgment = types.SimpleNamespace(status="inconclusive", actions=(), root_causes=(), health_issues=(),
                                     inconclusive=types.SimpleNamespace(missing_evidence="10:05 到 10:25 的主机 CPU 曲线"))
    more = _build(_ledger(), judgment, _decide([_g("还不能确定根因", "P2")], top="P2"), trigger={"alert": ALERT})
    assert more["lead"][0] == "根因尚未确定" and more["action"][0] == "补取 10:05 到 10:25 的主机 CPU 曲线后再判断"


def test_undecided_result_uses_the_known_first_step_for_what_was_measured():
    lag = _health("E21", "ARCHIVE_LAG", "归档落后量", "173.8G", ("dn_6001",))
    got = _build(_ledger(lag), None, _decide([], top="P2"))
    assert "已查实 dn_6001 归档落后 173.8G" in got["lead"][0] and got["action"][0].startswith("检查归档目标端空间")


@pytest.mark.parametrize("title,word", [
    ("同步备节点 dn_6002 所在主机下线", "恢复同步备"), ("主机 CPU 的抬升来自自动备份（库外负荷）", "备份窗口"),
    ("语句 2718406935 执行计划由 Hash Join 变为 Nested Loop", "统计信息"), ("work_mem 由 64MB 下调至 4MB 导致临时文件溢出", "回退"),
])
def test_root_cause_without_a_usable_action_gets_the_first_step_for_its_topic(title, word):
    got = _build(_ledger(), _root(title, []), _decide([_g(title)]))
    assert word in got["action"][0]


def test_healthy_result_has_no_lead():
    got = _build(_ledger(), types.SimpleNamespace(status="healthy", actions=(), root_causes=(), health_issues=()),
                 _decide([], status="healthy", top="none"))
    assert got["lead"] == [] and got["others"] == 0


def test_digest_composes_into_a_line_an_application_can_act_on():
    act = _action("由应用负责人核对持锁会话 pid=%s 对应的业务请求，确认业务结果后提交或回滚该事务。" % SID)
    lock = _item("E9", "triage.lock_chain", "root_waiters", 161, (SID, APP, "demo.t_order"), IDLE)
    got = _build(_ledger(lock, *_alert_ledger(host=95.2).items[:1]),
                 _root("空闲事务持锁阻塞后续请求", ["E9"], actions=[act]),
                 _decide([_g("空闲事务持锁阻塞后续请求", "P0", ["E9"])], top="P0", verdict="confirmed"),
                 trigger={"alert": ALERT}, alert_verdict="confirmed")
    line = digest_text.compose(got, {"status": "issues", "top_severity": "P0", "alert_verdict": "confirmed", "fallback": False})
    assert line.startswith("P0｜09:31 主机 CPU 告警属实") and "空闲事务持锁 2422 秒，阻塞 161 个会话" in line and "提交或回滚" in line
    assert len(line) <= 120 and "待核实" not in line and "需复核" not in line


def test_builder_problems_never_break_the_closing(monkeypatch, capsys):
    monkeypatch.setattr(digest, "build", lambda *a: 1 / 0)
    assert digest.safe({}, None, None, _decide([])) == {}
    assert "压缩结论" in capsys.readouterr().err


PLAN = ("所问时段 09:40–10:44 里活跃会话涨得最多的语句 2718406935：平均活跃会话 0.0 → 11.9 个；按小时的执行历史（statement_history）："
        "2030-01-03 09:00 那一小时起执行计划变了（计划指纹 07bf4b7f → c8e89894，首个算子 Hash Join → Nested Loop），时段内单次平均 1134960.0 ms，"
        "是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍；新计划里 t_txn 的行数估算偏差：估算 1 行、实际 725000 行")
SHIFT = _item("E5", "triage.window_sql", "window_sql_plan_shift", 1134960.0, ("2718406935", "demo.t_txn", "demo.t_ch"), PLAN)
STALE = _item("E6", "triage.window_sql", "window_sql_table_stats_stale", 329000000.0, ("demo.t_txn",),
              "语句 2718406935 读的表 demo.t_txn：最近一次收集统计 2030-01-02 08:51:09（自动收集），早于它换计划的那一小时")
PLAN_TITLE = "语句 2718406935 于 2030-01-03 09:00 执行计划由 Hash Join 切为 Nested Loop"


def _plan(items, title=PLAN_TITLE, actions=(), **state):
    ids = [it.id for it in items]
    return _build(_ledger(*items), _root(title, ids, status="potential", actions=list(actions)),
                  _decide([_g(title, "P2", ids)], top="P2"), **state)


def test_plan_change_carries_how_much_slower_it_got():
    got = _plan([SHIFT])
    assert got["lead"][0] == "语句 2718406935 于 01-03 9 点多执行计划由 Hash Join 切为 Nested Loop（单次耗时 1135 秒，是此前的 6.5 倍）"
    dated = _item("E24", "sql:sqltune.exec_history", "change", {"during_ms": 1134960.0, "before_ms": 175550.0},
                  ("2718406935", "t_txn", "t_chan"), PLAN)
    assert _plan([dated])["lead"][0] == got["lead"][0]


def test_shorter_title_that_lost_its_reading_gets_the_measured_one():
    title = "语句 2718406935 执行计划由 Hash Join 变为 Nested Loop（t_txn 行数估算 1 vs 实际 725000）引发 CPU 突增"
    lead = _plan([SHIFT], title)["lead"]
    assert "实际 725000" in lead[0]
    assert any("CPU 突增（单次耗时 1135 秒，是此前的 6.5 倍）" in t for t in lead)


def test_plan_change_action_names_the_tables():
    assert _plan([SHIFT, STALE])["action"][0] == "经审批后对 demo.t_txn 收集统计信息，再核对执行计划和单次耗时是否恢复"
    assert _plan([SHIFT])["action"][0] == "核对 demo.t_txn、demo.t_ch 的统计信息更新时间和当前执行计划，经审批后安排收集统计信息"


def test_action_without_its_aside_beats_the_general_step():
    act = _action("由 DBA 对 demo.t_txn 收集统计信息（ANALYZE demo.t_txn）。", "P2")
    got = _plan([SHIFT, STALE], actions=[act])
    assert got["action"][:2] == ["由 DBA 对 demo.t_txn 收集统计信息（ANALYZE demo.t_txn）（需审批）", "由 DBA 对 demo.t_txn 收集统计信息（需审批）"]


def test_aside_with_a_warning_is_never_dropped():
    act = _action("由 DBA 清理 cdc_slot 对应的复制槽（下游确认停用之前不要删）。", "P1")
    got = _plan([SHIFT], actions=[act])
    assert not any(t.startswith("由 DBA 清理 cdc_slot") and "不要删" not in t for t in got["action"])


P2 = {"status": "issues", "top_severity": "P2", "unchecked": ["x"], "needs_human": 1, "fallback": False}


@pytest.mark.parametrize("title,want", [
    ("语句 2718406935（rpt_user）执行计划由 Hash Join 退化为 Nested Loop 导致单次耗时增至 6.5 倍并拉高 CPU", "单次耗时增至 6.5 倍并拉高 CPU"),
    ("语句 2718406935 执行计划由 Hash Join 变为 Nested Loop（t_txn 行数估算 1 vs 实际 725000）引发 CPU 突增", "单次耗时增至 6.5 倍"),
])
def test_long_plan_titles_keep_a_reading_and_a_table_in_the_line(title, want):
    line = digest_text.compose(_plan([SHIFT], title), P2)
    assert want in line and "核对 demo.t_txn、demo.t_ch 的统计信息更新时间和当前执行计划" in line and len(line) <= digest_text.LIMIT


@pytest.mark.parametrize("text", ["联系订单应用负责人核对业务结果后结束持锁会话（需DBA审批）",
                                  "由 DBA 清理归档目录里已备份的日志，需审批后人工执行，执行前后各记录一次目录占用和归档进度，并通知值班人员核对"])
def test_every_wording_of_a_risky_action_keeps_the_approval(text):
    for approval in ("", "需要且待审批"):
        options = digest._action_options([(text, approval)], [])
        assert options and all("审批" in t for t in options), options


def test_checking_steps_are_not_marked_as_needing_approval():
    options = digest._action_options([], ["核对 demo.t_txn、demo.t_ch 的统计信息更新时间和当前执行计划，经审批后安排收集统计信息"])
    assert options[-1] == "核对 demo.t_txn、demo.t_ch 的统计信息更新时间和当前执行计划"


@pytest.mark.parametrize("note,want", [
    ("触发文字里的「orderdb1」不在实例的库清单里，没有当成库名，按 postgres 登录", "实例上没有 orderdb1 库，读数取自 postgres"),
    ("触发里写了几个库（orderdb、paydb），分不清要看哪个，按 postgres 登录", "原话写了几个库，读数取自 postgres"),
    ("触发文字里的「orderdb1」不在实例的库清单里，没有当成库名", "实例上没有 orderdb1 库，读数取自默认库"),
    ("触发里像库名的有几个（orderdb、paydb），按 orderdb 登录，只看了这个库", "本次只看了 orderdb 库"),
])
def test_reading_from_the_default_database_instead_is_said_in_the_line(note, want):
    got = _build(_ledger(LOCK), _root("持锁阻塞", ["E1"]), _decide([_g("持锁阻塞", ids=["E1"])]), db_note=note)
    assert got["db"][0] == want
    assert want in digest_text.compose(got, P2)


def test_action_does_not_ask_for_a_blocker_already_named():
    lock = "先查阻塞链起点，与持锁会话的应用确认业务结果后再提交或回滚"
    named = digest._action_options([], [lock], "demo-svc 会话 140213876543232 空闲事务持锁 92 秒，阻塞 2 个会话")
    assert named and all("阻塞链起点" not in a for a in named) and named[0] == "与持锁会话的应用确认业务结果后再提交或回滚"
    assert digest._action_options([], [lock], "锁等待最长已 92 秒")[0] == lock


def test_lock_duration_is_rounded_not_cut():
    text = LOCK.summary.replace("2422.3s", "2426.7s")
    item = _item("E1", "triage.lock_chain", "root_waiters", 161, (SID, APP), text)
    got = _build(_ledger(item), _root("空闲事务持锁阻塞后续请求", ["E1"]), _decide([_g("空闲事务持锁阻塞后续请求", "P0", ["E1"])], top="P0"))
    assert "空闲事务持锁 2427 秒" in got["lead"][0]


def test_action_does_not_ask_what_statement_when_it_is_already_named():
    memory = "核对占用最高的会话在跑什么语句，与应用确认能否中断后再处理"
    named = digest._action_options([], [memory], "report-svc 会话 140231864313600 的语句 2846113907 占用内存 15.0 GB")
    assert named[0] == "与应用确认能否中断后再处理" and all("在跑什么语句" not in a for a in named)
    assert digest._action_options([], [memory], "动态内存使用率 93.4%")[0] == memory


def test_large_byte_counts_are_grouped_for_reading(monkeypatch):
    monkeypatch.setattr(digest.readings, "index_totals", lambda _s, _l: [("trade.t_order", 9000000000)])
    ask = {"trigger": {"text": "索引合计是否超过 8,000,000,000 字节"}}
    texts, _action, over = digest._index(ask, None)
    assert over and texts[0] == "trade.t_order 索引合计 9,000,000,000 字节，超过 8,000,000,000 字节的阈值"
    assert digest._index({"trigger": {"text": "索引合计多大"}}, None)[0] == ["trade.t_order 索引合计 9,000,000,000 字节"]
    monkeypatch.setattr(digest.readings, "index_totals", lambda _s, _l: [("trade.t_order", 9000000000.0)])
    assert digest._index({"trigger": {"text": "索引合计多大"}}, None)[0] == ["trade.t_order 索引合计 9,000,000,000 字节"]


HISTORY = _item("E24", "sql:sqltune.exec_history", "change", {"during_ms": 1134960.0, "before_ms": 175550.0},
             ("2718406935", "t_txn", "t_chan_txn"),
             "所问时段 09:54–10:44 里活跃会话涨得最多的语句 2718406935：按小时的执行历史（statement_history）：2030-01-03 09:00 那一小时起"
             "执行计划变了（计划指纹 07bf4b7f → c8e89894，首个算子 Hash Join → Nested Loop），时段内单次平均 1134960.0 ms，"
             "是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍")
SLOW = _health("E29", "SLOWSQL_TOP", "慢 SQL", "Top1 avg 2514944ms ×9", ("实例",))


def test_slow_sql_issue_names_the_statement_its_evidence_already_found():
    """体检的慢 SQL 是累计榜的读数,没有语句号;问题项引用了换计划的那条语句时写那一条。"""
    issue = _g("慢 SQL Top1 平均耗时偏高", "P2", ["E29", "E24"], "SLOWSQL_TOP")
    got = _build(_ledger(SLOW, HISTORY), None, _decide([issue], top="P2"))
    assert got["lead"] == ["语句 2718406935 单次耗时 1135 秒，是此前的 6.5 倍"]
    assert got["action"][0] == "核对 t_txn、t_chan_txn 的统计信息更新时间和当前执行计划，经审批后安排收集统计信息"


def test_issue_without_sharper_evidence_keeps_its_own_reading():
    issue = _g("慢 SQL Top1 平均耗时偏高", "P2", ["E29"], "SLOWSQL_TOP")
    assert _build(_ledger(SLOW, HISTORY), None, _decide([issue], top="P2"))["lead"] == ["最慢 SQL 平均 2514.9 秒、执行 9 次"]
    archive = _health("E30", "ARCHIVE_LAG", "归档落后", "173.8G", ("dn_6001",))
    other = _g("归档落后", "P1", ["E30", "E24"], "ARCHIVE_LAG")
    assert _build(_ledger(archive, HISTORY), None, _decide([other]))["lead"] == ["dn_6001 归档落后 173.8G"]


def test_lock_issue_names_the_blocking_session():
    wait = _health("E31", "LOCK_WAIT_LONG", "最长锁等待", "2422s", ("实例",))
    issue = _g("锁等待时间过长", "P0", ["E31", "E1"], "LOCK_WAIT_LONG")
    got = _build(_ledger(wait, LOCK), None, _decide([issue], top="P0"))
    assert got["lead"] == ["%s 会话 %s 空闲事务持锁 2422 秒，阻塞 161 个会话" % (APP, SID)]


def test_hourly_history_is_not_said_as_an_exact_moment():
    """执行历史按小时统计:「09:00 那一小时起」是 9 点多,不写成 09:00 起。"""
    title = "语句 2718406935 在 01-03 09:00 起执行计划由 Hash Join 变为 Nested Loop"
    got = _build(_ledger(HISTORY), _root(title, ["E24"]), _decide([_g(title, "P2", ["E24"])], top="P2"))
    assert got["lead"][0].startswith("语句 2718406935 在 01-03 9 点多起执行计划由 Hash Join 变为 Nested Loop")
    exact = "语句 2718406935 在 09:54 起执行计划改变"
    assert "09:54 起" in _build(_ledger(HISTORY), _root(exact, ["E24"]), _decide([_g(exact, "P2", ["E24"])], top="P2"))["lead"][0]


def _param_rows(*rows, eid="E14"):
    value = {"fetched_at": "2030-01-03 16:00:21", "rows": [
        {"parameter_name": n, "old_value": a, "new_value": b, "update_result": r, "updated_at": t} for n, a, b, r, t in rows]}
    return _item(eid, "api:api.gaussdb.config.change_history", "change", value, (), "时间窗内参数模板修改 %d 条" % len(rows))


LOWERED = _param_rows(("work_mem", "64MB", "4MB", "SUCCESS", "2030-01-03 13:00:48"))
SNAPSHOT = _item("E31", "record:gaussdb-changes", "新值", "4096", ("work_mem",),
                 "WDR 快照 9219 → 9220（2030-01-03 12:59:50 – 2030-01-03 13:59:50）之间，GUC 参数变化（快照区间）：work_mem 的 新值 = 4096"
                 "（旧值=65536，单位=kB，生效方式=user）", category="GUC 参数变化（快照区间）")
SPILL = _health("E62", "WDR_TEMP_SPILL", "临时文件溢出", "56941.67MiB", ("3058812746",))
BUSY = _health("E36", "ACTIVE_HIGH", "活跃会话数", "42", ("实例",))


FOUND = types.SimpleNamespace(status="issues_found", health_issues=())       # 判断是「体检问题已确认」,问题项没有标题


def _spill_among_others(*cited, basis=""):
    """体检问题没有正文标题时的样子:慢 SQL、活跃会话、溢出同为 P2,溢出那条引用了参数变更。"""
    rows = [_g("", "P2", ["E29"], "SLOWSQL_TOP", basis), _g("", "P2", ["E36"], "ACTIVE_HIGH"),
            _g("", "P2", ["E62", *(it.id for it in cited)], "WDR_TEMP_SPILL")]
    return _build(_ledger(SLOW, BUSY, SPILL, *cited), FOUND, _decide(rows, top="P2"))


def test_issue_backed_by_a_parameter_change_leads_and_says_the_change():
    got = _spill_among_others(LOWERED, SNAPSHOT)
    assert got["lead"] == ["13:00 参数 work_mem 由 64MB 改为 4MB，语句 3058812746 临时文件溢出 55.6 GB",
                           "参数 work_mem 由 64MB 改为 4MB，语句 3058812746 临时文件溢出 55.6 GB"]
    assert got["action"][0] == "与变更负责人确认 work_mem 的改动是否符合预期，评估影响后经审批决定是否改回 64MB"
    assert got["more"][0] == "最慢 SQL 平均 2514.9 秒、执行 9 次" and got["others"] == 2


def test_parameter_change_known_only_from_snapshots_has_no_exact_time():
    got = _spill_among_others(SNAPSHOT)
    assert got["lead"] == ["参数 work_mem 由 64 MB 改为 4 MB，语句 3058812746 临时文件溢出 55.6 GB"]
    assert got["action"][0].endswith("经审批决定是否改回 64 MB")


def test_parameter_change_on_another_day_carries_the_date():
    earlier = _param_rows(("work_mem", "64MB", "4MB", "SUCCESS", "2030-01-02 13:00:48"))
    assert _spill_among_others(earlier)["lead"][0].startswith("01-02 13:00 参数 work_mem 由 64MB 改为 4MB，")


@pytest.mark.parametrize("rows", [
    [("work_mem", "4MB", "64MB", "SUCCESS", "2030-01-03 14:00:00"), ("work_mem", "64MB", "4MB", "SUCCESS", "2030-01-03 13:00:48")],
    [("work_mem", "64MB", "4MB", "FAILED", "2030-01-03 13:00:48")],
    [("work_mem", "", "4MB", "SUCCESS", "2030-01-03 13:00:48")]])
def test_parameter_change_that_is_reverted_failed_or_incomplete_is_not_said(rows):
    got = _spill_among_others(_param_rows(*rows))
    assert not any("work_mem 由" in t for t in got["lead"] + got["more"] + got["action"])


def test_several_changed_parameters_name_the_one_this_issue_is_about():
    got = _spill_among_others(_param_rows(("max_connections", "800", "1000", "SUCCESS", "2030-01-03 13:01:00"),
                                          ("work_mem", "64MB", "4MB", "SUCCESS", "2030-01-03 13:00:48")))
    assert got["lead"][0] == "13:00 参数 work_mem 由 64MB 改为 4MB（同期共改 2 项参数），语句 3058812746 临时文件溢出 55.6 GB"


def test_worsening_issue_still_comes_before_one_backed_by_a_change():
    got = _spill_among_others(LOWERED, basis="正在恶化：近 5 个窗口持续上升")
    assert got["lead"] == ["最慢 SQL 平均 2514.9 秒、执行 9 次"]
    assert got["more"][0].startswith("参数 work_mem 由 64MB 改为 4MB，")


def test_background_issue_does_not_borrow_a_parameter_change():
    disk = _health("E32", "STORAGE_LARGE", "表空间 pg_default", "1521.3G", ("pg_default",))
    rows = [_g("", "P2", ["E32", "E14"], "STORAGE_LARGE"), _g("", "P2", ["E36"], "ACTIVE_HIGH")]
    got = _build(_ledger(disk, BUSY, LOWERED), FOUND, _decide(rows, top="P2"))
    assert got["lead"] == ["活跃会话 42 个"] and got["more"] == ["表空间 pg_default 占用 1521.3G"]


def test_issue_with_a_named_object_leads_over_an_overall_count():
    rows = [_g("", "P2", ["E36"], "ACTIVE_HIGH"), _g("", "P2", ["E29", "E24"], "SLOWSQL_TOP")]
    got = _build(_ledger(BUSY, SLOW, HISTORY), FOUND, _decide(rows, top="P2"))
    assert got["lead"] == ["语句 2718406935 单次耗时 1135 秒，是此前的 6.5 倍"] and got["more"] == ["活跃会话 42 个"]


@pytest.mark.parametrize("raw,want", [("56941.67MiB", "55.6 GB"), ("41.31MiB", "41.3 MB"), ("2.5GiB", "2.5 GB")])
def test_binary_units_are_written_for_people(raw, want):
    assert digest.findings.finding(_health("E62", "WDR_TEMP_SPILL", "临时文件溢出", raw, ("305",)), ()).fact == "语句 305 临时文件溢出 " + want


def _uncited_change(change, ts="2030-01-03 13:59:00", issue=("E62", "WDR_TEMP_SPILL")):
    """问题项只引用了自己的读数,参数变更在台账里、没有被引用。"""
    spill = _item("E62", "record:gaussdb-wdr collect", "临时文件溢出", "56941.67MiB", ("3058812746",),
                  "WDR 快照：临时文件溢出 = 56941.67MiB（发现 WDR_TEMP_SPILL，阈值 >2048.00MiB）", ts=ts)
    rows = [_g("", "P2", ["E36"], "ACTIVE_HIGH"), _g("", "P2", [issue[0]], issue[1])]
    return _build(_ledger(BUSY, spill, change), FOUND, _decide(rows, top="P2"))


def test_related_change_in_the_ledger_is_said_even_when_the_issue_did_not_cite_it():
    for change in (LOWERED, SNAPSHOT):
        got = _uncited_change(change)
        assert re.search(r"参数 work_mem 由 64 ?MB 改为 4 ?MB，语句 3058812746 临时文件溢出 55.6 GB$", got["lead"][0]), got["lead"]


def test_uncited_change_must_come_before_the_reading_and_be_about_it():
    assert _uncited_change(LOWERED, ts="2030-01-03 12:59:00")["lead"] == ["活跃会话 42 个"]      # 改参在读数之后
    assert _uncited_change(LOWERED, ts="")["lead"] == ["活跃会话 42 个"]                         # 读数没有时刻
    other = _param_rows(("max_connections", "800", "1000", "SUCCESS", "2030-01-03 13:00:48"))
    assert _uncited_change(other)["lead"] == ["活跃会话 42 个"]
    got = _build(_ledger(SLOW, LOWERED), FOUND, _decide([_g("", "P2", ["E29"], "SLOWSQL_TOP")], top="P2"))
    assert got["lead"] == ["最慢 SQL 平均 2514.9 秒、执行 9 次"]                                 # 这条发现与 work_mem 无关
