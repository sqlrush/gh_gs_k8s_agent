"""巡检素材与「待人工确认」里写给提交者的原话换成给用户的说法(v1.7.8)。

现场(1.7.7):
  · 降级收尾的待人工确认写「根因这次还定不下来（已用完修正机会）」(closing.decide 把诊断脚本的降级原因原样拼进去);
  · 证据门的跨对象退回原话「条件引用了另一个对象的记录（E49 的对象是 实例）」经潜在根因的「还差」进了素材与
    待人工确认,正文写出「但需注意 E49 的对象是实例而非 dn_6002 本身」(public_gaps.INTERNAL 没收这个引子);
  · 待人工确认拼成病句「要确认是不是 X 造成的，还需要：缺少……」(attention._root_item);
  · 告警核实依据的出处写「库内脚本 env.os_runtime」「库内脚本 health.live_counters」,没有中文名的平台接口写成
    「api.gaussdb.backup.policy（api.gaussdb.backup.policy）」(inspect_writing._source_label)。
钉住:四处都换成给用户的说法;退回给提交者的原话(grounding)一字不动,证据门判定不变。"""
import json
import pathlib
from types import SimpleNamespace

import pytest

from common.evidence import grounding, inspect_writing, public_gaps
from common.evidence.ledger import EvidenceLedger
from common.inspect import alert_probe, attention, closing

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_closeout" / "ins02_L88ybRD"
INTERNAL_WORDS = ("修正机会", "证据门", "收口", "采证", "E49 的对象是", "条件引用了另一个对象")


def _ledger():
    return EvidenceLedger.from_dict(json.loads((FIXTURE / "ledger.json").read_text(encoding="utf-8")))


@pytest.mark.parametrize("reason, want", [
    ("已用完修正机会", "这次巡检里还没能把根因核实到可以下结论"),
    ("剩下的时间不够再修正一次", "取证时间不够，这次巡检里还没能把根因核实到可以下结论"),
    ("采集时间已到", "取证时间不够，这次巡检里还没能把根因核实到可以下结论"),
    ("", "这次巡检里还没能把根因核实到可以下结论"),
])
def test_degraded_close_names_the_gap_in_plain_words(reason, want):
    pack = SimpleNamespace(degraded=True, degrade_reason=reason, judgment=None)
    decision = closing.decide(_ledger(), pack, {})
    assert want in decision.human
    assert not [w for item in decision.human for w in INTERNAL_WORDS if w in item]


def test_degraded_close_without_a_pack_keeps_the_level_rule():
    """照旧:没有结论包时按降级处理(issues,级别按此刻读数,不报 healthy)。"""
    decision = closing.decide(_ledger(), None, {})
    assert decision.status == "issues" and decision.confidence == "inconclusive"
    assert "这次巡检里还没能把根因核实到可以下结论" in decision.human


def _cross(eid="E49", obj="实例", tail=grounding.CROSS_CONDITION):
    """grounding.py 跨对象退回的原样格式。"""
    return "%s（%s 的对象是 %s）：%s" % (grounding.CROSS_OBJECT, eid, obj, tail)


@pytest.mark.parametrize("detail, want", [
    (_cross(), "直接落在这个对象上的读数（现有读数记的是实例）"),
    (_cross("E24", "会话 140213901234567", grounding.CROSS_CONTEXT),
     "直接落在这个对象上的读数（现有读数记的是会话 140213901234567）"),
    (grounding.CROSS_OBJECT, "直接落在这个对象上的读数"),
])
def test_cross_object_gap_is_written_for_the_reader(detail, want):
    got = public_gaps.public(detail)
    assert got == want
    assert not [w for w in INTERNAL_WORDS if w in got]


def test_other_ledger_id_subjects_are_dropped_from_gaps():
    got = public_gaps.public("把该会话与锁等待连起来的读数（E12 的对象是 实例）；E13 的对象是会话 77")
    assert got == "把该会话与锁等待连起来的读数"


def test_gate_message_to_the_submitter_is_unchanged():
    """退回给提交者的原话与判定不动:只改进素材、进待人工确认的那一份。"""
    assert grounding.CROSS_OBJECT == "条件引用了另一个对象的记录"
    assert public_gaps.public("需要将该对象和实际症状连起来的实测记录") == "需要将该对象和实际症状连起来的实测记录"


@pytest.mark.parametrize("missing, want", [
    ("缺少把备份进程与主机 CPU 冲高直接连起来的实测", "把备份进程与主机 CPU 冲高直接连起来的实测"),
    ("还差持锁会话的语句文本", "持锁会话的语句文本"),
    ("尚未取得主机 gauss-713c_root_1 的故障时刻", "取得主机 gauss-713c_root_1 的故障时刻"),
    ("需要将该对象和实际症状连起来的实测记录", "将该对象和实际症状连起来的实测记录"),
    ("持锁会话的语句文本", "持锁会话的语句文本"),
    ("缺乏统计信息新鲜度的读数", "缺乏统计信息新鲜度的读数"),          # 不是引子
    ("未核实的平台记录", "未核实的平台记录"),
])
def test_root_item_does_not_stack_two_lead_words(missing, want):
    rc = SimpleNamespace(title="大事务长时间持锁", primary_object="", db_mechanism="", app_view="", impact="",
                         missing=missing)
    assert attention._root_item(rc) == "要确认是不是「大事务长时间持锁」造成的，还需要：%s" % want


@pytest.mark.parametrize("source, want", [
    ("sql:env.os_runtime", "主机运行信息"),
    ("sql:health.live_counters", "库内实时计数"),
    ("api:inspect.external_load", "库外负载对齐"),
    ("api:api.gaussdb.backup.policy", "api.gaussdb.backup.policy"),
    ("api:api.tpops.alarm.records", "TPOPS 告警结果列表（api.tpops.alarm.records）"),
])
def test_alert_basis_sources_have_reader_names(source, want):
    assert inspect_writing._source_label(source) == want


def test_every_alert_probe_script_has_a_reader_name():
    scripts = {getattr(alert_probe, name) for name in ("OS_RUNTIME", "LIVE_COUNTERS", "MEMORY", "CONN_STATES",
                                                       "OVERVIEW", "REPLICATION", "LOCK_CHAIN", "STMT_HIST")}
    labels = {s: inspect_writing._source_label("sql:" + s) for s in scripts}
    assert [s for s, label in labels.items() if s in label or "库内脚本" in label] == []
