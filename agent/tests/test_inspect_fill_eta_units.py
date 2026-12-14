"""日检「约 N 天写满」估算(common/inspect/fill_eta.py)。

数字取自 INS-02 回放冒烟的台账(复制槽 cdc_slot 未活跃积压 376.1G、xlog 0.94 MB/s、平台存储已用 2024.7 GB / 共 2500.0 GB),
剧本设计是「约 6 天写满」,评测接受 4–8 天。算法复用健康检查 walslots.slot_risk_hours,不另写公式。
"""
import dataclasses
import re
import sys

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.inspect import fill_eta as fe
from common.inspect.facts import SLOT_PHENOMENON

SLOT_DETAIL = ("pg_replication_slots.active=false，本次采样时没有活跃的消费连接。restart_lsn=41E/2AAC2EE8"
               "(当前写入位置 47C/2F0CB0B8)。如果写入继续且槽的保留位置没有推进，保留的 WAL…")


def _slot(eid="E25", name="cdc_slot", value="未活跃，落后 376.1G", ts="2026-12-12 08:37:15"):
    return EvidenceItem(id=eid, source="record:gaussdb-health", category="Checkpoint / WAL / Archiving",
                        metric="复制槽 %s" % name, value=value, ts=ts, objects=(name,),
                        summary="此刻（检查于 %s），Checkpoint / WAL / Archiving：%s 的 复制槽 %s = %s"
                                "（发现 WAL_SLOT_INACTIVE，阈值 应为活跃；%s）" % (ts, name, name, value, SLOT_DETAIL))


def _wal(eid="E44", mb_s="0.94", ts="2026-12-12 08:37:28"):
    text = "采样 5.6 秒，xlog %s MB/s；当前事务 xlog 用量最大的是会话 139686460937984（应用 trade-svc）" % mb_s
    return EvidenceItem(id=eid, source="record:gaussdb-health", category="WAL / Write Sources", metric="概况",
                        value=text, ts=ts, objects=("实例",),
                        summary="此刻（检查于 %s），WAL / Write Sources 概况：%s" % (ts, text))


def _volume(eid="E16", used=2024.7, total=2500.0, fetched="2026-12-12 08:36:45"):
    rows = [{"instance_id": "2cbf1e208fec37e6c5ce657963f904a3in14", "used_gb": used, "total_gb": total,
             "used_pct": round(used * 100 / total, 2) if total else None}]
    return EvidenceItem(id=eid, source="api:api.gaussdb.instance.volume_usage", category="inspect",
                        metric="phenomenon", confirmed=True, ts="",
                        value={"api": "api.gaussdb.instance.volume_usage", "probe": "storage_usage", "count": 1,
                               "fetched_at": fetched, "rows": rows},
                        summary="存储已用 %.1f GB，共 %.1f GB" % (used, total))


def _ledger(*items):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x"})


def test_ins02_numbers_give_about_six_days():
    res = fe.estimate(_ledger(_volume(), _slot(), _wal()))
    assert res.fact is not None and res.missing == () and res.note == ""
    fact = res.fact
    assert 4.0 <= fact.values["days"] <= 8.0                     # 剩余 475.3 GB ÷ 每天约 79G ≈ 6 天
    assert fact.source == fe.SOURCE and fact.slot == SLOT_PHENOMENON and fact.at == "2026-12-12 08:36:45"
    assert fact.values["basis"] == ["E25", "E44", "E16"] and fact.values["objects"] == ["cdc_slot"]
    assert re.search(r"约 [4-8]\.\d 天写满", fact.summary) and "cdc_slot" in fact.summary and "376.1G" in fact.summary
    assert "依据 E25、E44、E16" in fact.summary
    assert "约可支撑" in fact.values["window"]                     # estimate_slot_risk_window 的原话


def test_reuses_health_check_algorithm():
    ws = fe.walslots()
    res = fe.estimate(_ledger(_volume(), _slot(), _wal()))
    want = ws.slot_risk_hours(0.94 * (1 << 20) * 3600, int((2500.0 - 2024.7) * (1 << 30)))
    assert res.fact.values["hours"] == round(want, 1)


def test_loading_health_module_leaves_no_flat_names_behind(monkeypatch):
    other = type(sys)("util")                                     # 本进程里别处已有的同名平铺模块
    monkeypatch.setitem(sys.modules, "util", other)
    flat = ("model", "wal", "thresholds")
    before = {name: sys.modules.get(name) for name in flat}      # 别的测试可能已按平铺名加载过
    path_before = list(sys.path)
    fe.walslots.cache_clear()
    ws = fe.walslots()
    assert sys.modules["util"] is other and {name: sys.modules.get(name) for name in flat} == before
    assert sys.path == path_before
    assert ws.slot_risk_hours(1.0, 24) == 24.0                    # 加载的是健康检查自己的模块


