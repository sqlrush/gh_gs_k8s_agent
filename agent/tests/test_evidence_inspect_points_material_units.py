"""写作素材 · 回答反复漏写的要点(common/evidence/inspect_writing.py,v1.7.0)。

真模型里素材都有、正文总漏;过证据门之后、只对巡检台账确定地加写作要求,值都从台账取。钉住:
  1. 换计划根因:执行历史里此前连续几天每天同一小时都执行时,要求写出执行次数没变(时段内次数落在此前逐日范围内才说)
     与「同一时段有复发风险」(所读表统计滞后或估算偏差时才说);
  2. 体检读数:台账里有健康检查实测时,要求单独陈述、不自己把它们和根因说成一致;
  3. 归因到备份且有改备份策略的记录:处置写成先向操作人核实、再改回原窗口(改策略前最后一次自动备份的开始时刻)或限速,
     今天这次备份会自行结束(改策略后同窗口上一次的用时)、不必中途取消;原窗口取不到时照实说;
  4. 备份失败且失败原因指向归档、又有归档落后的发现:处置顺序固定为先恢复归档、再补做一次全量备份、再复核可恢复时间段;
  5. 根因引了语句增量实测、单次变慢而调用次数没变:要求写出调用次数没变;
  别的情形都不加。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import inspect_writing  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.inspect import load_attribution  # noqa: E402
from common.triage import window_sql  # noqa: E402

SID = "2718406935"
TS = "2026-12-13 10:43:49"
SHIFT = ("所问时段 09:40–10:43 里活跃会话涨得最多的语句 %s：2026-12-13 09:00 那一小时起执行计划变了，时段内单次平均 1134960.0 ms，"
         "是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍" % SID)
DAILY = "；执行次数没变：此前 6 天每天 10:00 那一小时都执行、每天 40 次，时段内 40 次"
STALE = ("语句 %s 读的表 acct.t_txn：最近一次收集统计 2026-12-12 08:50:49（自动收集），早于它换计划的 2026-12-13 09:00 那一小时；"
         "统计行数（reltuples）300000000，实时行数（n_live_tup）329000000" % SID)
CHANGE = "2026-12-11 16:13:40 操作人 ops_admin 执行「setBackupPolicy」，结果 normal"
GAP = ("主机 CPU 自 09:31 起突增，比库内口径高出约 62 个百分点；与自动备份（backup_id b-now，2026-12-13 09:31:12 开始，仍在运行）"
       "同时开始（相差 8 秒，容差 120 秒）；按自动备份策略，全量备份窗口为 09:31-10:31（平台显示钟点）")
LAG = ("此刻（检查于 2026-12-13 03:59:38），Checkpoint / WAL / Archiving：dn_6001 的 归档落后量 = 173.7G（发现 ARCHIVE_LAG，"
       "阈值 >10.0G）")
DELTA = ("语句 3058812746：故障窗口与基线的累计耗时 6519624.1 / 1925287.9 ms，调用 50399 / 50401 次，单次 129.4 ms / 38.2 ms；"
         "累计增加 4594336.3 ms，占榜内正增量 91.0%")


def _item(eid, source, summary, metric="m", value=None, baseline=None, objects=(), category="sql"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "value": value, "baseline": baseline, "objects": list(objects),
                                   "summary": summary, "confirmed": True, "ts": TS})


def _shift(daily=DAILY):
    return _item("E5", window_sql.SOURCE, SHIFT + daily, window_sql.METRIC, 1134960.0, 175550.0,
                 (SID, "acct.t_txn", "acct.t_chan_txn"))


STALE_ITEM = _item("E6", window_sql.SOURCE, STALE, window_sql.STATS_STALE_METRIC, 329000000.0, 300000000.0, ("acct.t_txn",))


def _ledger(*items, verdict="n/a"):
    return EvidenceLedger(ledger_id="L-p", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="",
                          inspect={"session_id": "s", "window": {}, "alert_verdict": verdict})


def _judgment(ids, primary=SID, status="potential"):
    root = {"id": "RC1", "title": "根因", "primary_object": primary, "evidence_ids": list(ids), "missing": "待核对"}
    return StructuredJudgment.from_dict({"status": status, "actions": [], "root_causes": [root]})


def _lines(ledger, judgment):
    return "\n".join(inspect_writing.instructions(ledger, judgment))


# ---------------------------------------------------------------- 1 换计划:执行次数没变、明天同一时间

def test_a_shift_root_asks_for_unchanged_runs_and_tomorrow():
    line = inspect_writing.plan_root_line(_ledger(_shift(), STALE_ITEM), _judgment(["E5", "E6"]))
    assert "写明执行次数没变（[E5] 执行历史：此前 6 天每天 10:00 那一小时每天 40 次，时段内 40 次）" in line
    assert "10:00" in line and "同一时段有复发风险" in line and "还会再犯" not in line


def test_no_runs_or_tomorrow_claim_without_the_daily_history():
    line = inspect_writing.plan_root_line(_ledger(_shift(""), STALE_ITEM), _judgment(["E5", "E6"]))
    assert "执行次数没变" not in line and "明天" not in line and "统计信息已滞后" in line


def test_more_runs_today_only_keeps_tomorrow():
    more = "；此前 6 天每天 10:00 那一小时都执行、每天 40 次，时段内 80 次"
    line = inspect_writing.plan_root_line(_ledger(_shift(more), STALE_ITEM), _judgment(["E5", "E6"]))
    assert "执行次数没变" not in line and "同一时段有复发风险" in line


# ---------------------------------------------------------------- 2 体检读数单独陈述

def test_health_readings_are_stated_on_their_own():
    health = _item("E28", "record:gaussdb-health", "此刻，慢 SQL：Top1 平均 2514944ms", category="health")
    assert inspect_writing.HEALTH_LINE in _lines(_ledger(_shift(), health), _judgment(["E5"]))
    assert inspect_writing.HEALTH_LINE not in _lines(_ledger(_shift()), _judgment(["E5"]))


# ---------------------------------------------------------------- 3 备份窗口被改

def _attribution(change=CHANGE):
    tail = "；备份策略最近一次修改：%s（平台操作日志）" % change if change else ""
    event = {"kind": "backup", "ident": "b-now", "label": "自动备份", "start": "2026-12-13 09:31:12", "end": ""}
    return _item("E17", load_attribution.SOURCE, GAP + tail, "cause",
                 {"metric": load_attribution.METRIC, "event": event}, objects=("b-now", "自动备份"), category="inspect")


def _backups(*rows):
    return _item("E4", "api:api.gaussdb.backup.list", "时间窗内本实例的备份 %d 次" % len(rows), "change",
                 {"api": "api.gaussdb.backup.list", "rows": list(rows)}, category="platform")


def _row(status, begin, end=None, duration=None, detail=""):
    return {"backup_id": "b-" + begin[8:10], "type": "auto", "status": status, "begin_time": begin, "end_time": end,
            "duration_s": duration, "detail_message": detail}


BACKUPS = _backups(_row("BUILDING", "2026-12-13 09:31:12"),
                   _row("COMPLETED", "2026-12-12 09:31:30", "2026-12-12 10:11:52", 2422.0, "success"),
                   _row("COMPLETED", "2026-12-11 01:36:29", "2026-12-11 01:59:59", 1410.0, "success"))


def test_the_backup_disposal_names_the_operator_the_old_window_and_lets_today_finish():
    line = inspect_writing.backup_change_line(_ledger(_attribution(), BACKUPS, verdict=load_attribution.MISMATCH))
    assert CHANGE in line
    assert "先向 ops_admin 核实为何把备份窗口改到现在的 09:31-10:31，再改回原窗口" in line
    assert "改策略前最后一次自动备份 2026-12-11 01:36:29 开始，[E4]" in line and "或开启备份限速" in line
    assert "数据库侧不需要动作" in line and "不必中途取消" in line and "40 分钟" in line
    assert "若" not in line                                                   # 不写成附条件


def test_the_old_window_is_said_to_be_unknown_when_no_backup_predates_the_change():
    later = _backups(_row("BUILDING", "2026-12-13 09:31:12"))
    line = inspect_writing.backup_change_line(_ledger(_attribution(), later, verdict=load_attribution.MISMATCH))
    assert "原窗口台账里取不到" in line and "不必中途取消" in line


# ---------------------------------------------------------------- 4 归档失败导致备份失败

def test_archive_failure_behind_failed_backups_fixes_the_order():
    failed = _backups(_row("FAILED", "2026-12-13 01:30:30", "2026-12-13 01:55:33", 1503.0, "归档日志不连续"))
    lag = _item("E23", "record:gaussdb-health", LAG, "归档落后量", "173.7G", category="health")
    line = inspect_writing.archive_order_line(_ledger(failed, lag))
    assert line.index("先恢复归档") < line.index("补做一次全量备份") < line.index("复核可恢复时间段")
    assert "[E4]" in line and "[E23]" in line and "必要时" not in line and "人工" in line


def test_no_archive_order_without_an_archive_reason_or_an_archive_finding():
    other = _backups(_row("FAILED", "2026-12-13 01:30:30", "2026-12-13 01:55:33", 1503.0, "磁盘空间不足"))
    lag = _item("E23", "record:gaussdb-health", LAG, "归档落后量", "173.7G", category="health")
    assert inspect_writing.archive_order_line(_ledger(other, lag)) == ""
    archive = _backups(_row("FAILED", "2026-12-13 01:30:30", "2026-12-13 01:55:33", 1503.0, "归档日志不连续"))
    assert inspect_writing.archive_order_line(_ledger(archive)) == ""


# ---------------------------------------------------------------- 5 单次变慢、调用次数没变

def test_a_slower_statement_with_the_same_calls_says_so():
    delta = _item("E3", "triage.sql_delta", DELTA, "sql_delta_ms", objects=("3058812746",))
    line = inspect_writing.calls_line(_ledger(delta), _judgment(["E13", "E3"], primary="3058812746"))
    assert "语句 3058812746" in line and "调用次数没变（[E3] 调用 50399 / 50401 次）" in line


def test_no_calls_line_when_calls_moved_or_the_root_does_not_cite_it():
    surge = _item("E3", "triage.sql_delta", DELTA.replace("调用 50399 / 50401 次", "调用 99000 / 50401 次"),
                  "sql_delta_ms", objects=("3058812746",))
    assert inspect_writing.calls_line(_ledger(surge), _judgment(["E3"], primary="3058812746")) == ""
    same = _item("E3", "triage.sql_delta", DELTA, "sql_delta_ms", objects=("3058812746",))
    assert inspect_writing.calls_line(_ledger(same), _judgment(["E9"], primary="x")) == ""


# ---------------------------------------------------------------- 6 内存挤占的长语句:处置写成一句人话

def test_a_memory_hog_root_asks_for_the_cancel_then_disconnect_wording():
    from common.triage import running_mem
    hog = _item("E5", running_mem.SOURCE, "会话 pid=7001（report-svc，rpt_x）的语句 99001 已执行 1195 秒仍未结束，所在会话此刻"
                "占用内存 14.3 GB", running_mem.METRIC, objects=("7001", "99001"))
    line = inspect_writing.memory_hog_line(_ledger(hog), _judgment(["E5"], primary="pid=7001"))
    assert "会话 pid=7001（[E5]）" in line and "1 分钟内会话仍不退出，再由 DBA 断开该会话" in line
    assert "资源池" in line and "query_mem" not in line                         # 清单外参数不点名
    assert inspect_writing.memory_hog_line(_ledger(hog), _judgment(["E9"], primary="x")) == ""


def test_roots_named_by_their_object_are_matched_too():
    """根因不引首诊的实测、只把主对象写成那条语句 / 那张表(按 record 取证写的判断):照样认出来。"""
    delta = _item("E3", "triage.sql_delta", DELTA, "sql_delta_ms", objects=("3058812746",))
    assert "调用次数没变" in inspect_writing.calls_line(_ledger(delta), _judgment(["E77"], primary="3058812746"))
    line = inspect_writing.plan_root_line(_ledger(_shift(), STALE_ITEM), _judgment(["E101"], primary="acct.t_txn"))
    assert "统计信息已滞后" in line and "同一时段有复发风险" in line


# ---------------------------------------------------------------- 7 此刻读数

def test_the_window_end_readings_of_the_onset_are_asked_for():
    hit = _item("E20", "api:api.tpops.monitor.metrics", "平台监控拐点 2026-12-13 15:03:00:节点 n1 的sys001_cpu_usage由约 35.0% "
                "升到 93.37%(突增,峰值为基线 2.59 倍)，时段末（15:52）36.2%", "time", category="inspect")
    ledger = EvidenceLedger(ledger_id="L-n", instance_key="k", env_summary="e", items=(hit,), query_text="",
                            inspect={"session_id": "s", "window": {}, "onset": "约从 2026-12-13 15:03:00 开始，突增"})
    line = inspect_writing.now_line(ledger)
    assert "[E20] 节点 n1 的sys001_cpu_usage时段末（15:52）36.2%" in line and line in _lines(ledger, _judgment(["E20"]))
    assert inspect_writing.now_line(_ledger(hit)) == ""                       # 没有定出拐点(onset 标记)不加
