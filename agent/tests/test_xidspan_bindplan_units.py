"""事务号跨度对照 2^31 / 2^32、绑定参数语句的通用计划提示(v1.7.3)。读数都是编的。"""
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-vacuum" / "scripts"))

import xidspan  # noqa: E402
from common import bindplan  # noqa: E402
from common.skillrecord import explain as ex  # noqa: E402
from common.skillrecord.base import Scope  # noqa: E402

# 处置写成「动作 + 对象名」,不写系统函数调用(红线「不写系统 SQL」;v1.7.3 rc10)
SYSTEM_CALL = re.compile(r"(?<![A-Za-z_])(?:pg|gs)_\w+\s*\(", re.I)


def test_span_over_2_32_gets_the_comparison():
    text = xidspan.lag_note(1_000_000_000, 1_000_000_000 + 2 ** 32 + 5)
    assert "2^32" in text and "4,294,967,296" in text and "VACUUM FULL" in text


def test_span_between_2_31_and_2_32_warns_with_remaining():
    text = xidspan.lag_note(10, 10 + 2 ** 31 + 100)
    assert "2^31" in text and "只差" in text


def test_small_span_has_no_note():
    assert xidspan.lag_note(100, 5_000_000) == ""


def test_inactive_slot_far_behind_gets_the_drop_action_with_confirmation_and_no_system_call():
    note = xidspan.slot_note("old_cdc", "xmin= catalog_xmin=1000 active=false", 1000 + 2 ** 32 + 7)
    assert "catalog_xmin" in note and "2^32" in note
    assert "删除复制槽 old_cdc" in note and "确认" in note and "需人工执行" in note
    assert not SYSTEM_CALL.search(note) and not SYSTEM_CALL.search(xidspan.DISPOSAL_SLOT % "old_cdc")
    assert "删除复制槽 old_cdc" in xidspan.DISPOSAL_SLOT % "old_cdc"


def test_inactive_slot_slightly_behind_is_not_dropped():
    note = xidspan.slot_note("nightly", "xmin=1000 catalog_xmin=1000 active=false", 1000 + 30_000_000)
    assert "30,000,000" in note and "删除复制槽" not in note


def test_active_slot_far_behind_is_not_dropped():
    note = xidspan.slot_note("live", "xmin= catalog_xmin=1000 active=true", 1000 + 2 ** 32 + 7)
    assert "2^32" in note and "删除复制槽" not in note


def test_spans_over_2_31_become_findings_with_slot_and_node_objects():
    """vacuum --format json 只带发现:跨度越过 2^31 的复制槽与节点各成一条发现,经 record 记成台账读数。"""
    import json
    from common import skillrecord
    from common.finding import findings_to_json
    nxt = 5_000_000 + 2 ** 32 + 9
    blockers = [{"source": "replication_slot", "identifier": "old_cdc",
                 "detail": "xmin= catalog_xmin=5000000 active=false"},
                {"source": "replication_slot", "identifier": "night_sync",
                 "detail": "xmin= catalog_xmin=%d active=false" % (nxt - 1_000_000)},
                {"source": "xmin_holder", "identifier": "会话 1", "detail": "x"}]
    lag = [{"node": "dn_1", "oldest_xmin": "5000000", "next_xid": str(nxt)}]
    found = xidspan.findings(blockers, lag)
    assert [f.code for f in found] == [xidspan.CODE] * 3                    # 节点、越界槽、小跨度槽的对照;会话不成发现
    assert [int(f.severity) for f in found] == [3, 3, 1]
    assert all(int(f.value) == 2 ** 32 + 9 for f in found[:2]) and int(found[2].value) == 1_000_000
    items = skillrecord.convert("gaussdb-vacuum", json.loads(findings_to_json(found, skill="gaussdb-vacuum")))
    slot = next(i for i in items if i["metric"] == "catalog_xmin 与当前事务号的差值")
    assert slot["objects"] == ["复制槽 old_cdc"] and slot["value"] == str(2 ** 32 + 9)
    assert "2^32" in slot["summary"] and "删除复制槽 old_cdc" in slot["summary"]
    assert not SYSTEM_CALL.search(slot["summary"])
    assert "5,000,000" in slot["summary"] and "挡住" in slot["summary"] and "导致" in slot["summary"]
    node = next(i for i in items if i["metric"] == "最老 xmin 落后下一个事务号")
    assert node["objects"] == ["复制槽 old_cdc"]                            # 最老 xmin 与槽的 catalog_xmin 相同
    assert node["value"] == str(2 ** 32 + 9) and "dn_1" in node["summary"] and "4,294,967,295" in node["summary"]