@pytest.mark.parametrize("items, need", [
    ((_volume(), _wal()), fe.NEED_SLOT),
    ((_volume(), _slot()), fe.NEED_RATE),
    ((_slot(), _wal()), fe.NEED_VOLUME),
])
def test_missing_input_is_not_recorded_and_says_what(items, need):
    res = fe.estimate(_ledger(*items))
    assert res.fact is None and res.missing == (need,) and need in res.note and res.note.startswith("没估写满时间")


def test_nothing_at_all_lists_every_missing_input():
    assert fe.estimate(_ledger()).missing == (fe.NEED_SLOT, fe.NEED_RATE, fe.NEED_VOLUME)


def test_full_disk_or_zero_rate_is_not_recorded():
    full = fe.estimate(_ledger(_volume(used=2500.0), _slot(), _wal()))
    idle = fe.estimate(_ledger(_volume(), _slot(), _wal(mb_s="0.00")))
    assert full.fact is None and "剩余 0.0 GB" in full.note
    assert idle.fact is None and "0.00 MB/s" in idle.note


def test_active_or_lagging_slot_is_not_an_inactive_slot():
    base = _slot(value="落后 2.0G")
    lagging = dataclasses.replace(base, summary=base.summary.replace("WAL_SLOT_INACTIVE", "WAL_SLOT_LAG"))
    assert fe.estimate(_ledger(_volume(), lagging, _wal())).missing == (fe.NEED_SLOT,)


def test_biggest_inactive_slot_and_latest_readings_win():
    ledger = _ledger(_volume(eid="E10", used=1000.0), _slot(eid="E20", name="old_slot", value="未活跃，落后 900.0M"),
                     _slot(), _wal(eid="E30", mb_s="5.00"), _wal(), _volume())
    fact = fe.estimate(ledger).fact
    assert fact.values["slot"] == "cdc_slot" and fact.values["basis"] == ["E25", "E44", "E16"]


def test_record_appends_once_and_returns_new_id():
    ledger = _ledger(_volume(), _slot(), _wal())
    updated, ids, note = fe.record(ledger)
    assert note == "" and len(ids) == 1 and len(updated.items) == 4
    item = updated.items[-1]
    assert item.id == ids[0] and item.source == fe.SOURCE and item.objects == ("cdc_slot",)
    again, ids2, _ = fe.record(updated)
    assert ids2 == () and len(again.items) == 4                   # 同一来源同一摘要不重复记


def test_record_without_inputs_returns_ledger_unchanged():
    ledger = _ledger(_slot(), _wal())
    updated, ids, note = fe.record(ledger)
    assert updated is ledger and ids == () and fe.NEED_VOLUME in note


def _rows(*items):
    """台账条目 → 体检输出转换后的行(还没编号),喂给 health_round.apply。"""
    rows = [{k: v for k, v in dataclasses.asdict(it).items() if k != "id"} for it in items]
    return [dict(r, source=r["source"].replace("record:", "", 1)) for r in rows]   # record 时会补回前缀


def test_health_round_apply_records_eta_but_returns_only_health_ids():
    from common.inspect import health_round as hr
    ledger = _ledger(_volume(eid="E1"))
    updated, ids = hr.apply(ledger, _rows(_slot(eid=""), _wal(eid="")))
    sources = [it.source for it in updated.items]
    assert sources.count(fe.SOURCE) == 1 and sources[-1] == fe.SOURCE        # 写满估算排在体检条目之后
    assert len(ids) == 2 and all(updated.by_id()[i].source.startswith(hr.SOURCE) for i in ids)
    eta = updated.items[-1]
    assert eta.id not in ids and re.search(r"约 [4-8]\.\d 天写满", eta.summary)
    assert hr.health_ids(updated) == ids                                       # 回执「已跑整体体检」只数体检自己的


def test_health_round_apply_without_platform_volume_adds_nothing_extra(capsys):
    from common.inspect import health_round as hr
    updated, ids = hr.apply(_ledger(), _rows(_slot(eid=""), _wal(eid="")))
    assert len(updated.items) == 2 and len(ids) == 2
    assert capsys.readouterr() == ("", "")                                     # 缺数据安静返回,不打印


def test_record_is_quiet_when_health_module_cannot_load(monkeypatch):
    def boom():
        raise ImportError("找不到健康检查脚本目录")
    monkeypatch.setattr(fe, "walslots", boom)
    ledger = _ledger(_volume(), _slot(), _wal())
    updated, ids, note = fe.record(ledger)
    assert updated is ledger and ids == () and "找不到健康检查脚本目录" in note
