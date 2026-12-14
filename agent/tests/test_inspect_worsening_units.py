"""判级规则 2 的补充:正在恶化、有实测为证的风险也算偏离证据(与「此刻正在发生的阻塞」同一思路)。

认法只看台账实测:健康检查条目里的发现代码 + 数值或同一对象两次实测的趋势,不看模型写的标题;
没有恶化证据的同一发现仍降 P2;最近几次巡检每次都有的仍按「长期如此」降 P2;健康世界、已恢复类告警的封顶不变。
"""
import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import severity as sv, worsening as wo

SLOT_TAIL = ("pg_replication_slots.active=false，本次采样时没有活跃的消费连接。restart_lsn=41E/2AAC2EE8(当前写入位置 %s)。"
             "如果写入继续且槽的保留位置没有推进，保留的 WAL…")


def _health(eid, code, metric, value, detail="", ts="2026-12-12 08:38:00"):
    return EvidenceItem(id=eid, source="record:gaussdb-health", category="Checkpoint / WAL / Archiving",
                        metric=metric, value=value, ts=ts, objects=("实例",),
                        summary="此刻（检查于 %s），Checkpoint / WAL / Archiving：实例 的 %s = %s（发现 %s，阈值 …；%s）"
                                % (ts, metric, value, code, detail))


def _ledger(*items):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x"})


def _issue(code, evidence, severity="P1", title="归档落后量"):
    return StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": severity, "title": title, "impact": "原因待查", "action": "核对归档目标端存储空间",
         "evidence_ids": list(evidence), "exemption_code": code}]})


ARCHIVE_BIG = _health("E19", "ARCHIVE_LAG", "归档落后量", "173.8G", "分片 dn_6001_6002_6003(归档节点 dn_6001)")
ARCHIVE_SMALL = _health("E19", "ARCHIVE_LAG", "归档落后量", "2.1G")
SLOT_BIG = _health("E22", "WAL_SLOT_INACTIVE", "复制槽 cdc_slot", "未活跃，落后 376.1G", SLOT_TAIL % "47C/2ED328B8")
SLOT_SMALL = _health("E22", "WAL_SLOT_INACTIVE", "复制槽 cdc_slot", "未活跃，落后 200.0M", SLOT_TAIL % "41E/36AC2EE8")


def test_archive_failing_far_behind_keeps_p1_without_onset():
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_BIG), onset_found=False) == ("issues", "P1")
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_BIG), onset_found=True) == ("issues", "P1")


def test_same_finding_without_worsening_evidence_is_still_p2():
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_SMALL)) == ("issues", "P2")
    slot = _issue("WAL_SLOT_INACTIVE", ["E22"], title="复制槽 cdc_slot 未活跃")
    assert sv.overall(slot, _ledger(SLOT_SMALL)) == ("issues", "P2")


def test_long_standing_risk_is_still_an_observation():
    graded = sv.graded_items(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_BIG), persistent_codes=("ARCHIVE_LAG",))
    assert (graded[0].level, graded[0].deviates) == ("P2", False)


def test_inactive_slot_holding_a_lot_of_wal_keeps_p1():
    slot = _issue("WAL_SLOT_INACTIVE", ["E22"], title="复制槽 cdc_slot 未活跃")
    assert sv.overall(slot, _ledger(SLOT_BIG)) == ("issues", "P1")


def test_two_measurements_show_the_slot_still_growing():
    later = _health("E40", "WAL_SLOT_INACTIVE", "复制槽 cdc_slot", "未活跃，落后 200.0M", SLOT_TAIL % "41E/3AAC2EE8",
                    ts="2026-12-12 08:38:13")
    slot = _issue("WAL_SLOT_INACTIVE", ["E22"], title="复制槽 cdc_slot 未活跃")
    assert sv.overall(slot, _ledger(SLOT_SMALL, later)) == ("issues", "P1")       # 写入位置在走,保留位置没动
    grown = _health("E41", "ARCHIVE_LAG", "归档落后量", "2.6G", ts="2026-12-12 08:40:00")
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_SMALL, grown)) == ("issues", "P1")
    shrunk = _health("E41", "ARCHIVE_LAG", "归档落后量", "1.5G", ts="2026-12-12 08:40:00")
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_SMALL, shrunk)) == ("issues", "P2")