def test_small_inactive_slot_gets_a_keep_note_and_health_path_names_the_slot():
    from common.skillrecord.base import finding_objects
    nxt = 5_000_000 + 2 ** 32 + 9
    slots = [{"source": "replication_slot", "identifier": "old_cdc", "detail": "xmin= catalog_xmin=5000000 active=false"},
             {"source": "replication_slot", "identifier": "night_sync",
              "detail": "xmin= catalog_xmin=%d active=false" % (nxt - 1_000_000)}]
    found = xidspan.findings(slots, [{"oldest_xmin": "5000000", "next_xid": str(nxt)}])
    keep = found[-1]
    assert int(keep.severity) == 1 and "night_sync" in keep.evidence and "保留" in keep.evidence
    assert "删除" not in keep.evidence and not SYSTEM_CALL.search(keep.evidence)
    assert [finding_objects(f.to_dict()) for f in found] == [["old_cdc"], ["old_cdc"], ["night_sync"]]
    lone = xidspan.findings(slots[1:], [{"oldest_xmin": str(nxt - 1_000_000), "next_xid": str(nxt)}])
    assert lone == []                                                       # 没有越界来源时不出对照


def test_span_between_2_31_and_2_32_is_a_warning_and_active_slot_has_no_drop():
    nxt = 100 + 2 ** 31 + 50
    found = xidspan.findings([{"source": "replication_slot", "identifier": "cdc",
                               "detail": "xmin=100 catalog_xmin= active=true"}], [{"next_xid": str(nxt)}])
    assert len(found) == 1 and int(found[0].severity) == 2 and found[0].metric == "xmin 与当前事务号的差值"
    assert "只差" in found[0].evidence and "删除复制槽" not in found[0].evidence


def test_no_next_xid_or_small_spans_give_no_findings():
    slot = [{"source": "replication_slot", "identifier": "s", "detail": "xmin=1 catalog_xmin= active=false"}]
    assert xidspan.findings(slot, []) == []
    assert xidspan.findings(slot, [{"oldest_xmin": "1", "next_xid": "900000"}]) == []


def test_bind_parameter_detection_ignores_literals():
    assert bindplan.has_bind("SELECT * FROM t WHERE a = $1")
    assert not bindplan.has_bind("SELECT '$1' FROM t WHERE a = ?")
    assert "plan_cache_mode" in bindplan.HINT and "待验证" in bindplan.HINT


_PLAN = """Nested Loop  (cost=0.00..10.00 rows=10 width=8) (actual time=0.1..9.0 rows=50000 loops=1)
  ->  Seq Scan on t  (cost=0.00..5.00 rows=10 width=8) (actual time=0.1..1.0 rows=50000 loops=1)"""


def test_misestimate_mentions_generic_plan_only_for_bound_statements():
    bound = ex.misestimate_items(_PLAN, [], Scope("x"), sql="SELECT * FROM t WHERE a = $1")
    plain = ex.misestimate_items(_PLAN, [], Scope("x"), sql="SELECT * FROM t WHERE a = 5")
    assert bound and any("通用计划" in str(it) for it in bound)
    assert plain and not any("通用计划" in str(it) for it in plain)


# ---------------------------------------------------------------- 定时作业会话占内存:先停作业再取消(v1.7.3)

def test_job_session_disposal_disables_job_before_cancelling():
    sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-memanalyze" / "scripts"))
    import sessrun  # noqa: E402
    info = {"pid": "11", "sessionid": "11", "state": "active", "application_name": "JobWorker",
            "query": "call s.p_build(1)"}
    text = sessrun.disposal(info)
    assert text.index("停用或暂停") < text.index("取消该作业会话正在执行的语句")
    assert "两步都要做" in text and "不会释放" in text and "需人工执行" in text
    assert "s.p_build" in text and "pid 11" in text            # 所调过程与会话号取自读数
    assert not text.startswith("需要立即释放内存时")             # 不写成可选项
    plain = sessrun.disposal(dict(info, application_name="report-svc"))
    assert "停用" not in plain


def test_job_id_from_readings_is_used_when_present():
    from common import jobstop
    assert "作业 3301" in jobstop.steps_text("pid 1", "call s.p()", job_id="3301")
    assert "按所调过程 s.p 查" in jobstop.steps_text("pid 1", "call s.p()")


def test_triage_memory_cancel_for_job_session_disables_job_first_and_passes_gate():
    from common.evidence import action_policy
    from common.triage import running_mem, running_sql
    from common.triage.candidates import _action
    from common.triage.pack import TriageEvidence
    item = TriageEvidence(id="E3", source=running_mem.SOURCE, category="sql", metric=running_mem.METRIC,
                          summary="会话 pid=11（JobWorker / u1）占用动态内存 70 GB，语句 call s.p_build(1)",
                          objects=("11", "123"))
    text = running_mem.cancel_text(item)
    assert text.index("停用或暂停") < text.index("取消该作业会话正在执行的语句")
    assert "pid=11" in text and "s.p_build" in text
    action = _action(item, "pid=11", "应用侧处理", text, running_mem.CANCEL_VERIFY, running_sql.cancel_risk(item),
                     executor="应用侧", priority="P0", approval="需要且待审批")
    assert list(action_policy.field_errors(action)) == []
