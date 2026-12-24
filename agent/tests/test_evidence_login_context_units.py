import datetime
import pathlib
import sys
from dataclasses import replace

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.env_profile.schema import ConfigLayer, EnvProfile
from common.evidence import closing_facts, degraded, login_context
from common.evidence.ledger import EvidenceItem, EvidenceLedger


def test_only_same_instance_recent_job_with_unambiguous_owner(monkeypatch):
    t = datetime.datetime.now(datetime.timezone.utc)
    job = {"log_user": "worker", "dbname": "demo", "job_status": "r", "job_id": "9804"}
    item = EvidenceItem("E1", "record:gaussdb-memanalyze", "用户=worker，应用=JobWorker，状态=active",
                        category="L3 会话", metric="已用", value="34.7 GB", objects=("901.234",))
    ledger = EvidenceLedger("l", "db__demo", "", started_at=t.timestamp(), items=(item,), query_text="内存")
    profile = EnvProfile(instance_key="db__demo", built_at=t.isoformat(), config_layer=ConfigLayer(scheduled_jobs=(job,)))
    monkeypatch.setattr(login_context.store, "load_profile", lambda _: profile)
    result = login_context.supplement(ledger)
    assert all(k in result for k in ("9804", "901.234", "审批", "核对调用过程", "SPI Proc"))
    assert not login_context.supplement(ledger, set())
    assert not login_context.supplement(replace(ledger, started_at=t.timestamp()+500))
    assert not login_context.supplement(replace(ledger, instance_key="db__elsewhere"))
    assert not login_context._worker((item,), [job, job], "demo")
    assert not login_context._worker((item,), [job], "another")
    assert not login_context._worker((replace(item, value="bad"),), [job], "demo")


def test_app_snapshot_has_no_host_or_cross_snapshot_claim():
    rows = [{"app_name": name, "state": "active", "conn_cnt": count, "client_ip": "host_hidden"}
            for name, count in (("autonomoustransaction", 193), ("recon-batch", 17))]
    text = login_context._applications(rows)
    assert "recon-batch 活跃 17 条" in text and "193" in text and "host_hidden" not in text
    assert "页争用" in text and "不能" in text
    assert not login_context._applications(rows[:1]) and not login_context._applications(rows[1:])


def test_tracking_and_slot_actions_survive_degraded_action_gate():
    item = EvidenceItem("E9", "record:gaussdb-changes", "新值 = all（旧值=top，生效方式=user）",
                        metric="新值", value="all", objects=("instr_unique_sql_track_type",))
    ledger = EvidenceLedger("l", "demo", "", items=(item,), query_text="逐行查询变慢")
    facts = closing_facts.select_facts(ledger)
    assert "从 top 变为 all" in facts[0].text and "SQL PATCH" in facts[0].next_step
    slot = EvidenceItem("E8", "record:gaussdb-vacuum", "", metric="catalog_xmin 与当前事务号的差值",
                        value=555, objects=("复制槽 backup_feed",))

    def answer(sample):
        selected = closing_facts.select_facts(replace(ledger, items=(sample,), query_text="回收"))
        return "".join(degraded.conclusion_lines(("库", "此刻"), [sample], selected=selected, family="action"))

    floor = "水位；复制槽 backup_feed 的 catalog_xmin（100）挡住回收下限，导致与当前事务号 655 相差 555 个，需复核。"
    inactive = "处置[需人工执行]：这个槽不活跃"
    for partial in ("", floor, inactive):
        result = answer(replace(slot, summary=partial))
        assert "backup_feed" in result and "必须保留" in result and "审批" in result
        assert "pg_drop_replication_slot" not in result
    result = answer(replace(slot, summary=floor + inactive))
    assert "backup_feed" in result and "pg_drop_replication_slot" in result and "审批" in result and "必须保留" in result
    assert "仅凭快照不能判定已废弃" in result


def test_confirmed_counter_does_not_claim_individual_cancellation():
    item = EvidenceItem("E1", "record:gaussdb-whitelist run",
                        "条目 #19：datname=db 的 confl_snapshot = 258（整行：datname=db，confl_snapshot=258，"
                        "confl_lock=5，confl_deadlock=1）", metric="confl_snapshot", value=258, objects=("db",))
    ledger = EvidenceLedger("l", "demo", "", items=(item,), query_text="备库冲突")
    selected = closing_facts.select_facts(ledger)
    result = "".join(degraded.conclusion_lines(("库", "此刻"), [item], selected=selected, family="kb"))
    assert "累计分布已核实" in result and "单次取消" in result and "只能作为排查方向" not in result
    assert "hot_standby_feedback" in result
