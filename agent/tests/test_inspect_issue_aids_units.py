"""预填健康问题的两样补充(common/inspect/issue_aids.py)与同步备掉线的定级链。

钉住:同步提交无同步备(SYNC_COMMIT_NO_STANDBY)的处置原话里「降为 local」前补上人工确认的前置条件与 RPO 风险,
其余一字不改;库外佐证只挑台账里写着故障的平台实测;提交块按 P0 预填、带两类来源、过得了证据门;
模型交潜在根因、处置没写优先级时,引了这条发现照样定 P0 —— 但只在写事务确实在等同步时(首诊停在提交上的一拨、
等待状态 wait wal sync 的会话数大于 0、或活跃会话集中在 COMMIT;台账写着 most_available_sync=on 的不算):
健康检查发这条发现不看 most_available_sync,没有等待的实测时既不算恶化、也不强制 P0。
样例是通用假名字。
"""
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from common.inspect import issue_aids as ia, severity as sv, submit_block as sb, worsening as wo

SYNC = ("此刻（检查于 2030-01-03 09:55:00），Replication / Standby：sb_x 的 同步提交无可用同步备 = synchronous_commit=on、"
        "standby_names=sb_x，但当前 0 个 sync 备库（发现 SYNC_COMMIT_NO_STANDBY，阈值 至少 1 个；集群已配置 replconninfo"
        "（2 个对端）且要求同步确认，而 pg_stat_replication 里没有 sync_state=sync 的备库 —— **主库的提交会一直等下去**，"
        "表现为写入全部挂住。处置：由运维恢复备库；恢复前要先放行写入的，由运维按配置基线评估临时把 synchronous_commit 降为 local）")
STEPS = ["由运维恢复备库", "恢复前要先放行写入的,由运维按配置基线评估临时把 synchronous_commit 降为 local"]
HOT = ("此刻（检查于 2030-01-03 09:55:00），Connections：实例 的 活跃集中在单条 SQL = 86% (180/210) 在: COMMIT"
       "（发现 ACTIVE_SQL_HOT，阈值 >60%；pg_stat_activity active client SQL）")


def _item(eid, source, summary, metric="m", objects=("实例",), category="inspect", value="v"):
    return EvidenceItem(id=eid, source=source, category=category, metric=metric, value=value,
                        ts="2030-01-03 09:55:00", objects=objects, summary=summary)


def _hot():
    return _item("E5", "record:gaussdb-health", HOT, metric="活跃集中在单条 SQL", category="Connections",
                 value="86% (180/210) 在: COMMIT")


def _ledger(*extra):
    return EvidenceLedger(ledger_id="L-s", instance_key="k-sync", env_summary="e", inspect={"window": {}}, items=(
        _item("E1", "api:api.tpops.host.list", "主机 3 台：h_0 状态 in_use；h_1 状态 fault；h_2 状态 in_use"),
        _item("E2", "api:api.gaussdb.instance.ha_balance", "主备平衡：平衡"),
        _item("E3", "api:api.tpops.alarm.records", "时间窗内本实例告警 1 条：[critical]节点故障（首次 2030-01-03 09:50:00）"),
        _item("E4", "record:gaussdb-health", SYNC, metric="同步提交无可用同步备", objects=("sb_x",),
              category="Replication / Standby", value="synchronous_commit=on、standby_names=sb_x，但当前 0 个 sync 备库"),
        *extra))


def test_high_risk_step_gets_the_precondition_and_the_rpo_risk():
    got = ia.guarded(ia.SYNC_NO_STANDBY, STEPS)
    assert got.startswith("由运维恢复备库；恢复前要先放行写入的,确认业务能接受 RPO 不为 0")
    assert got.endswith("后，再由运维按配置基线评估临时把 synchronous_commit 降为 local")
    assert ia.guarded("ARCHIVE_LAG", STEPS) == "" and ia.guarded(ia.SYNC_NO_STANDBY, STEPS[:1]) == ""
    assert ia.guarded(ia.SYNC_NO_STANDBY, ["临时把 synchronous_commit 降为 local"]) == ""     # 找不到「由运维」不硬改


def test_corroboration_picks_platform_faults_only():
    assert ia.corroboration(ia.SYNC_NO_STANDBY, _ledger().items) == ["E1", "E3"]
    assert ia.corroboration("ARCHIVE_LAG", _ledger().items) == []


def test_sync_standby_loss_is_prefilled_as_p0_with_both_kinds_of_evidence():
    ledger = _ledger(_hot())
    j = sb.health_judgment(ledger)
    issue = j["health_issues"][0]
    assert issue["exemption_code"] == "SYNC_COMMIT_NO_STANDBY" and issue["severity"] == "P0"
    assert issue["evidence_ids"] == ["E4", "E1", "E3"] and "RPO 不为 0" in issue["action"]
    assert "复制延迟的网络与回放" in j["data_interpretation"] and prepare_submission(ledger, j).result.ok
    assert sv.overall(StructuredJudgment.from_dict(j), ledger, "confirmed") == ("issues", "P0")