def test_sync_commit_without_sync_standby_keeps_p0_only_when_writes_wait():
    # 健康检查发这条发现不看 most_available_sync(开着时自动降级、写入不挂):要有写事务在等同步的实测才算恶化
    item = _health("E5", "SYNC_COMMIT_NO_STANDBY", "同步提交无可用同步备",
                   "synchronous_commit=on、standby_names=*，但当前 0 个 sync 备库")
    waits = EvidenceItem(id="E6", source="triage.wait_mix", category="wait_event", metric="active_wait_mix", value=47,
                         summary="同次会话采样中活跃前台会话 47 个，按等待状态：wait wal sync 30 个（order-app 30 个）")
    j = _issue("SYNC_COMMIT_NO_STANDBY", ["E5"], severity="P0", title="同步提交无可用同步备")
    assert sv.overall(j, _ledger(item, waits)) == ("issues", "P0")
    assert sv.overall(j, _ledger(item)) == ("issues", "P2")


def test_title_or_code_written_by_the_model_is_not_evidence():
    plain = EvidenceItem(id="E19", source="record:gaussdb-health", metric="归档落后量", value="173.8G",
                         summary="此刻归档落后量 = 173.8G")                         # 摘要里没有发现代码
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(plain)) == ("issues", "P2")
    claimed = EvidenceItem(id="E19", source="record:gaussdb-health", metric="归档落后量", value="173.8G",
                           summary=ARCHIVE_BIG.summary, kind="claimed")
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(claimed)) == ("issues", "P2")


@pytest.mark.parametrize("verdict", sv.SETTLED_VERDICTS)
def test_caps_stay(verdict):
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(ARCHIVE_BIG), verdict=verdict) == ("issues", "P2")
    healthy = StructuredJudgment.from_dict({"status": "healthy"})
    assert sv.overall(healthy, _ledger(ARCHIVE_BIG)) == ("healthy", "none")


def test_reason_is_said_plainly():
    by_id = {"E19": ARCHIVE_BIG}
    (why,) = wo.reasons(("E19",), by_id)
    assert "ARCHIVE_LAG" in why and "173.8G" in why
    assert wo.reasons(("E19",), {"E19": ARCHIVE_SMALL}) == ()


@pytest.mark.parametrize("text, expected", [
    ("173.8G", 173.8 * (1 << 30)), ("未活跃，落后 376.1G", 376.1 * (1 << 30)), ("200.0M", 200.0 * (1 << 20)),
    ("512B", 512.0), ("1.5T", 1.5 * (1 << 40)), ("高", None), ("", None),
])
def test_size_parsing(text, expected):
    got = wo.size_bytes(text)
    assert (got is None and expected is None) or got == pytest.approx(expected)


def test_archive_position_stuck_while_writes_go_on_is_worsening():
    def lag(eid, current, ts):
        return _health(eid, "ARCHIVE_LAG", "归档落后量", "2.1G",
                       "分片 dn_6001_6002_6003(归档节点 dn_6001):归档位置 450/C0000000,当前日志位置 %s。处置…" % current, ts)
    first, second = lag("E19", "450/C8000000", "2026-12-12 04:02:24"), lag("E38", "450/C9000000", "2026-12-12 04:02:40")
    assert sv.overall(_issue("ARCHIVE_LAG", ["E19"]), _ledger(first, second)) == ("issues", "P1")
    assert "归档位置没动" in wo.reasons(("E19",), {"E19": first, "E38": second})[0]
