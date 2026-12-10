"""record 用真实技能输出核对后的几处修正(common/skillrecord/、common/evidence/skillrec.py)。

1. sqltune 的「语句累计统计」与 slowsql / procinfo / topsql 累计榜同一口径:只作背景,confirmed=False;
2. 锁阻塞是「慢 / 卡住 / 超时」和「连接被占满」的常见成因:所问是这两类时,lockwait 点名持锁根会话的告警可作落点;
3. lockwait 时段回看的发现同时点名等待方和被等的一方时,被等的一方排前面,落点不再指到被挡的等待方;
7. 指标本身以对象开头(「库 X 的冻结水位」「schema.table 估算膨胀」)时,摘要不再重复对象;
8. 说明类条目(不可用、限制说明、验证说明、计划附注)只作背景;限制说明去掉 Markdown 标题和给模型的引导语。
样例是手工构造的,取值与任何回放场景无关。
"""
from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.submission import prepare_submission
from common.skillrecord import base
from common.skillrecord import explain as ex
from common.skillrecord import sqltune

SUPPORTED = skillrecord.supported()
HANG = "下单接口从十几分钟前开始大面积卡住，一直报超时，帮忙查下原因"
CONN = "连接数快到上限了，是谁占的？"
MEMORY = "实例内存涨得很快，是谁在用"
LIMITS = ("## 限制说明\n\n以下是这次做不到的部分与真实原因(请原样转告用户,并说明需要谁做什么):\n\n"
          "- **回看最近一段的阻塞,这次做不到**:样本还没落表。\n- 要做到需要:等样本落表后再回看。\n")


def _ledger(query):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text=query,
                          eval_window={"begin": "now", "end": "now", "mode": "now"},
                          items=(EvidenceItem(id="E1", source="triage.changes", summary="近 24 小时没有变更"),))


def _finding(code, metric, value, evidence, severity=2, dimension="Locks"):
    return {"dimension": dimension, "code": code, "severity": severity, "metric": metric, "value": value,
            "threshold": "x", "evidence": evidence, "sql_id": "", "skill": "gaussdb-lockwait"}


NOW = {"skill": "gaussdb-lockwait", "checked_at": "2031-05-06 10:00:00", "summary": "此刻有 30 对阻塞关系。",
       "findings": [_finding("LOCK_WAIT", "等待方最长语句运行时间", "40.0s", "30 个会话被阻塞"),
                    _finding("LOCK_ROOT_IDLE_XACT", "空闲事务持锁", "会话 7001", "状态 idle in transaction")]}


def _span(roots=({"sessionid": 7001, "blocked": 30, "state": "idle in transaction"},)):
    pair = {"waiter": 7002, "holder": 7001, "wait_s": 600.0, "samples": 60,
            "first": "2031-05-06 09:50:00", "last": "2031-05-06 09:59:50"}
    asp = {"begin": "2031-05-06 09:30:00", "end": "2031-05-06 10:00:00", "available": True, "samples": 900,
           "step_s": 10.0, "gaps": [], "roots": list(roots), "pairs": [pair], "chains": []}
    long_wait = _finding("LOCK_WAIT_LONG", "最长锁等待（时段回看）", "约 600s",
                         "最久的是会话 7002 等会话 7001（transactionid 锁）", severity=3)
    return {"skill": "gaussdb-lockwait", "findings": [long_wait], "summary": "回看:30 个会话被挡。", "asp": asp,
            "limits": LIMITS}


def _record(query, payload):
    cmd = skillrec.parse_command(["gaussdb-lockwait"], SUPPORTED)
    return skillrec.record(_ledger(query), cmd, payload, skillrecord.convert)


# ---------------------------------------------------------------- 1. sqltune 累计只作背景

def test_sqltune_cumulative_stats_are_background_only():
    trend = {"stats": {"calls": 120, "avg_ms": 2.5, "max_ms": 90.0, "total_ms": 300.0},
             "jump": {"hour": "2031-05-06 09:00:00", "avg_ms": 30.0, "baseline_ms": 3.0, "ratio": 10.0}}
    items = skillrecord.convert(sqltune.SKILL, {"sql_id": "5551", "plan_skipped": "写语句不取计划", "trend": trend})
    cum = [i for i in items if i["category"] == sqltune.CATEGORY_CUM]
    assert len(cum) == 4 and all(i["confirmed"] is False for i in cum)
    assert all("只作背景" in i["scope"] and "只作背景" in i["summary"] and i["ts"] == "" for i in cum)
    jump = [i for i in items if i["category"] == sqltune.CATEGORY_JUMP]
    assert jump and all(i.get("confirmed", True) is True for i in jump), "判定的那个小时不是累计值,照旧"


# ---------------------------------------------------------------- 2. 锁阻塞对「卡住 / 连接满」对题

def test_idle_root_holding_locks_is_a_seed_for_hang_and_connection_questions():
    for query in (HANG, CONN):
        rec = _record(query, NOW)
        assert [it.objects for it in rec.seeds] == [("会话 7001",)], query
        tpl = skillrec.potential_template(rec.seeds)
        assert tpl["root_causes"][0]["primary_object"] == "会话 7001"
        assert prepare_submission(rec.ledger, tpl).result.ok


