"""告警口径不一致时的库外负荷归因记录:主机 CPU(平台曲线)比库内口径高出的那一段从何时开始,与同一时段
在跑的备份 / 平台任务的起点对齐;对得上才记一条,对不上、没有备份或任务、库内自己也涨了都不记,不硬凑。"""
from types import SimpleNamespace

import pytest

from common.evidence.ledger import EvidenceLedger
from common.inspect import alert_metrics as am, factlog, load_attribution as la, platform_probe as pp
from common.inspect.alert_platform import Curve
from common.inspect.alert_probe import Probe
from common.inspect.facts import Fact

BASE_PTS = [("2026-12-12 09:%02d:00" % m, 36.0 + (m % 3) * 0.2) for m in range(2, 30)]
HIGH_PTS = [("2026-12-12 09:%02d:00" % m, 95.5 + (m % 2) * 0.7) for m in range(30, 50)]
CURVE = Curve("sys001_cpu_usage", "dn_6001", 96.2, "2026-12-12 09:49:00", 96.2, "2026-12-12 09:41:00", 36.1,
              tuple(BASE_PTS + HIGH_PTS))
DB_CPU = Probe(am.PROBE_DB_CPU, 33.2, "%", "库内 CPU(时间模型 CPU_TIME 增量占 64 核)33.2%", "health.live_counters")
BACKUP = {"backup_id": "8d1c2a60b5f94f7d", "type": "auto", "status": "BUILDING", "begin_time": "2026-12-12 09:30:12",
          "end_time": None}
TASK = {"job_id": "ff80aa01", "name": "CreateGaussDBV5AutoBackup", "status": "Running",
        "created_at": "2026-12-12 09:30:12", "ended_at": None}


def _verdict(verdict="metric_mismatch", curve=CURVE, half=DB_CPU):
    return SimpleNamespace(verdict=verdict, curve=curve, half=half)


def _probe(backups=(BACKUP,), tasks=(TASK,), policy=None, operations=None):
    def fact(name, api, rows):
        return pp.Outcome(name, api, "ok", "平台", fact=Fact(
            "api:" + api, "取到 %d 条" % len(rows), "change", values={"probe": name, "rows": list(rows)}))
    out = []
    if backups is not None:
        out.append(fact("backups", "api.gaussdb.backup.list", backups))
    if tasks is not None:
        out.append(fact("tasks", "api.gaussdb.task.list", tasks))
    if policy is not None:
        out.append(fact("backup_policy", "api.gaussdb.backup.policy", policy))
    if operations is not None:
        out.append(fact("operations", "api.tpops.audit.operations", operations))
    return pp.ProbeResult(tuple(out))


def test_aligned_backup_gives_one_attribution_record():
    got = la.attribute(_verdict(), _probe())
    assert got is not None and got.source == la.SOURCE and got.slot == "cause"
    assert got.at == "2026-12-12 09:30:00"                          # 主机与库内之差开始抬升的时刻
    for text in ("突增", "36.1%", "96.2%", "33.2%", "约 63 个百分点", "8d1c2a60b5f94f7d", "09:30:12", "仍在运行"):
        assert text in got.summary, text
    assert got.values["objects"] == ["8d1c2a60b5f94f7d", "自动备份"]
    assert got.values["gap_pct"] == 63.0 and got.values["tolerance_s"] == 120


def test_task_is_used_when_there_is_no_backup():
    got = la.attribute(_verdict(), _probe(backups=None))
    assert got is not None and "CreateGaussDBV5AutoBackup" in got.summary and got.values["objects"][0] == "ff80aa01"


@pytest.mark.parametrize("backups, tasks", [
    (({**BACKUP, "begin_time": "2026-12-12 08:30:12"},), ()),                         # 起点差一小时,对不上
    (({**BACKUP, "end_time": "2026-12-12 09:20:00", "begin_time": "2026-12-12 09:29:00"},), ()),  # 抬升前已结束
    ((), ()),                                                                           # 没有备份也没有任务
    (None, None),                                                                       # 没取到
])
def test_no_record_when_nothing_lines_up(backups, tasks):
    assert la.attribute(_verdict(), _probe(backups, tasks)) is None


def test_no_record_unless_the_mismatch_is_cpu_and_the_database_side_stayed_flat():
    assert la.attribute(_verdict("confirmed"), _probe()) is None
    risen = Probe(am.PROBE_DB_CPU, 80.0, "%", "库内 CPU 80%", "health.live_counters")
    assert la.attribute(_verdict(half=risen), _probe()) is None                         # 库内自己也涨了
    assert la.attribute(_verdict(curve=None), _probe()) is None
    io = Probe("io_rate", 33.2, "次/秒", "x", "x")
    assert la.attribute(_verdict(half=io), _probe()) is None                            # 口径不是 CPU 百分比
    flat = Curve("sys001_cpu_usage", "dn_6001", 40.0, "2026-12-12 09:49:00", 41.0, "2026-12-12 09:41:00", 36.1,
                 tuple(BASE_PTS))
    assert la.attribute(_verdict(curve=flat), _probe()) is None                          # 主机也没明显抬升