def test_a_cited_critical_finding_lifts_the_claimed_level():
    ledger = _ledger(_hot())
    potential = {"status": "potential", "actions": [], "root_causes": [
        {"title": "同步备 sb_x 不可用", "primary_object": "sb_x", "evidence_ids": ["E4", "E3"], "missing": "x"}]}
    assert sv.overall(StructuredJudgment.from_dict(potential), ledger, "confirmed") == ("issues", "P0")
    low = {"status": "issues_found", "health_issues": [{"severity": "P1", "title": "同步提交无可用同步备", "impact": "i",
                                                         "action": "由运维恢复备库", "evidence_ids": ["E4"],
                                                         "exemption_code": "SYNC_COMMIT_NO_STANDBY"}]}
    assert sv.overall(StructuredJudgment.from_dict(low), ledger, "confirmed") == ("issues", "P0")
    assert sv.overall(StructuredJudgment.from_dict(potential), ledger, "recovered") == ("issues", "P2")   # 已恢复不高于 P2
    plain = {"status": "potential", "actions": [], "root_causes": [
        {"title": "主机故障", "primary_object": "h_1", "evidence_ids": ["E1"], "missing": "x"}]}
    assert sv.overall(StructuredJudgment.from_dict(plain), ledger, "confirmed") == ("issues", "P2")   # 不引它的照旧


def test_without_measured_waits_it_is_neither_worsening_nor_forced_to_p0():
    # most_available_sync 开着时主库自动降级成异步、写入不挂(风险是 RPO 不为 0):健康检查照样发这条发现,
    # 台账里没有写事务在等同步的实测,就按常规定级 —— 不算恶化证据,不强制 P0
    calm = _ledger()
    assert not wo.writes_blocked(calm.items) and wo.reasons(["E4"], calm.by_id()) == ()
    assert sb.health_judgment(calm)["health_issues"][0]["severity"] == "P2"
    potential = {"status": "potential", "actions": [], "root_causes": [
        {"title": "同步备 sb_x 不可用", "primary_object": "sb_x", "evidence_ids": ["E4"], "missing": "x"}]}
    assert sv.overall(StructuredJudgment.from_dict(potential), calm, "confirmed") == ("issues", "P2")
    off = _ledger(_hot(), _item("E6", "env.profile", "当前连接配置 most_available_sync = on", category="configuration"))
    assert not wo.writes_blocked(off.items) and sb.health_judgment(off)["health_issues"][0]["severity"] != "P0"


def test_measured_waits_make_it_p0():
    # 写事务确实在等同步(以台账实际字段为准):首诊停在提交上的一拨、等待状态 wait wal sync 的会话数 > 0、COMMIT 扎堆
    waits = _item("E7", "triage.wait_mix", "同次会话采样中活跃前台会话 47 个，按等待状态：wait wal sync 6 个（trade-app 2 个）",
                  category="wait_event")
    stuck = EvidenceItem(id="E8", source="triage.commit_wait", category="wait_event", metric="sync_commit_waiters",
                         value=180, ts="2030-01-03 09:55:00", objects=("提交等同步",),
                         summary="同次会话采样中 180/206 个活跃前台会话（占 87.4%）在等待日志同步到备机确认（等待状态 wait wal sync）")
    for extra in (waits, stuck, _hot()):
        ledger = _ledger(extra)
        assert wo.writes_blocked(ledger.items) and wo.reasons(["E4"], ledger.by_id())
        assert sb.health_judgment(ledger)["health_issues"][0]["severity"] == "P0"
        potential = {"status": "potential", "actions": [], "root_causes": [
            {"title": "同步备 sb_x 不可用", "primary_object": "sb_x", "evidence_ids": ["E4"], "missing": "x"}]}
        assert sv.overall(StructuredJudgment.from_dict(potential), ledger, "confirmed") == ("issues", "P0")


def test_slot_and_archive_findings_cite_what_explains_their_impact():
    # 复制槽积压:存储空间、日志生成速度、程序估算的写满时间;归档落后:可恢复时间段与备份记录(各取最新一条)
    rows = (_item("E1", "api:api.gaussdb.instance.volume_usage", "存储已用 2024.7 GB，共 2500.0 GB，使用率 80.99%"),
            _item("E2", "record:gaussdb-health", "WAL / Write Sources 概况：采样 5.7 秒，xlog 0.85 MB/s", metric="概况",
                  category="WAL / Write Sources"),
            _item("E3", ia.FILL_ETA_SOURCE, "按日志生成速度约 6 天写满数据盘"),
            _item("E4", "api:api.gaussdb.backup.restore_windows", "最近可恢复到 2030-01-02 23:56:45"),
            _item("E5", "api:api.gaussdb.backup.list", "备份 3 次：auto FAILED（归档日志不连续）"),
            _item("E6", "record:gaussdb-health", "Overview 概况：命中率 99%", metric="概况", category="Overview"))
    assert ia.corroboration("WAL_SLOT_INACTIVE", rows) == ["E1", "E2", "E3"]
    assert ia.corroboration("WAL_SLOT_LAG", rows[:2]) == ["E1", "E2"]                  # 缺写满估算就不引
    assert ia.corroboration("ARCHIVE_LAG", rows) == ["E4", "E5"]
    assert ia.corroboration("SLOWSQL_TOP", rows) == []
