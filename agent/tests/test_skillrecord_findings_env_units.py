"""技能实测转台账条目 · vacuum / waitevent(common/skillrecord/findings_env.py,两者的 --format json 只有发现信封)。

钉住:发现逐条照抄(指标、数值、阈值原样);vacuum 的对象从发现文字里认(依据开头的表、膨胀指标里的表、
冻结水位的库、挡着回收的会话 / 复制槽),认不出写「实例」;估算类发现记 inferred;口径取 checked_at,没给不编;
waitevent 的口径写明以命令所给快照为准、ts 为空;没有发现记一条「发现 = 无」,白名单没对齐时改记说明(inferred);
形状不对抛 RecordError。样例是通用假名字。
"""
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.skillrecord import findings_env  # noqa: E402
from common.skillrecord.base import INSTANCE, RecordError  # noqa: E402


def _f(dimension, metric, value, evidence="", severity=2, code="X1", sql_id=""):
    return {"dimension": dimension, "code": code, "severity": severity, "metric": metric, "value": value,
            "threshold": "阈值", "evidence": evidence, "sql_id": sql_id, "skill": "s"}


def _vac(*findings, **extra):
    return dict({"skill": findings_env.VACUUM_SKILL, "findings": list(findings)}, **extra)


def test_vacuum_names_the_table_from_the_evidence_head_and_copies_numbers():
    f = _f("Dead Tuples", "死元组比例", "41.0%", "demo_s.orders_x：死元组 4100 行，活元组 5900 行")
    it, = findings_env.convert_vacuum(_vac(f, checked_at="2026-01-02 03:04:05"))
    assert it["objects"] == ["demo_s.orders_x"] and it["value"] == "41.0%" and it["metric"] == "死元组比例"
    assert it["severity"] == 2 and it["kind"] == "measured" and it["category"] == "Dead Tuples"
    assert it["ts"] == "2026-01-02 03:04:05" and it["scope"].startswith("此刻")
    assert "demo_s.orders_x" in it["summary"] and "阈值" in it["summary"]


def test_vacuum_bloat_is_an_estimate_and_freeze_names_the_database():
    bloat = _f("Bloat (estimated)", "demo_s.items_y 估算膨胀", "63%", "真实 10 MB、估算应占 4 MB")
    freeze = _f("Freeze Age", "库 demo_db 的冻结水位", "71.5%", "冻结年龄 …")
    b, z = findings_env.convert_vacuum(_vac(bloat, freeze))
    assert b["objects"] == ["demo_s.items_y"] and b["kind"] == "inferred"
    assert z["objects"] == ["库 demo_db"] and z["kind"] == "measured"
    assert z["ts"] == "" and "检查时刻未给出" in z["scope"]                       # 没给时刻不编


def test_vacuum_blockers_are_named_from_the_evidence():
    ev = ("存在更老的事务/复制槽挡着回收：会话 777（应用 demo_app，用户 demo_user）的事务：已持续 300 秒；"
          "复制槽 slot_demo：年龄未知。受影响的表 2 张：a.t1、a.t2。要先放行回收的，由 DBA 断开该会话(写明会话号)。")
    it, = findings_env.convert_vacuum(_vac(_f("Dead Tuples", "阻塞回收的事务/复制槽数", "2", ev)))
    assert it["objects"] == ["会话 777", "复制槽 slot_demo"]


def test_vacuum_unnamed_finding_falls_back_to_the_instance():
    it, = findings_env.convert_vacuum(_vac(_f("Dead Tuples", "整体", "1", "没有点名任何对象")))
    assert it["objects"] == [INSTANCE]


def test_waitevent_findings_are_instance_level_with_the_snapshot_scope():
    f = _f("DB Time", "CPU 占 DB_TIME", "62.0%", "snapshot.snap_global_instance_time CPU/DB_TIME")
    g = _f("DB Time", "解析耗时占 DB_TIME", "21.0%", "按语句", sql_id="4242")
    a, b = findings_env.convert_waitevent({"skill": findings_env.WAITEVENT_SKILL, "findings": [f, g]})
    assert a["objects"] == [INSTANCE] and a["value"] == "62.0%" and a["ts"] == ""
    assert "以命令所给快照为准" in a["scope"]
    assert b["objects"] == ["4242"]


def test_no_findings_records_one_line_saying_so():
    it, = findings_env.convert_waitevent({"skill": findings_env.WAITEVENT_SKILL, "findings": []})
    assert it["metric"] == findings_env.NONE_METRIC and it["value"] == findings_env.NONE_VALUE
    assert it["severity"] == 0 and it["objects"] == [INSTANCE] and "没有命中" in it["summary"]


def test_whitelist_gap_is_an_inferred_note_not_a_clean_bill():
    wl = {"items": [{"script": "vacuum.demo_script", "kind": "MISSING", "detail": "", "seen_at": "t"}],
          "fix": "请中间件团队执行对齐 SQL"}
    it, = findings_env.convert_vacuum(_vac(whitelist=wl))
    assert it["kind"] == "inferred" and it["metric"] == findings_env.WHITELIST_METRIC
    assert "vacuum.demo_script（MISSING）" in it["value"] and "查不了不是没有" in it["summary"]
    items = findings_env.convert_vacuum(_vac(_f("Dead Tuples", "死元组比例", "50%", "a.b：…"), whitelist=wl))
    assert [i["metric"] for i in items] == ["死元组比例", findings_env.WHITELIST_METRIC]


@pytest.mark.parametrize("payload", [[], "x", {"skill": "s"}, {"findings": "no"}])
def test_wrong_shapes_raise(payload):
    with pytest.raises(RecordError):
        findings_env.convert_vacuum(payload)


def test_unknown_skill_raises():
    with pytest.raises(RecordError, match="不认识"):
        findings_env.convert_for("gaussdb-other", {"findings": []})
