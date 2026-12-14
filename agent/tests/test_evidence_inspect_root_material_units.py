"""写作素材 · 换计划根因的应用与统计滞后说法、备份策略是谁改的(common/evidence/inspect_writing.py,v1.7.0)。

真模型里素材都有、正文漏了:换计划的根因没写这条语句涉及哪个应用 / 账号;把「统计信息已滞后」改写成「最近一次收集
早于换计划」,丢了「滞后」;告警口径对不上、归因到备份时没写备份策略是谁、什么时候改的。钉住(都在过证据门之后、
只对巡检台账加写作要求,值都从台账取):
  1. 根因是换计划的语句、台账里有它的应用 / 账号(拐点定位按语句号取的执行用户,或所问时段活跃会话里点名的应用)时,
     写作要求写明要写出它们(照实测原意:执行用户是这条语句的;活跃会话的应用是同时段的);所读表统计滞后时要求原样写出
     「<表> 统计信息已滞后」,只有估算偏差时写「疑似统计信息滞后」;照抄预填与否都带(不随复发风险那行省掉);
  2. 告警口径对不上(metric_mismatch)、归因到备份、归因记录带「备份策略最近一次修改」时,写作要求照抄操作时间、操作人、操作名;
  3. 别的根因、没有应用 / 账号也没有统计实测、归因到别的任务、没有修改记录、告警口径一致时都不加。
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
from common.inspect import load_attribution  # noqa: E402
from common.triage import potential, window_sql, winprobe  # noqa: E402

SID = "2718406935"
TS = "2026-12-13 10:43:49"
SHIFT = ("所问时段 09:40–10:43 里活跃会话涨得最多的语句 %s：2026-12-13 09:00 那一小时起执行计划变了（首个算子 Hash Join → "
         "Nested Loop），时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍" % SID)
STALE = ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-12 08:50:49（自动收集），早于它换计划的 2026-12-13 09:00 那一小时；"
         "统计行数（reltuples）300000000，实时行数（n_live_tup）329000000" % SID)
ACTIVE = ("所问时段 12-13 09:45–10:48 里 10:12 这一分钟平均活跃会话 87.3，主要是 report-svc 44.3；之前同样长的一段每分钟中位数 "
          "42.3，是它的 2.1 倍（gs_asp 落表样本，分钟级；空闲连接不采样，看不出各会话用了多少内存）")
CHANGE = "2026-12-11 16:13:40 操作人 ops_admin 执行「setBackupPolicy」，结果 normal"
GAP = ("主机 CPU 自 09:31 起突增，比库内口径高出约 62 个百分点：平台sys001_cpu_usage由告警前约 36.1% 升到 96.2%（2026-12-13 "
       "09:51:10），库内 CPU 此刻 33.7%；与自动备份（backup_id b-1，2026-12-13 09:31:12 开始，仍在运行）同时开始（相差 8 秒，"
       "容差 120 秒）；按自动备份策略，全量备份窗口为 09:31-10:31（平台显示钟点）")


def _item(eid, source, summary, metric, value=None, baseline=None, objects=(), category="sql"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "value": value, "baseline": baseline, "objects": list(objects),
                                   "summary": summary, "confirmed": True, "ts": TS})


SHIFT_ITEM = _item("E5", window_sql.SOURCE, SHIFT, window_sql.METRIC, 1134960.0, 175550.0,
                   (SID, "acct.t_txn", "acct.t_chan_txn"))
STALE_ITEM = _item("E6", window_sql.SOURCE, STALE, window_sql.STATS_STALE_METRIC, 329000000.0, 300000000.0, ("acct.t_txn",))
ACTIVE_ITEM = _item("E4", winprobe.TASK_ACTIVE, ACTIVE, winprobe.METRIC_ACTIVE_PEAK, 87.3, 42.3, ("report-svc",), "load")
L0_SHIFT = _item("E23", window_sql.HISTORY_SOURCE, SHIFT + window_sql.MISEST_CLAUSE % ("t_txn", 1, 725000), "change",
                 {"sql_id": SID, "objects": [SID, "t_txn", "t_chan_txn"]}, objects=(SID, "t_txn", "t_chan_txn"),
                 category="inspect")
USER_ITEM = _item("E24", window_sql.USER_SOURCE, "语句 %s 的执行用户 rpt_user" % SID, "scope",
                  {"sql_id": SID, "user_name": "rpt_user", "objects": [SID, "rpt_user"]}, objects=(SID, "rpt_user"),
                  category="inspect")
LOCK_ITEM = _item("E8", "triage.lock_chain", "阻塞根会话 4321 挡住 160 个等待会话", "root_waiters", 160,
                  objects=("4321",), category="lock")


def _attribution(kind="backup", change=CHANGE):
    tail = "；备份策略最近一次修改：%s（平台操作日志）" % change if change else ""
    event = {"kind": kind, "ident": "b-1", "label": "自动备份", "start": "2026-12-13 09:31:12", "end": ""}
    return _item("E17", load_attribution.SOURCE, GAP + tail, "cause",
                 {"metric": load_attribution.METRIC, "event": event, "objects": ["b-1", "自动备份"]},
                 objects=("b-1", "自动备份"), category="inspect")


def _ledger(*items, verdict="n/a", inspect=True):
    return EvidenceLedger(ledger_id="L-a", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="",
                          inspect={"session_id": "s", "window": {}, "alert_verdict": verdict} if inspect else {})


def _judgment(ids, primary=SID, missing="重新收集统计后计划能否恢复尚未实测", status="potential"):
    root = {"id": "RC1", "title": "语句 %s 换了执行计划" % SID, "primary_object": primary, "evidence_ids": list(ids),
            "missing": missing}
    return StructuredJudgment.from_dict({"status": status, "actions": [], "root_causes": [root]})


def _render(ledger, judgment):
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def test_a_shift_root_names_the_app_and_says_the_stats_lag():
    """所问时段活跃会话点名了应用、所读表统计滞后:要求写出应用(照实测:同时段活跃会话主要是它)与「统计信息已滞后」。"""
    line = inspect_writing.plan_root_line(_ledger(SHIFT_ITEM, STALE_ITEM, ACTIVE_ITEM), _judgment(["E5", "E6", "E4"]))
    assert "report-svc" in line and "[E4]" in line and "所问时段活跃会话主要是 report-svc" in line
    assert "「acct.t_txn 统计信息已滞后」" in line


def test_the_l0_root_names_the_statement_user_and_a_suspected_lag():
    """日检(L0):执行用户是按语句号取的,写成这条语句的执行用户;只有估算偏差,写「疑似统计信息滞后」。"""
    line = inspect_writing.plan_root_line(_ledger(L0_SHIFT, USER_ITEM), _judgment(["E23", "E24"]))
    assert "语句 %s 的执行用户 rpt_user" % SID in line and "[E24]" in line
    assert "「t_txn 疑似统计信息滞后」" in line and "已滞后" not in line


def test_the_line_stays_when_the_prefill_was_copied():
    """照抄预填(missing 已带复发风险那句):复发风险那行省掉,这一行照样在。"""
    ledger = _ledger(SHIFT_ITEM, STALE_ITEM, ACTIVE_ITEM)
    text = _render(ledger, _judgment(["E5", "E6", "E4"], missing=potential.STALE_MISSING % "acct.t_txn"))
    assert inspect_writing.plan_root_line(ledger, _judgment(["E5"])) in text
    assert inspect_writing.RECUR_LINE % potential.RECUR not in text


def test_no_plan_root_line_for_other_roots_or_without_anything_to_name():
    assert inspect_writing.plan_root_line(_ledger(SHIFT_ITEM, STALE_ITEM, ACTIVE_ITEM, LOCK_ITEM),
                                          _judgment(["E8"], primary="4321")) == ""
    assert inspect_writing.plan_root_line(_ledger(SHIFT_ITEM), _judgment(["E5"])) == ""     # 没有应用、也没有统计实测
    assert inspect_writing.plan_root_line(_ledger(SHIFT_ITEM, STALE_ITEM, ACTIVE_ITEM),
                                          StructuredJudgment.from_dict({"status": "healthy"})) == ""


def test_a_backup_attribution_names_who_changed_the_policy_and_when():
    ledger = _ledger(_attribution(), verdict=load_attribution.MISMATCH)
    line = inspect_writing.backup_change_line(ledger)
    assert CHANGE in line and "[E17]" in line
    assert line in _render(ledger, _judgment(["E17"], primary="b-1", status="confirmed"))


def test_no_backup_line_without_a_mismatch_a_backup_or_a_change_record():
    assert inspect_writing.backup_change_line(_ledger(_attribution(), verdict="confirmed")) == ""
    assert inspect_writing.backup_change_line(_ledger(_attribution(kind="task"), verdict=load_attribution.MISMATCH)) == ""
    assert inspect_writing.backup_change_line(_ledger(_attribution(change=""), verdict=load_attribution.MISMATCH)) == ""


def test_diagnosis_ledgers_are_unchanged():
    text = _render(_ledger(SHIFT_ITEM, STALE_ITEM, ACTIVE_ITEM, _attribution(), verdict=load_attribution.MISMATCH,
                           inspect=False), _judgment(["E5", "E6", "E4"]))
    assert "正文要原样写出" not in text and "正文要写明备份策略是谁" not in text
