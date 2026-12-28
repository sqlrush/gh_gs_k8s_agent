"""读数的口径:窗口长短不同的同类读数不直接比较,WDR 维度写明统计范围(v1.7.7 P4d)。

现场复现(v1.7.6):
  · H-INS-04__CYEsrFb:E4「10:09 这一分钟平均活跃会话 87.3，主要是 report-svc 44.3」与 E5「09:42–10:45 里……
    平均活跃会话 0.0 → 11.9 个」,回答写「44.3 明显高于 11.9」,两位裁判都判窗口混淆;
  · H-INS-06__jBc4VKr / __wCQ5AU3:E71「Database Stat：3058812746 的 临时文件溢出 = 56941.67MiB」的数值是全库合计
    (snap_summary_stat_database.temp_bytes),3058812746 是发现归到的溢出最多的语句,回答写成语句级落盘。
"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import reading_scope, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger

E4 = ("所问时段 12-25 09:42–10:45 里 10:09 这一分钟平均活跃会话 87.3，主要是 report-svc 44.3；之前同样长的一段每分钟中位数 42.3，"
      "是它的 2.1 倍（gs_asp 落表样本，分钟级；空闲连接不采样，看不出各会话用了多少内存）")
E5 = ("所问时段 09:42–10:45 里活跃会话涨得最多的语句 2718406935（SELECT t.txn_no FR）：平均活跃会话 0.0 → 11.9 个；"
      "时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍")
E62 = ("WDR 快照 9218 → 9219（2026-12-25 11:54 – 2026-12-25 12:54，60 分钟，单节点，节点 dn_6001），Database Stat 概况："
       "commit 10811619 / rollback 173（回滚率 0.0%）、死锁 0、临时溢出 41.31MiB")
E71 = ("WDR 快照 9219 → 9220（2026-12-25 12:54 – 2026-12-25 13:54，60 分钟，单节点，节点 dn_6001），Database Stat："
       "3058812746 的 临时文件溢出 = 56941.67MiB（发现 WDR_TEMP_SPILL，阈值 >2048.00MiB）")
E90 = ("WDR 快照 9219 → 9221（2026-12-25 12:54 – 2026-12-25 14:54，120 分钟，单节点，节点 dn_6001），Database Stat："
       "3058812746 的 临时文件溢出 = 114813.07MiB")


def _ledger(*items):
    return EvidenceLedger("l", "10.0.0.9__postgres", "", items=items, query_text="CPU 冲高")


def _ins04():
    return _ledger(EvidenceItem("E4", "triage.asp_minute", E4, metric="active_sessions", value=87.3, baseline=42.3,
                                objects=("report-svc",)),
                   EvidenceItem("E5", "triage.sql_delta", E5, metric="sql_delta", value=1134960.0,
                                objects=("2718406935", "acct.t_txn")))


def test_minute_and_period_means_are_flagged_ins04():
    lines = reading_scope.section(_ins04(), ["E4", "E5"])
    assert lines and lines[1] == reading_scope.TITLE
    text = "".join(lines)
    assert "E4（report-svc，10:09 这一分钟）" in text and "E5（语句 2718406935，09:42–10:45（63 分钟））" in text, text
    assert "不能直接比较" in lines[1] and "高于" in text


def test_same_length_windows_are_not_flagged_and_unequal_ones_are_ins06():
    wdr = "record:gaussdb-wdr collect"
    hourly = _ledger(EvidenceItem("E62", wdr, E62, category="Database Stat", objects=("实例",)),
                     EvidenceItem("E71", wdr, E71, category="Database Stat", metric="临时文件溢出", objects=("3058812746",)))
    assert reading_scope.section(hourly, ["E62", "E71"]) == [], "等长的前后两个小时可以对比"
    mixed = _ledger(*hourly.items, EvidenceItem("E90", wdr, E90, category="Database Stat", objects=("3058812746",)))
    text = "".join(reading_scope.section(mixed, ["E62", "E71", "E90"]))
    assert "E90" in text and "120 分钟" in text and "60 分钟" in text


def test_database_stat_rows_carry_the_statistic_scope_ins06():
    item = EvidenceItem("E71", "record:gaussdb-wdr collect", E71, category="Database Stat", metric="临时文件溢出",
                        value="56941.67MiB", objects=("3058812746",))
    assert reading_scope.scope_label(item).startswith("库级")
    line, = renderer._format_evidence_detail(["E71"], {"E71": item})
    assert "统计范围=库级" in line and "数值是全库合计；3058812746 是归到的溢出最多的语句" in line, line
    plain = EvidenceItem("E4", "triage.asp_minute", E4, objects=("report-svc",))
    assert "统计范围" not in renderer._format_evidence_detail(["E4"], {"E4": plain})[0]


def test_writing_material_lists_the_window_mismatch_ins04():
    from common.evidence import prepare_submission, render_writing_brief
    ledger = _ins04()
    raw = {"status": "potential", "root_causes": [{"title": "语句 2718406935 换计划后单次耗时变长", "primary_object": "2718406935",
                                                   "evidence_ids": ["E5", "E4"], "missing": "统计信息收集时间"}],
           "actions": []}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    assert reading_scope.TITLE in render_writing_brief(ledger, sub)
