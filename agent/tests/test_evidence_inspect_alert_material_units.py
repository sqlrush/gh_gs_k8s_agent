"""写作素材 · 告警核实的依据不进「正文禁提」(common/evidence/inspect_writing.py,v1.7.0)。

告警触发的巡检,写作要求让正文「用库内实测和平台实测的值各一个说清告警是否属实」;告警核实记进台账的读数
(库内活跃会话、平台告警记录、平台监控曲线)判断没引用时,原来会被列进「正文禁提」,前后矛盾。
钉住:告警核实的事实(alertcheck 记的,values 带 role=alert_check)不论判断有没有引用,都不进禁提,并在素材里单列
「告警核实依据」(带编号与来源);其余没被采用的平台事实照旧禁提;诊断台账不受影响。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import renderer  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.gate import GateResult  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import Submission  # noqa: E402

ROLE = "alert_check"
CURVE = "平台监控 demo_active_session 节点 node-1 此刻 207(2030-01-03 09:55:00),期间峰值 207(2030-01-03 09:55:00),告警前基线约 41.5"
DB = "库内此刻活跃会话 203 个"
ALARM = "平台告警记录「活跃会话数过高」:首次 2030-01-03 09:45:59,最近 2030-01-03 09:55:00,仍激活"
OTHER = "主备平衡：平衡"


def _item(eid, source, summary, value, metric="phenomenon", category="inspect", objects=(), ts="2030-01-03 09:55:00"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category, "metric": metric,
                                   "value": value, "objects": list(objects), "summary": summary, "confirmed": True, "ts": ts})


def _ledger(inspect=True, tagged=True):
    tag = {"role": ROLE} if tagged else {}
    items = (
        _item("E1", "triage.lock_chain", "阻塞根会话 4321 挡住 160 个等待会话", 160, metric="root_waiters", category="lock",
              objects=("4321",)),
        _item("E2", "sql:health.conn_states", DB, {"probe": "conn_states", "value": 203, "unit": "个", **tag}),
        _item("E3", "api:api.tpops.alarm.records", ALARM, {"alarm_id": "A-1", "active": True, **tag}, metric="time"),
        _item("E4", "api:api.tpops.monitor.metrics", CURVE, {"metric": "demo_active_session", "now": 207, **tag}),
        _item("E5", "api:api.gaussdb.instance.ha_balance", OTHER, {"api": "api.gaussdb.instance.ha_balance", "count": 1}),
    )
    mark = {"session_id": "s", "window": {"begin": "2030-01-03 09:30:00", "end": "2030-01-03 10:00:00"},
            "alert_verdict": "confirmed", "alert_basis": "此刻仍越过阈值 100:" + DB} if inspect else {}
    return EvidenceLedger(ledger_id="L-a", instance_key="k", env_summary="示例实例｜主库", items=items,
                          query_text="活跃会话数过高告警", inspect=mark)


def _render(ledger):
    """只看写作素材怎么排(证据门另有单测):直接交一份已过门的提交。"""
    return renderer.render_writing_brief(ledger, Submission(_judgment(), GateResult(True), (), ledger, None))


def _judgment():
    return StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "id": "RC1", "title": "阻塞根会话 4321 挡住 160 个等待会话", "primary_object": "4321", "app_view": "请求排队",
        "db_mechanism": "持锁会话挡住后续请求", "evidence_ids": ["E1", "E3"],
        "confirm_check": {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}}]})


def _sections(text):
    head, _, rest = text.partition("### 正文禁提")
    excluded = rest.split("\n\n")[0]
    return head, excluded


def test_alert_check_facts_are_listed_for_writing_not_banned():
    text = _render(_ledger())
    head, excluded = _sections(text)
    for summary in (CURVE, DB):
        assert summary not in excluded, summary
        assert summary in head, summary
    # 出处写「中文名（接口名）」:写作要求注明出自哪个平台接口(inspect_writing.PLATFORM_LINE)
    assert "### 告警核实依据" in head and "[E4] TPOPS 查询监控指标（api.tpops.monitor.metrics）：" in head
    assert OTHER in excluded                    # 别的没采用的平台事实照旧禁提


def test_untagged_facts_and_diagnosis_ledgers_keep_the_old_rules():
    old = _render(_ledger(tagged=False))
    assert CURVE in _sections(old)[1] and "### 告警核实依据" not in old
    diag = _render(_ledger(inspect=False))
    assert "### 告警核实依据" not in diag


def test_alertcheck_marks_every_fact_it_records(monkeypatch):
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import test_inspect_alertcheck_units as ac
    from common.inspect import alert_platform, alert_probe, alertcheck
    from common.inspect.factlog import item_of
    from common.mgmt.result import MgmtResult
    alarms = MgmtResult(ac.ALARMS_API, "ok", (ac._alarm("数据库活跃会话数过高", True),))
    curve = MgmtResult(ac.METRICS_API, "ok", ac._curve([40] * 10 + [200] * 10, metric="demo_active_session"))
    monkeypatch.setattr(alert_platform, "alarms", lambda _s, start, end, **_k: alarms)
    monkeypatch.setattr(alert_platform, "metric_series", lambda _s, start, end, **_k: curve)
    got = ac._verify({"name": "数据库活跃会话数过高", "metric": "active_sessions", "value": "168", "threshold": "100"},
                     {alert_probe.CONN_STATES: [{"state": "active", "cnt": "203"}]})
    assert got.facts and all(item_of(f).value.get("role") == alertcheck.FACT_ROLE == ROLE for f in got.facts)
