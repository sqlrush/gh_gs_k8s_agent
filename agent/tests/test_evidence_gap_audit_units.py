"""缺口与台账交叉核对:台账已有实测的来源 / 对象不再写成缺口(v1.7.7 P4a)。

现场复现(v1.7.6 第 12、13 轮判票「已取得的数据写成缺口」13 票):
  · H-INS-07:平台记录(E6、E7,api:)已取到,缺口仍写「平台侧的记录」;
  · H-WLC-06-loop__aAEUceh / __X4twmm8:E17「失效索引 0」已取到,缺口仍写「索引有效性（indisvalid）」,
    外键列序核对行自带的「可用性未核实」也照样进素材,回答四次写成未核实;
  · H-WL-03-L0__VhzEFy4:登录档案已记「库级配置 idle_in_transaction_session_timeout = 0 秒（关闭）」,
    缺口写「库级与会话级的 idle_in_transaction_session_timeout 取值也尚未核实」;
    16:06:51、16:07:51、16:08:21 三个时点已有采样,缺口写「单次采样无法证实连接净增量」。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import gap_audit, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment

ORDER_ROW = "条目 #8021列序核对：t_order.fk_ord_c01 (cust_id) 引用 acct.t_customer，ix_ord_cust_time 前导匹配，可用性未核实（按同名表比较，子表模式待核实）"
INVALID_ZERO = "Schema / Objects 概况：窗口内未使用的索引 0、失效索引 0、统计不足以支撑估算的表 0（观测窗口 自 2026-12-25 01:19:02 起 0.0 天）"
IDLE_TIMEOUT = ("库级配置 idle_in_transaction_session_timeout = 0 秒（关闭）；会话、用户级可另行覆盖")


def _item(eid, source, summary, *, metric="phenomenon", objects=(), value=None, ts="2026-12-25 16:07:51", category="x"):
    return EvidenceItem(eid, source, summary, category=category, metric=metric, objects=objects, value=value, ts=ts)


def _wlc06():
    return EvidenceLedger("l", "10.0.0.9__postgres", "openGauss 5.0.3", query_text="删 acct.t_customer 很慢", items=(
        _item("E1", "triage.sample", "本次前台采样：活跃会话 0 个，等锁会话 0 个", ts="2026-12-25 01:18:40"),
        _item("E7", "record:gaussdb-whitelist run", ORDER_ROW, metric="外键列序对照", objects=("t_order", "fk_ord_c01")),
        _item("E17", "record:gaussdb-health", INVALID_ZERO, metric="Schema / Objects 概况", ts="2026-12-25 01:21:14"),
    ))


def _wl03():
    return EvidenceLedger("l", "10.0.0.9__coredb", "GaussDB 505.2.1", query_text="order-svc 连接越来越多", items=(
        _item("E3", "env.profile", IDLE_TIMEOUT, metric="idle_in_transaction_session_timeout_seconds", value=0,
              objects=("idle_in_transaction_session_timeout",), category="configuration", ts="2026-12-25 16:06:51"),
        _item("E5", "triage.sample", "事务中空闲 91 个", value=91, ts="2026-12-25 16:06:51"),
        _item("E13", "record:gaussdb-health", "Connections 概况：共 502：active 29、idle 380、IIT 93", value=93),
        _item("E16", "record:gaussdb-whitelist run", "order-svc UPDATE trade.t_order sessions = 82", value=82,
              ts="2026-12-25 16:08:21"),
    ))


def _ins07():
    return EvidenceLedger("l", "10.0.0.9__postgres", "", query_text="TPS 骤降", items=(
        _item("E6", "api:api.gaussdb.instance.list", "gauss-713c_gaussdbv5dn2_0 角色 standby 状态 ABNORMAL"),
        _item("E25", "sql:health.active_waits", "活跃会话 208 中 180 条卡在 COMMIT", value=180),
    ))


def _potential(missing):
    return StructuredJudgment.from_dict({"status": "potential", "root_causes": [{
        "id": "RC1", "title": "外键列缺索引", "primary_object": "acct.t_customer", "evidence_ids": ["E7"],
        "missing": missing}], "actions": []})


def test_index_validity_taken_is_dropped_from_gap_wlc06():
    missing = ("尚未核实子表模式归属、索引有效性（indisvalid）、子表实际数据量/行大小及删除语句在执行时的实际执行计划"
               "（触发器级联与否、子表扫描行数与耗时）。")
    notes = []
    got = gap_audit.apply(_potential(missing), _wlc06(), notes).root_causes[0].missing
    assert "有效性" not in got and "indisvalid" not in got, got
    assert got.startswith("尚未核实子表模式归属、子表实际数据量"), got
    assert notes and "E17" in notes[0].reason


def test_column_order_row_reports_validity_reading_in_material_wlc06():
    ledger = _wlc06()
    line, = renderer._format_evidence_detail(["E7"], ledger.by_id(), instance=ledger.instance_key)
    assert "可用性未核实" not in line and "E17" in line and "失效索引 0" in line, line
    alone = EvidenceLedger("l", ledger.instance_key, "", items=ledger.items[:2])
    line, = renderer._format_evidence_detail(["E7"], alone.by_id())
    assert "可用性未核实" in line, "没有失效索引读数时照旧"


def test_parameter_value_taken_is_rewritten_wl03():
    missing = ("同时，库级与会话级的 idle_in_transaction_session_timeout 取值也尚未核实，"
               "该参数会决定事务中空闲会话是否会被数据库主动回收。")
    j = StructuredJudgment.from_dict({"status": "inconclusive", "inconclusive": {
        "confirmed_so_far": "order-svc 有大量事务中空闲会话", "missing_evidence": missing, "next_step": "复采"}})
    got = gap_audit.apply(j, _wl03(), []).inconclusive.missing_evidence
    assert "库级取值已取得" in got and "E3" in got and "会话级" in got, got
    assert "库级与会话级的 idle_in_transaction_session_timeout 取值也尚未核实" not in got


def test_single_sample_claim_counts_the_samples_taken_wl03():
    j = _potential("单次采样无法证实连接净增量，也缺应用侧的请求日志。")
    got = gap_audit.apply(j, _wl03(), []).root_causes[0].missing
    assert "单次采样" not in got and "3 个时点" in got and "16:08:21" in got, got
    assert "应用侧的请求日志" in got


def test_platform_gap_dropped_when_platform_records_taken_ins07():
    j = _potential("还需要平台侧的记录；主机 gauss-713c_root_1 的故障时刻")
    got = gap_audit.apply(j, _ins07(), []).root_causes[0].missing
    assert "平台侧" not in got and "故障时刻" in got, got
    kept = gap_audit.apply(j, EvidenceLedger("l", "k", "", items=_ins07().items[1:]), []).root_causes[0].missing
    assert "平台侧" in kept, "台账里没有平台记录时缺口照旧"


def test_untouched_when_nothing_matches():
    j = _potential("清理作业删除 acct.t_customer 时的实际执行计划与耗时读数")
    notes = []
    assert gap_audit.apply(j, _wlc06(), notes) is j and not notes


def test_prepare_submission_applies_the_audit_with_a_correction():
    from common.evidence import prepare_submission
    missing = "尚未核实子表模式归属、索引有效性（indisvalid）、删除语句的实际执行计划。"
    raw = {"status": "potential", "root_causes": [{"title": "t_order 外键列 cust_id 的索引覆盖待核", "primary_object": "t_order",
                                                   "evidence_ids": ["E7"], "missing": missing}], "actions": []}
    sub = prepare_submission(_wlc06(), raw)
    assert sub.result.ok, sub.result.violations
    assert sub.judgment.root_causes[0].missing == "尚未核实子表模式归属、删除语句的实际执行计划。"
    assert any(c.field == "root_causes[0].missing" and "E17" in c.evidence_ids for c in sub.corrections)
