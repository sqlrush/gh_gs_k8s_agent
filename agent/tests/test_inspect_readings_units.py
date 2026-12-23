from types import SimpleNamespace as Obj
import pytest
from common.inspect import readings


def test_target_and_metric_must_match_and_use_confirmed_rows():
    state = dict(trigger={"text": "请核实 sales.invoice 的全部索引占用是否超过 1,000 字节"})
    row = Obj(objects=["sales.invoice"], kind="measured", confirmed=True, metric="index_bytes", value=2345)
    assert readings.missing(state, Obj(items=[row])) == []
    for field, wrong in [("objects", ["sales.other"]), ("metric", "table_bytes"), ("confirmed", False),
                         ("value", None), ("value", -1)]:
        bad = Obj(**{**vars(row), field: wrong})
        assert "sales.invoice" in readings.missing(state, Obj(items=[bad]))[0]
    assert readings.missing(dict(trigger={"text": "检查 sales.invoice 外键索引"}), Obj(items=[])) == []


def test_receipt_is_single_use_local_and_retains_failure(tmp_path):
    args = (tmp_path, "42", {"table": "private_table"})
    with pytest.raises(TimeoutError):
        with readings.request(*args):
            raise TimeoutError("private_info")
    with pytest.raises(ValueError, match="重复"):
        with readings.request(*args):
            pytest.fail("must not repeat")
    outcomes = readings.outcomes(tmp_path)
    assert len(outcomes) == 1 and "超时" in outcomes[0]["status"]
    assert "private" not in str(outcomes)
    with readings.request(tmp_path, "42", {"table": "other"}) as claim:
        claim["rows"] = 2
    assert any(rec.get("rows") == 2 for rec in readings.outcomes(tmp_path))


def test_slots_only_compare_this_run_preserve_health_and_confirm_growth():
    import datetime
    from common.evidence.ledger import EvidenceItem, append_items
    from common.inspect import seed, worsening
    now = datetime.datetime.now().astimezone()
    before = dict(slot_name="stream", restart_lsn="0/F000", current_lsn="3/F000",
                  active="f", lag_bytes=str(3 << 32))
    profile = Obj(instance_key="srv", built_at=now.isoformat(), config_layer=Obj(replication={"slots": [before]}))
    ledger, _ = seed.build(None, instance_key="srv", handle="login", started_s=now.timestamp()-1, mark={},
                           env_summary="", query_text="检查复制槽")
    finding = EvidenceItem(id="", source="record:gaussdb-health", metric="复制槽 stream",
                           summary="发现 WAL_SLOT_INACTIVE", value="未活跃，落后 14.0G")
    ledger = append_items(ledger, [finding])
    updated = readings.login_slots(ledger, profile)
    assert "12.00 GiB" in updated.items[-1].summary
    assert not worsening.claim_of([updated.items[0].id], updated.by_id())
    snapshot = EvidenceItem(id="", source="record:gaussdb-health", category="Checkpoint / WAL / Archiving",
                            summary="复测", value="stream 未活跃 restart_lsn=0/F000 保留 14.00 GiB（15032385536 字节）")
    after = append_items(updated, [snapshot])
    assert worsening.claim_of([after.items[0].id], after.by_id()) == "P1"
    later = append_items(after, [EvidenceItem(id="", source=snapshot.source, category=snapshot.category,
                         summary="复测", value="stream 活跃 restart_lsn=1/F000 保留 5.00 GiB（5368709120 字节）")])
    assert not worsening.claim_of([later.items[0].id], later.by_id())
    profile.built_at = (now-datetime.timedelta(days=1)).isoformat()
    assert readings.login_slots(ledger, profile) is ledger


def test_slot_comparison_needs_same_slot_and_two_matching_facts():
    case = {"id": "local-7", "title": "复制槽保留 WAL", "conclusion": "已确认",
            "sections": {"现场": "复制槽不活跃，restart_lsn 不变，保留字节增加。"}}
    def compare(name="sales", active="未活跃", lsn="1/10", end="900", measured=True):
        first = Obj(id="E4", kind="measured", confirmed=True, source="inspect.login_slots", objects=("sales",),
                    summary=f"复制槽 sales {active} restart_lsn=1/10 保留 0.00 MiB（500 字节）")
        last = Obj(id="E9", kind="measured", confirmed=measured, source="record:gaussdb-health",
                   category="Checkpoint / WAL / Archiving",
                   value=f"{name} {active} restart_lsn={lsn} 保留 0.00 MiB（{end} 字节）")
        return readings.slot_case(Obj(kb_hits={"precedents": [case]}, items=[first, last]))
    assert compare()["precedent_id"] == "local-7"
    assert compare(active="活跃", lsn="1/20", end="10")["rejected_precedent_evidence_ids"] == ["E4", "E9"]
    assert not compare(name="other") and not compare(measured=False) and not compare(end="100")
    assert not compare(active="活跃", lsn="1/01", end="10")
    case["sections"]["现场"] = "连接数较高"
    assert not compare()


def test_evidence_counts_exclude_inferences_and_never_echo_data():
    def item(source, confirmed=True):
        return Obj(source=source, confirmed=confirmed, kind="measured", value="private")
    ledger = Obj(items=[item("api:metrics"), item("api:inspect.derived"), item("api:events", False),
                        item("record:gaussdb-health"), item("inspect.login_slots")])
    note = readings.source_note(ledger)
    assert "管控接口 1" in note and "健康检查 1" in note and "private" not in note
    assert not readings.source_note(Obj(items=[]))


def test_size_step_respects_missing_measurement_role_and_bounded_proposal():
    from common.inspect import receipt
    from common.wl import settings, propose, propose_check
    text = "请查 finance.bill 的所有索引合计占用字节数"
    head = Obj(handle="ab219zzx", ledger_path="/tmp/work/a.json", request=text, cutoff_s=40, elapsed_s=11)
    ledger = Obj(items=[])
    cfg = lambda role: settings.load({"AGENT_ROLE": "inspect", "GSDB_WL_INSPECT": role})
    step = receipt.capacity_step(head, ledger, cfg("propose"))
    assert " search " not in step and "--json-stdin" in step and step.count("whitelist.py propose") == 1
    fields, problems = propose_check.parse_json_input(step.split("<<'JSON'\n")[1].split("\nJSON")[0])
    assert not problems
    draft = propose.ProposalInput(**fields)
    assert propose.check(draft, cfg("propose"))[1] == "business"
    assert "pg_indexes_size" in draft.sql and "finance" not in draft.sql and len(draft.params) == 3
    assert not receipt.capacity_step(head, ledger, cfg("off"))
    for mode in ["run", "full"]:
        run = receipt.capacity_step(head, ledger, cfg(mode))
        assert "whitelist.py search" in run and "whitelist.py propose" not in run and "index_bytes" in run
    for bad in ["不是容量问题", "x.y 和 a.b 所有索引总大小", "无需查询 finance.bill 的所有索引占用"]:
        assert not receipt.capacity_step(Obj(**{**vars(head), "request": bad}), ledger, cfg("propose"))
    ledger.items = [Obj(kind="measured", confirmed=True, metric="index_bytes", value=0, objects=["finance.bill"])]
    assert not receipt.capacity_step(head, ledger, cfg("propose"))
    assert not receipt.capacity_step(Obj(**{**vars(head), "elapsed_s": 40}), Obj(items=[]), cfg("run"))