def test_lock_readings_are_not_widened_for_other_symptoms():
    assert _record(MEMORY, NOW).seeds == ()
    assert not skillrec._on_topic(CONN, "gaussdb-health", "Storage Usage 表空间 ts1")
    assert not skillrec._on_topic(CONN, "gaussdb-wdr", "Wait Events 轻量级锁争用"), "LWLock 不是锁阻塞"
    assert skillrec._on_topic(HANG, "gaussdb-lockwait", "Locks 空闲事务持锁")


# ---------------------------------------------------------------- 3. 被等的一方排前面

def test_span_finding_names_the_root_before_the_blocked_waiter():
    items = skillrecord.convert("gaussdb-lockwait", _span())
    long_wait, = [i for i in items if i["metric"] == "最长锁等待（时段回看）"]
    assert long_wait["objects"] == ["会话 7001", "会话 7002"]
    rec = _record(HANG, _span())
    assert skillrec.potential_template(rec.seeds)["root_causes"][0]["primary_object"] == "会话 7001"


def test_holder_goes_first_even_when_it_is_not_listed_as_a_root():
    items = skillrecord.convert("gaussdb-lockwait", _span(roots=()))
    long_wait, = [i for i in items if i["metric"] == "最长锁等待（时段回看）"]
    assert long_wait["objects"] == ["会话 7001", "会话 7002"]


def test_now_mode_keeps_the_order_found_in_the_text():
    payload = dict(NOW, findings=[_finding("LOCK_X", "互等", "会话 7003、会话 7004", "两个会话互相等待")])
    item, = [i for i in skillrecord.convert("gaussdb-lockwait", payload) if i["metric"] == "互等"]
    assert item["objects"] == ["会话 7003", "会话 7004"]


# ---------------------------------------------------------------- 7. 摘要不重复对象

def test_summary_does_not_repeat_an_object_already_leading_the_metric():
    payload = {"skill": "gaussdb-vacuum", "findings": [
        {"dimension": "Freeze Age", "code": "VACUUM_FREEZE_AGE", "severity": 2, "metric": "库 appdb 的冻结水位",
         "value": "91.0%", "threshold": ">85%", "evidence": "冻结水位偏高", "sql_id": "", "skill": "gaussdb-vacuum"},
        {"dimension": "Bloat", "code": "VACUUM_BLOAT", "severity": 2, "metric": "app.t_order 估算膨胀",
         "value": "40%", "threshold": ">30%", "evidence": "死元组偏多", "sql_id": "", "skill": "gaussdb-vacuum"}]}
    freeze, bloat = skillrecord.convert("gaussdb-vacuum", payload)
    assert freeze["objects"] == ["库 appdb"] and "Freeze Age：库 appdb 的冻结水位 = 91.0%" in freeze["summary"]
    assert "库 appdb 的 库 appdb" not in freeze["summary"]
    assert bloat["objects"] == ["app.t_order"] and "Bloat：app.t_order 估算膨胀 = 40%" in bloat["summary"]
    assert base.object_metric(["会话 7001"], "空闲事务持锁") == "会话 7001 的 空闲事务持锁"


# ---------------------------------------------------------------- 8. 说明类只作背景

def test_lockwait_limits_are_plain_text_and_background_only():
    limits, = [i for i in skillrecord.convert("gaussdb-lockwait", _span()) if i["metric"] == "限制说明"]
    assert limits["confirmed"] is False
    assert "##" not in limits["value"] and "请原样转告" not in limits["value"]
    assert "回看最近一段的阻塞,这次做不到" in limits["value"] and "要做到需要" in limits["value"]


def test_unavailable_notes_are_background_but_footers_with_numbers_stay():
    changes = skillrecord.convert("gaussdb-changes", {"hours": 24, "ddl_count": 1, "stats_count": 0})
    unavailable = [i for i in changes if i["metric"] == "不可用"]
    counts = [i for i in changes if i["metric"] == "DDL 条数"]
    assert unavailable and all(i["confirmed"] is False for i in unavailable)
    assert counts and all(i.get("confirmed", True) is True for i in counts)
    footer = base.footer_item({"dimension": "Top SQL", "footer": "另有 1 条系统 SQL 未列入(合计 12 秒)"},
                              base.Scope("x"), "gaussdb-wdr collect")
    assert base.as_background(footer).get("confirmed", True) is True, "脚注带实测数字,不算说明"
    verify = ex.note("索引验证", "说明", "虚拟索引验证这次不可用", ["5551"], base.Scope("x"), sqltune.SKILL)
    assert base.as_background(verify)["confirmed"] is False


def test_plan_notes_and_sqltune_limits_are_background_only():
    notes = ex.note_items(["算子实际行数以节点的 actual 字段为准"], ["5551"], base.Scope("x"))
    assert notes and all(i["confirmed"] is False for i in notes)
    limits = sqltune._limit_items(LIMITS, ["5551"], base.Scope("x"))
    assert [i["value"] for i in limits] == ["**回看最近一段的阻塞,这次做不到**:样本还没落表。", "要做到需要:等样本落表后再回看。"]
    assert all(i["confirmed"] is False and i["category"] == sqltune.CATEGORY_LIMITS for i in limits)
