"""兜底正文(inspect.py fallback)在已有结论时先回答告警本身:告警触发的巡检最前面一句告警核实,与回执同一措辞。
插件识别出正文被输出上限截断时改交兜底,交付的正文同样要先说告警属实与否。"""
from common.inspect import fallback, receipt


def test_alert_triggered_inspection_gets_the_verdict_first():
    state = {"alert_verdict": "metric_mismatch",
             "alert_basis": "主机 CPU 此刻 96.4%，库内 CPU 33.2%。"}
    line = fallback._verdict_line(state)
    assert line == "告警核实：%s，主机 CPU 此刻 96.4%%，库内 CPU 33.2%%。" % receipt.VERDICT_WORDS["metric_mismatch"]


def test_daily_or_unverified_alert_has_no_verdict_line():
    assert fallback._verdict_line({"alert_verdict": "n/a", "alert_basis": "x"}) == ""
    assert fallback._verdict_line({}) == ""
    assert fallback._verdict_line({"alert_verdict": "confirmed"}) == "告警核实：属实（confirmed）。"
