"""写作素材 · 换计划且统计滞后时的复发风险(common/evidence/inspect_writing.py,v1.7.0)。

真模型里(告警已恢复的 CPU 冲高):模型自己写了判断(潜在根因:语句换计划、所读表统计滞后),没照抄预填块里带
「不重新收集统计的话，它下次执行仍会按同样的估算选计划」的 missing,写作素材里就没有这句,正文漏了「会再犯」。钉住:
  1. 提交的根因(潜在或确证)对应「换计划 + 所读表统计滞后 / 估算严重偏差」(由台账里的换计划实测认出:引了它、
     主对象是那条语句,或引了它所读表的滞后统计)或统计失真候选(按 candidate_id)时,写作要求固定带上这句并要求写进正文;
  2. 照抄预填块(missing 已带这句)时不再重复;
  3. 统计不滞后又没有估算偏差、根因与此无关、诊断台账、非根因结论都不带。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import inspect_writing, renderer  # noqa: E402
from common.evidence.gate import GateResult  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import Submission  # noqa: E402
from common.triage import potential, stats_skew, window_sql  # noqa: E402

SID = "2718406935"
TS = "2026-12-13 10:43:49"
SHIFT = ("所问时段 09:40–10:43 里活跃会话涨得最多的语句 %s：按小时的执行历史（statement_history）：2026-12-13 09:00 那一小时起"
         "执行计划变了（首个算子 Hash Join → Nested Loop），时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 "
         "175550.0 ms 的 6.5 倍" % SID)
STALE = ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-12 08:50:49（自动收集），早于它换计划的 2026-12-13 09:00 那一小时；"
         "统计行数（reltuples）300000000，实时行数（n_live_tup）329000000" % SID)
FRESH = ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-13 07:36:21（自动收集）；统计行数（reltuples）329000000，"
         "实时行数（n_live_tup）329000000" % SID)
LOCK = "阻塞根会话 4321 挡住 160 个等待会话"
OWN_MISSING = "重新收集统计能否把计划拉回 Hash Join 尚未实测验证；09:00 前后是否有参数改动无法取到，待人工核对"   # 模型自己的话
LINE = inspect_writing.RECUR_LINE % potential.RECUR


def _item(eid, source, summary, metric, value=None, baseline=None, objects=(), category="sql"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "value": value, "baseline": baseline, "objects": list(objects),
                                   "summary": summary, "confirmed": True, "ts": TS})


SHIFT_ITEM = _item("E5", window_sql.SOURCE, SHIFT, window_sql.METRIC, 1134960.0, 175550.0,
                   (SID, "acct.t_txn", "acct.t_chan_txn"))
STALE_ITEM = _item("E6", window_sql.SOURCE, STALE, window_sql.STATS_STALE_METRIC, 329000000.0, 300000000.0, ("acct.t_txn",))
FRESH_ITEM = _item("E6", window_sql.SOURCE, FRESH, window_sql.STATS_METRIC, 329000000.0, 329000000.0, ("acct.t_txn",))
LOCK_ITEM = _item("E8", "triage.lock_chain", LOCK, "root_waiters", 160, objects=("4321",), category="lock")
# 日检(L0)里拐点定位记的换计划实测:取不到表统计,摘要里带新计划的估算偏差
L0_SHIFT = _item("E23", window_sql.HISTORY_SOURCE, SHIFT + window_sql.MISEST_CLAUSE % ("t_txn", 1, 725000), "change",
                 {"sql_id": SID, "objects": [SID, "t_txn", "t_chan_txn"]}, objects=(SID, "t_txn", "t_chan_txn"),
                 category="inspect")


def _ledger(*items, inspect=True):
    return EvidenceLedger(ledger_id="L-r", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="",
                          inspect={"session_id": "s", "window": {}, "alert_verdict": "n/a"} if inspect else {})


def _judgment(ids, missing=OWN_MISSING, primary=SID, status="potential", candidate_id=""):
    root = {"id": "RC1", "title": "语句 %s 换了执行计划，acct.t_txn 统计信息滞后" % SID, "primary_object": primary,
            "evidence_ids": list(ids), "missing": missing, "candidate_id": candidate_id}
    return StructuredJudgment.from_dict({"status": status, "actions": [], "root_causes": [root]})


def _render(ledger, judgment):
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def test_a_self_written_root_still_gets_the_recurrence_line():
    """模型自己写的判断(missing 是它自己的话):素材的写作要求里仍带这句,并要求写进正文;全文只出现一次。"""
    text = _render(_ledger(SHIFT_ITEM, STALE_ITEM), _judgment(["E5", "E6"]))
    assert LINE in text and "正文" in LINE
    assert text.count(potential.RECUR) == 1


def test_a_copied_prefill_does_not_repeat_it():
    """照抄预填块:missing 已带这句(写作素材「还差」那段会出),写作要求不再重复。"""
    text = _render(_ledger(SHIFT_ITEM, STALE_ITEM), _judgment(["E5", "E6"], missing=potential.STALE_MISSING % "acct.t_txn"))
    assert LINE not in text and text.count(potential.RECUR) == 1


def test_the_onset_shift_with_a_misestimate_counts():
    """日检(L0):拐点定位记的换计划实测带估算偏差、没有表统计,同样带上。"""
    assert inspect_writing.recur_line(_ledger(L0_SHIFT), _judgment(["E23"])) == LINE


def test_a_root_on_the_stale_table_is_matched_too():
    """根因主对象写成那张表、只引了它的滞后统计:按所读表认出是同一件事。"""
    assert inspect_writing.recur_line(_ledger(SHIFT_ITEM, STALE_ITEM), _judgment(["E6"], primary="acct.t_txn")) == LINE


def test_a_stats_skew_candidate_counts_by_candidate_id():
    skew = _item("E9", stats_skew.SOURCE, "长语句读的表 acct.t_txn 统计信息严重失真", "stats_skew", objects=("acct.t_txn",))
    judgment = _judgment(["E9"], primary="acct.t_txn", status="confirmed", candidate_id="E9", missing="")
    assert inspect_writing.recur_line(_ledger(skew), judgment) == LINE


def test_no_line_without_stale_stats_or_misestimate_or_for_other_roots():
    assert inspect_writing.recur_line(_ledger(SHIFT_ITEM, FRESH_ITEM), _judgment(["E5", "E6"])) == ""
    assert inspect_writing.recur_line(_ledger(SHIFT_ITEM, STALE_ITEM, LOCK_ITEM),
                                      _judgment(["E8"], primary="4321")) == ""


def test_diagnosis_ledgers_and_non_root_conclusions_are_unchanged():
    assert LINE not in _render(_ledger(SHIFT_ITEM, STALE_ITEM, inspect=False), _judgment(["E5", "E6"]))
    healthy = StructuredJudgment.from_dict({"status": "healthy"})
    assert inspect_writing.recur_line(_ledger(SHIFT_ITEM, STALE_ITEM), healthy) == ""
