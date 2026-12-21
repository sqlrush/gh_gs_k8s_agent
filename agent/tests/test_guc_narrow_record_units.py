"""缩过的参数差异怎样记账、没缩成时怎样给下一步(skillrecord/changes.py、triage/nextrec.py,v1.7.3 rc10)。

机制(通用):参数行自带 snapshots 时按行取时间口径(缩到相邻两次快照的那一段),证据层照常从摘要里读出变更区间;
没缩成时摘要末尾写原因与「可再比」的一段,record 回包给照抄即可执行的命令接着缩。参数行排在统计 / 回收之前,
record 回显只列前几条时不被每表十来个指标的统计行挤掉。名字与读数都是合成的。
"""
from common.evidence import paramchange, skillrec
from common.evidence.ledger import EvidenceItem
from common.skillrecord import changes as change_record
from common.triage import kb_requery, nextrec

ENTRY = "python3 /x/diagnose.py"
LEDGER = "/tmp/ledger-demo.json"
AVAILABLE = ("gaussdb-health", nextrec.GUC_SKILL)
WIDE = {"begin_snap": 100, "end_snap": 124, "begin_at": "2026-03-01 00:05:00", "end_at": "2026-03-02 00:05:00"}
NARROWED = {"begin_snap": 110, "end_snap": 111, "begin_at": "2026-03-01 10:05:00", "end_at": "2026-03-01 11:05:00",
            "narrowed_from": "WDR 快照 100 → 124"}
KEPT = {**WIDE, "not_narrowed": "查询次数或时长到上限", "left": "WDR 快照 106 → 112"}


def _row(snaps=None):
    row = {"param_name": "track_mode", "old_val": "top", "new_val": "all", "unit": "", "context": "user"}
    return {**row, "snapshots": snaps} if snaps else row


def _payload(*rows):
    return {"hours": 24, "config_diff_count": len(rows), "config_diffs": list(rows), "config_diff_snapshots": WIDE}


def _guc_items(payload):
    found = [it for it in change_record.convert(payload) if it["category"] == change_record.CAT_GUC]
    return [EvidenceItem.from_dict({**it, "id": "E%d" % (i + 1), "source": "record:gaussdb-changes", "kind": "measured",
                                    "confirmed": True}) for i, it in enumerate(found)]


def test_a_narrowed_row_is_recorded_with_its_own_two_snapshots_and_read_back_as_the_change_interval():
    (item,) = _guc_items(_payload(_row(NARROWED)))
    assert item.summary.startswith("WDR 快照 110 → 111（2026-03-01 10:05:00 – 2026-03-01 11:05:00）之间")
    assert item.summary.endswith("（由 WDR 快照 100 → 124 逐段比对缩小）") and item.ts == "2026-03-01 11:05:00"
    (change,) = paramchange.changes_of(item)
    assert (str(change.begin), str(change.end)) == ("2026-03-01 10:05:00", "2026-03-01 11:05:00")
    assert (change.param, change.old, change.new) == ("track_mode", "top", "all")


def test_a_row_without_its_own_snapshots_keeps_the_whole_interval():
    (item,) = _guc_items(_payload(_row()))
    (change,) = paramchange.changes_of(item)
    assert (str(change.begin), str(change.end)) == ("2026-03-01 00:05:00", "2026-03-02 00:05:00")
    assert "逐段比对" not in item.summary and "可再比" not in item.summary


def test_a_row_not_narrowed_keeps_the_whole_interval_and_names_the_part_left_to_compare():
    (item,) = _guc_items(_payload(_row(KEPT)))
    (change,) = paramchange.changes_of(item)
    assert (str(change.begin), str(change.end)) == ("2026-03-01 00:05:00", "2026-03-02 00:05:00")
    assert "（没缩到相邻两次快照：查询次数或时长到上限；可再比 WDR 快照 106 → 112）" in item.summary
    assert nextrec.narrow_pairs([item]) == [("106", "112")]


def test_record_reply_gives_a_command_to_go_on_narrowing():
    items = _guc_items(_payload(_row(KEPT)))
    got = nextrec.narrow_lines(items, ENTRY, "s1", LEDGER, available=AVAILABLE)
    assert got == [nextrec.NARROW_HINT, "%s record --session s1 --ledger %s -- gaussdb-changes --begin-snap 106 "
                                        "--end-snap 112" % (ENTRY, LEDGER)]
    assert nextrec.narrow_lines(_guc_items(_payload(_row(NARROWED))), ENTRY, "s1", LEDGER, available=AVAILABLE) == []
    assert nextrec.narrow_lines(items, ENTRY, "s1", LEDGER, available=("gaussdb-health",)) == []
    assert nextrec.narrow_lines(items, "", "s1", LEDGER, available=AVAILABLE) == []


def test_the_record_hook_appends_the_command_without_a_knowledge_base(tmp_path):
    items = _guc_items(_payload(_row(KEPT)))
    hook = kb_requery.record_hook(tmp_path / "no-kb", entry=ENTRY, ledger_path=LEDGER, session_handle="s1",
                                  available=lambda: AVAILABLE)
    ledger = type("L", (), {"items": items})()
    _, lines = hook(ledger, items)
    assert lines[-2:] == nextrec.narrow_lines(items, ENTRY, "s1", LEDGER, available=AVAILABLE)


def test_parameter_rows_come_before_table_statistics_within_the_record_echo():
    stats = [{"schema_name": "app", "table_name": "t%d" % i, "last_autoanalyze": "2026-03-01 09:00:00",
              "last_autovacuum": "2026-03-01 08:59:00", "n_live_tup": "1000", "n_dead_tup": "10", "reltuples": "1000",
              "relpages": "10", "curpages": "10", "total_bytes": "81920"} for i in range(10)]
    ddl = [{"schema_name": "app", "object_name": "ix_%d" % i, "mtime": "2026-03-01 09:30:00", "object_type": "index"}
           for i in range(3)]
    payload = {**_payload(_row(NARROWED)), "ddl_count": 3, "stats_count": 10, "start_time": "2026-02-20 04:00:00",
               "stats_reset": "2026-02-20 04:00:03", "ddl_items": ddl, "stats_items": stats,
               "skipped_items": ["新建索引的扫描次数没取到"]}
    items = change_record.convert(payload)
    rank = next(i for i, it in enumerate(items) if it["category"] == change_record.CAT_GUC)
    assert rank < skillrec.MAX_ECHO, "record 回显只列前 MAX_ECHO 条(没点名维度时照台账原序)"
    assert any(it["category"] == change_record.CAT_STATS for it in items[rank + 1:])