def test_tolerance_follows_the_platform_sampling_interval():
    coarse = [("2026-12-12 0%d:%02d:00" % (h, m), v) for h, m, v in
              [(8, 40, 36.0), (8, 45, 36.2), (8, 50, 35.9), (8, 55, 36.1), (9, 0, 36.0), (9, 5, 36.3), (9, 10, 36.0),
               (9, 15, 36.1), (9, 20, 36.2), (9, 25, 36.0), (9, 35, 95.8), (9, 40, 96.0), (9, 45, 96.2)]]
    curve = Curve("sys001_cpu_usage", "dn_6001", 96.2, "2026-12-12 09:45:00", 96.2, "2026-12-12 09:45:00", 36.1,
                  tuple(coarse))
    got = la.attribute(_verdict(curve=curve), _probe())
    assert got is not None and got.values["tolerance_s"] == 600                          # 5 分钟一个点:两个周期


def test_ledger_item_carries_the_event_as_object():
    fact = la.attribute(_verdict(), _probe())
    item = factlog.item_of(fact)
    assert "8d1c2a60b5f94f7d" in item.objects and item.kind == "measured" and item.confirmed
    ledger, ids = factlog.record(EvidenceLedger(ledger_id="L", instance_key="k", env_summary="e"), [fact])
    assert ids == ("E1",) and factlog.source_kind(ledger.items[0]) == "api"


def test_round_one_adds_the_record_and_it_satisfies_the_proof_rules():
    from common.evidence import grounding
    from common.evidence.ledger import EvidenceItem, append_items
    from common.evidence.schema import StructuredJudgment
    from common.inspect import analysis, rounds
    one = rounds.RoundOne(pack=None, probe=_probe(), alert=analysis.Bridged(analysis.ALERTCHECK, value=_verdict()))
    got = rounds._attribute(one)
    assert len(got.attribution) == 1 and got.attribution[0].source == la.SOURCE
    assert rounds._attribute(rounds.RoundOne(pack=None, probe=_probe(backups=(), tasks=()),
                                             alert=one.alert)).attribution == ()
    ledger, _ids = factlog.record(EvidenceLedger(ledger_id="L", instance_key="k", env_summary="e"), got.attribution)
    db = EvidenceItem(id="", source="sql:health.live_counters", summary=DB_CPU.text, category="inspect",
                      metric="phenomenon", ts="2026-12-12 09:49:30")
    ledger = append_items(ledger, [db])
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "title": "自动备份 8d1c2a60b5f94f7d 在业务时段运行，主机 CPU 突增", "primary_object": "8d1c2a60b5f94f7d",
        "db_mechanism": "备份进程在主机上读盘、压缩，主机 CPU 抬高；库内 CPU 没涨",
        "evidence_ids": ["E1", "E2"],
        "confirm_check": {"exists_ids": ["E1"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"],
                          "chain_closed_ids": ["E1"]}}]})
    (root,) = judgment.confirmed_root_causes()
    assert list(grounding.proof_errors(root, ledger)) == []


def test_backup_policy_window_is_named_when_it_was_fetched():
    got = la.attribute(_verdict(), _probe(policy=({"backup_window": "09:30-10:30", "keep_days": 7},)))
    assert "自动备份策略，全量备份窗口为 09:30-10:30" in got.summary
    assert "自动备份策略" not in la.attribute(_verdict(), _probe(backups=None,
                                                         policy=({"backup_window": "09:30-10:30"},))).summary


def test_receipt_lists_the_record_first():
    from common.inspect import analysis, flow, rounds
    one = rounds._attribute(rounds.RoundOne(pack=None, probe=_probe(),
                                            alert=analysis.Bridged(analysis.ALERTCHECK, value=_verdict())))
    lines = flow._findings(one)
    assert lines[0].startswith("程序对齐的库外负荷归因") and "8d1c2a60b5f94f7d" in lines[0]
    assert flow._findings(rounds.RoundOne(probe=_probe())) == tuple(_probe().lines())


OPS = ({"occur_time": "2026-12-11 16:10:56", "user_name": "ops_admin", "trace_name": "setBackupPolicy",
        "trace_rating": "normal"},
       {"occur_time": "2026-12-12 04:17:16", "user_name": "ops_admin", "trace_name": "modifyInstanceAlias",
        "trace_rating": "normal"},
       {"occur_time": "2026-12-08 10:00:00", "user_name": "dba_old", "trace_name": "setBackupPolicy",
        "trace_rating": "normal"})


def test_attribution_says_when_and_who_changed_the_backup_policy():
    # 什么时间、谁改的,按平台操作日志写清(最近一次改备份策略的那条);别的操作不算
    got = la.attribute(_verdict(), _probe(operations=OPS))
    assert "备份策略最近一次修改：2026-12-11 16:10:56 操作人 ops_admin 执行「setBackupPolicy」，结果 normal" in got.summary
    assert "modifyInstanceAlias" not in got.summary and "dba_old" not in got.summary
    assert "备份策略最近一次修改" not in la.attribute(_verdict(), _probe(operations=OPS[1:2])).summary


def test_operation_lines_name_the_operator():
    line = pp.operation_line(OPS[0])
    assert line == "2026-12-11 16:10:56 操作人 ops_admin 执行「setBackupPolicy」，结果 normal"
