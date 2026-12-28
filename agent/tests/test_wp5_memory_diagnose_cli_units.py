"""WP5 单元测试(下):实例记忆与 D8 双层豁免、主诊 CLI、ops_cache 线程安全与边界回归。"""
from __future__ import annotations

import concurrent.futures
from dataclasses import replace
import importlib.util
import io
import json
import pathlib
import stat
import sys
import time
from typing import Any, Dict, List, Optional

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import (  # noqa: E402
    EvidenceItem,
    EvidenceLedger,
    StructuredJudgment,
    build_pack,
    load_latest,
    load_ledger,
    prepare_submission,
    render_judgment,
    save_ledger,
    save_pack,
    validate,
)
from common.evidence import writing_receipt  # noqa: E402
from common.grmp import ops_cache  # noqa: E402
from common.kb import catalog as kbcatalog  # noqa: E402
from common.memory import (  # noqa: E402
    ACTION_ENFORCE,
    ACTION_EXEMPT,
    SOURCE_LOCAL,
    SOURCE_SHARED,
    Exemption,
    add_local_exemption,
    effective_exemptions,
    filter_exempted,
    load_memory,
    merge_exemptions,
    record_baseline_snapshot,
    record_conclusion,
    remove_local_exemption,
    render_exemption_template,
)
from common.triage import pack as tpack  # noqa: E402


def _load_diagnose_module():
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("wp5_diagnose_cli", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_ledger(
    *,
    retry_count: int = 0,
    started_at: Optional[float] = None,
    kb_hits: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    extra_items: tuple = (),
) -> EvidenceLedger:
    base_items = (
        EvidenceItem(
            id="E1", source="triage.time_model", kind="measured", category="time_model",
            metric="LOCK_EVENT", value=78.5, contribution_pct=78.5,
            summary="主等待类 LOCK_EVENT 占比 78.5%，拐点 10:02:00", confirmed=True,
        ),
        EvidenceItem(
            id="E2", source="triage.lock_chain", kind="measured", category="lockwait",
            metric="waiters", value=24, objects=("pid=1001", "orders", "payment-callback-service"),
            summary="根会话 pid=1001 处于 idle in transaction，持有 3 个写锁（RowExclusiveLock），阻塞 24 个会话；应用日志记录 payment-callback-service 在事务内调用外部 RPC 超时", confirmed=True,
        ),
        EvidenceItem(
            id="E3", source="triage.sql_delta", kind="measured", category="sql_delta",
            metric="db_time", value=12000, contribution_pct=35.0, objects=("sql_8899",),
            summary="报表语句 sql_8899 在 orders 上全表扫描，耗时增幅 35%", ts="10:02:00", confirmed=True,
        ),
        EvidenceItem(
            id="E4", source="model.guess", kind="inferred", category="guess",
            summary="猜测网络抖动引起事务未提交", confirmed=True,
        ),
        EvidenceItem(
            id="E5", source="triage.pending", kind="measured", category="pending",
            summary="未确认待复核记录", confirmed=False,
        ),
    ) + extra_items
    return EvidenceLedger(
        ledger_id="L-20261204-100500",
        instance_key="inst1__appdb",
        env_summary="GaussDB 505.2(集中式/A模式) 主库",
        eval_window={"begin": "10:00", "end": "10:10", "mode": "window"},
        started_at=time.time() if started_at is None else started_at,
        items=base_items,
        kb_hits=kb_hits or {"precedents": [], "rules": [], "runbooks": [], "defects": [], "docs": []},
        retry_count=retry_count,
    )


def _valid_confirmed_dict(**overrides: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "status": "confirmed",
        "root_cause": {
            "title": "订单支付批处理长事务持锁未提交引发大面积行锁阻塞",
            "app_view": "支付回调服务在事务中调用外部 RPC 超时未提交，导致 orders 表热点行持续持锁。",
            "db_mechanism": "根会话 pid=1001 持有 RowExclusiveLock 并停留在 idle in transaction，导致 24 个并发更新排队等待。",
            "primary_object": "pid=1001 / orders",
            "evidence_ids": ["E1", "E2"],
            "confirm_check": {
                "exists_ids": ["E2"],
                "time_match_ids": ["E1"],
                "magnitude_ids": ["E1"],
                "chain_closed_ids": ["E2"],
            },
        },
        "kb_adoption": {
            "precedent_matched": False,
            "precedent_note": "本地知识库无匹配历史先例",
        },
        "actions": [
            {
                "priority": "P0",
                "owner": "dba",
                "root_cause_id": "RC1",
                "text": "与业务确认后由 DBA 断开阻塞根会话 pid=1001 以恢复排队写入",
                "target": "pid=1001",
                "why": "释放该空闲事务持有的行锁即可立即放行下游排队请求",
                "verify": "等锁会话数回到 0",
                "evidence_ids": ["E2"],
                "manual": True,
                "risk": {
                    "level": "中",
                    "lock_level": "释放 3 个写锁",
                    "est_duration": "5–15 秒",
                    "rollback_cost": "未提交修改回滚",
                    "replication_impact": "低",
                },
            },
            {
                "priority": "P1",
                "owner": "app",
                "root_cause_id": "RC1",
                "text": "将外部 RPC 调用移出数据库事务边界并缩短事务持有时间",
                "target": "payment-callback-service",
                "why": "缩短持锁事务可减少后续更新排队",
                "verify": "复查更新时的锁等待",
                "risk_reason": "调整事务边界需要回归验证",
                "evidence_ids": ["E2"],
                "manual": True,
            },
        ],
        "investigation_trace": {
            "triage_summary": "主等待类 LOCK_EVENT 78.5%",
            "branches_run": ["B1:gaussdb-lockwait"],
            "excluded": [
                {"hypothesis": "磁盘 IO 瓶颈", "evidence_id": "E1", "reason": "IO 等待占比不足 2%"},
            ],
        },
        "followups": [
            {"kind": "lockwait", "target": "pid=1001", "baseline_metric": "waiters", "baseline_value": 24},
        ],
    }
    base.update(overrides)
    return base


def _make_catalog(entries: List[kbcatalog.Entry]) -> kbcatalog.Catalog:
    return kbcatalog.Catalog(entries=tuple(entries), topics=())


# ================================================================ 6. 实例记忆与 D8 双层豁免

def test_instance_memory_records_conclusions_and_baselines(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger = _make_ledger()
    judgment = StructuredJudgment.from_dict(_valid_confirmed_dict())
    for i in range(4):
        p = build_pack(ledger, "md", judgment=judgment)
        p = type(p)(**{**p.__dict__, "pack_id": f"C-{i}"})
        record_conclusion("inst1__appdb", p, max_history=3)
    record_baseline_snapshot("inst1__appdb", {"db_time_ms": 120.5}, max_snapshots=2)
    record_baseline_snapshot("inst1__appdb", {"db_time_ms": 130.0}, max_snapshots=2)
    record_baseline_snapshot("inst1__appdb", {"db_time_ms": 140.0}, max_snapshots=2)

    mem = load_memory("inst1__appdb")
    assert [c.pack_id for c in mem.recent_conclusions] == ["C-3", "C-2", "C-1"]
    assert len(mem.baseline_snapshots) == 2 and mem.baseline_snapshots[0].metrics["db_time_ms"] == 140.0


def test_d8_shared_overrides_local_and_enforce_vetoes_local(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    kb = tmp_path / "kb"
    (kb / "exemptions").mkdir(parents=True)
    (kb / "exemptions" / "shared.yaml").write_text(
        yaml.safe_dump({
            "exemptions": [
                {
                    "code": "dead_tuples", "object": "public.tmp_log", "action": "exempt",
                    "reason": "共享审批临时表豁免", "approved_by": "sec-dba", "expires_at": "2028-01-01",
                },
                {
                    "code": "missing_pk", "object": "public.orders", "action": "enforce",
                    "reason": "核心交易表严禁豁免无主键检查", "approved_by": "arch-team", "expires_at": "2028-01-01",
                },
                {
                    "code": "long_xact", "object": "*", "action": "enforce",
                    "reason": "全库收回长事务豁免", "approved_by": "ops-lead",
                },
                {
                    "code": "old_item", "object": "public.t1", "action": "exempt",
                    "reason": "已过期项", "expires_at": "2025-01-01",
                },
            ]
        }, allow_unicode=True),
        encoding="utf-8",
    )

    add_local_exemption("inst1__appdb", code="dead_tuples", obj="public.tmp_log", reason="本地旧理由", expires_at="2028-01-01")
    add_local_exemption("inst1__appdb", code="missing_pk", obj="public.orders", reason="本地想静默", expires_at="2028-01-01")
    add_local_exemption("inst1__appdb", code="long_xact", obj="public.pay", reason="本地想静默长事务", expires_at="2028-01-01")
    add_local_exemption("inst1__appdb", code="local_only", obj="public.stg", reason="仅本地有效", expires_at="2028-01-01")

    eff = effective_exemptions("inst1__appdb", kb_dir=kb, today="2026-12-04")
    by_key = {e.key(): e for e in eff}
    assert by_key[("dead_tuples", "public.tmp_log")].source == SOURCE_SHARED
    assert by_key[("dead_tuples", "public.tmp_log")].reason == "共享审批临时表豁免"
    assert ("missing_pk", "public.orders") not in by_key
    assert ("long_xact", "public.pay") not in by_key
    assert ("old_item", "public.t1") not in by_key
    assert by_key[("local_only", "public.stg")].source == SOURCE_LOCAL

    findings = [
        {"code": "dead_tuples", "object": "public.tmp_log"},
        {"code": "missing_pk", "object": "public.orders"},
        {"code": "local_only", "object": "public.stg"},
    ]
    active, exempted = filter_exempted(findings, eff)
    assert [f["code"] for f in active] == ["missing_pk"]
    assert len(exempted) == 2

    remove_local_exemption("inst1__appdb", code="local_only", obj="public.stg")
    eff2 = effective_exemptions("inst1__appdb", kb_dir=kb, today="2026-12-04")
    assert ("local_only", "public.stg") not in {e.key() for e in eff2}


def test_d8_exemption_template_is_valid_yaml():
    parsed = yaml.safe_load(render_exemption_template())
    assert isinstance(parsed, dict) and isinstance(parsed.get("exemptions"), list) and len(parsed["exemptions"]) >= 1


# ================================================================ 7. 主诊 CLI 与 ops_cache 线程安全

class _FakeRunner:
    def __init__(self, responses: Dict[str, List[Dict[str, Any]]]):
        self._responses = responses
        self.conn = None

    def run(self, name: str, params: Optional[Dict[str, Any]] = None, **_kw: Any):
        return list(self._responses.get(name, []))


def test_diagnose_cli_render_retry_and_d3_degrade_and_trace(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    ledger = _make_ledger(started_at=time.time())
    lpath = save_ledger(ledger)

    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({"status": "confirmed", "kb_adoption": {"precedent_matched": False, "precedent_note": "无"}}), encoding="utf-8")

    assert cli_mod.main(["render", "--ledger", str(lpath), "--judgment", str(bad_file)]) == 2
    assert load_ledger(str(lpath)).retry_count == 1
    assert cli_mod.main(["render", "--ledger", str(lpath), "--judgment", str(bad_file)]) == 2
    assert load_ledger(str(lpath)).retry_count == 2
    capsys.readouterr()
    assert cli_mod.main(["render", "--ledger", str(lpath), "--judgment", str(bad_file)]) == 0
    out = capsys.readouterr().out
    assert "还不能确定根因" in out
    latest = load_latest("inst1__appdb")
    assert latest is not None and latest.degraded is True

    assert cli_mod.main(["trace", "--instance-key", "inst1__appdb"]) == 0
    trace_out = capsys.readouterr().out
    assert "排查过程回放" in trace_out and "已降级" in trace_out


@pytest.mark.parametrize("render_args,call", [(["--judgment=-"], "unit-render"), ([], "")])
def test_degraded_stdin_reply_matches_its_stored_conclusion_and_tool_call(tmp_path, monkeypatch, capsys, render_args, call):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_RENDER_CALL", call)
    ledger = _make_ledger(started_at=time.time() - 160)   # 已过分析类 150 秒截止线(v1.6.1)
    path = save_ledger(ledger)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"status":"confirmed","actions":[]}'))
    assert _load_diagnose_module().main(["render", "--ledger", str(path), *render_args]) == 0
    out, err = capsys.readouterr()
    saved = load_latest(ledger.instance_key)
    human, marker, receipt = out.partition("GSDB_RENDER_FINAL ")
    assert saved.degraded and human.rstrip() == saved.rendered_markdown.rstrip()
    assert "不必再提交；用户补充了下一步所需信息后再开新一轮" in err
    if call:
        assert marker and len(receipt.splitlines()) == 1
        assert json.loads(receipt) == {
            "call": call, "ledger_id": ledger.ledger_id, "pack_id": saved.pack_id, "markdown": saved.rendered_markdown}
    else:
        assert not marker


def test_retry_explains_how_to_resubmit_using_original_evidence(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger = _make_ledger()
    cli_mod = _load_diagnose_module()
    path = save_ledger(ledger)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_valid_confirmed_dict(actions=[]))))
    assert cli_mod.main(["render", "--ledger", str(path), "--judgment=-"]) == 0
    assert "写作素材" in capsys.readouterr().out and load_ledger(path).retry_count == 0

    lock = replace(ledger.items[1], metric="root_waiters", objects=("1001",),
                   summary="根会话 pid=1001，state=idle in transaction，阻塞 24 个会话")
    ledger = replace(ledger, items=(lock,), eval_window={}, query_text="当前更新为什么被锁住")
    path = save_ledger(ledger)
    relief, prevention = cli_mod.action_candidates(ledger)
    bad = {"status": "confirmed", "root_causes": [{"candidate_id": lock.id}],
           "actions": [{"candidate_id": "A-E999-APP"}]}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(bad)))
    assert cli_mod.main(["render", "--ledger", str(path), "--judgment=-"]) == 2
    captured = capsys.readouterr()
    assert "可选根因编号：" + lock.id in captured.err and "可选处置编号：" + relief["candidate_id"] in captured.err
    assert prevention["candidate_id"] in captured.err
    assert "GSDB_RENDER_" not in captured.out


@pytest.mark.parametrize("call", ["writer-call", ""])
def test_successful_render_identifies_only_the_current_writing_material(tmp_path, monkeypatch, capsys, call):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_RENDER_CALL", call)
    ledger = _make_ledger()
    path = save_ledger(ledger)
    action = {"kind": "应用侧处理", "root_cause_id": "RC1", "target": "pid=1001", "executor": "应用侧",
              "approval": "不需要", "text": "回收持锁连接", "evidence_ids": ["E2"]}
    judgment = _valid_confirmed_dict(actions=[action])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(judgment)))
    assert _load_diagnose_module().main(["render", "--ledger", str(path), "--judgment=-"]) == 0
    out = capsys.readouterr().out
    full, marker, payload = out.partition("GSDB_RENDER_WRITING ")
    stored = load_latest(ledger.instance_key)
    assert not stored.degraded and stored.rendered_markdown == full
    assert "正文禁提" in full and "GSDB_RENDER_FINAL " not in out
    if call:
        assert marker and len(payload.splitlines()) == 1
        receipt = json.loads(payload)
        assert (receipt["call"], receipt["ledger_id"], receipt["pack_id"]) == (call, ledger.ledger_id, stored.pack_id)
        assert "sections" not in receipt          # 回执只给素材摘要,不再抄原文(v1.7.8)
        sections = writing_receipt.sections_from(full, receipt)
        assert len(sections) == len(receipt["digests"]) >= 2
        remaining = full
        for block in sections:
            assert block and block in remaining
            remaining = remaining.split(block, 1)[1]
        writer = "\n".join(sections)
        assert sections[0].splitlines()[1] == "- 实例环境：" + receipt["environment"]["sentence"]
        assert receipt["environment"]["kernel"] == "505.2" and "第一句话" in sections[-1]
        assert "pid=1001" in writer and "回收持锁连接" in writer
        assert "### 正文禁提" not in writer and "以下提交原文未作为写作依据" not in writer
        fallback = receipt["fallback"]
        assert "pid=1001" in fallback and "回收持锁连接" in fallback
        assert "写作" not in fallback and "正文禁提" not in fallback
    else:
        assert not marker


@pytest.mark.parametrize("status,expected", [
    ("db_normal", "本次采样范围内未观察到数据库侧瓶颈"),
    ("inconclusive", "当前还不能确定根因"),
])
def test_render_compact_status_returns_the_validated_receipt(tmp_path, monkeypatch, capsys, status, expected):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_RENDER_CALL", "compact-render")
    ledger = _make_ledger()
    measured = replace(ledger.items[0], metric="realtime_active_sessions", value=0,
                       contribution_pct=None, summary="活跃会话 0 个，等锁会话 0 个")
    ledger = replace(ledger, items=(measured,), stop_code="STOP_DB_NORMAL")
    path = save_ledger(ledger)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"status": status})))
    assert _load_diagnose_module().main(["render", "--ledger", str(path), "--judgment=-"]) == 0
    out = capsys.readouterr().out
    material, receipt = out.split("GSDB_RENDER_WRITING ")
    payload = json.loads(receipt)
    assert payload["ledger_id"] == ledger.ledger_id and expected in payload["fallback"]
    assert "sections" not in payload and writing_receipt.sections_from(material, payload)
    if status == "db_normal":
        assert measured.summary in payload["fallback"]


def test_diagnose_cli_render_past_45s_deadline_degrades_immediately(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    ledger = _make_ledger(started_at=time.time() - 50.0, retry_count=0)
    lpath = save_ledger(ledger)
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({"status": "confirmed", "kb_adoption": {"precedent_matched": False, "precedent_note": "无"}}), encoding="utf-8")

    assert cli_mod.main(["render", "--ledger", str(lpath), "--judgment", str(bad_file), "--deadline", "45"]) == 0
    out = capsys.readouterr().out
    assert "还不能确定根因" in out


def test_diagnose_cli_merge_branches_confirm_recheck_and_emergency(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    ledger = _make_ledger()
    lpath = save_ledger(ledger)

    br_file = tmp_path / "branches.json"
    br_file.write_text(json.dumps([{"branch_id": "B1", "skill": "gaussdb-lockwait", "summary": "ok", "evidence": [{"summary": "ev1"}]}]), encoding="utf-8")
    assert cli_mod.main(["merge-branches", "--ledger", str(lpath), "--input", str(br_file)]) == 0
    mb_out = json.loads(capsys.readouterr().out)
    assert mb_out["merged_branches"] == 1 and mb_out["added_evidence_count"] == 1

    # 全部使用真实白名单列名(used_mem_mb, total_sec, object_name)
    fake_runner = _FakeRunner({
        "lockwait.root_clues": [{"row_kind": "session", "app_name": "pay-svc", "state": "idle in transaction", "dur_sec": 420}],
        "diag.xact_rollback_risk": [{"xact_sec": 420, "write_locks": 3, "held_locks": 5, "direct_waiters": 12, "used_mem_mb": 10, "state": "idle in transaction", "usename": "appuser", "app_name": "pay-svc"}],
        "diag.table_impact": [{"table_name": "orders", "total_bytes": 2 * 1024**3, "n_dead_tup": 50000, "index_cnt": 4, "fk_in_cnt": 1, "fk_out_cnt": 0}],
        "emergency.snapshot_capture": [{"pid": 1001, "sessionid": 9001, "state": "idle in transaction"}],
        "lockwait.chain": [],
        "topsql.top_sql": [{"unique_sql_id": "777", "total_sec": 9.0, "calls": 100, "avg_ms": 90.0}],
        "change.recent_ddl": [{"schema_name": "public", "object_name": "orders", "object_type": "r"}],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda _c, **_kw: (fake_runner, "inst1__appdb", None))

    assert cli_mod.main(["confirm", "--ledger", str(lpath), "--pid", "1001", "--table", "orders"]) == 0
    cf_out = json.loads(capsys.readouterr().out)
    assert len(cf_out["risks"]) == 2 and len(cf_out["added_evidence"]) == 3
    assert "action_candidates" in mb_out and "action_candidates" in cf_out

    good_file = tmp_path / "good.json"
    data = _valid_confirmed_dict()
    assert "gate3.action_approval" in {v.rule for v in validate(ledger, StructuredJudgment.from_dict(data)).violations}
    data["actions"][0].update(kind="结束会话", executor="DBA", approval="需要且已取得")
    good_file.write_text(json.dumps(data), encoding="utf-8")
    assert cli_mod.main(["render", "--ledger", str(lpath), "--judgment", str(good_file)]) == 0
    capsys.readouterr()

    assert cli_mod.main(["recheck", "--instance-key", "inst1__appdb"]) == 0
    rc_out = capsys.readouterr().out
    assert "已恢复" in rc_out

    assert cli_mod.main(["emergency"]) == 0
    em_out = capsys.readouterr().out
    assert "应急止血快报" in em_out and "留证文件" in em_out
    inc_files = list((tmp_path / "incidents").glob("*.json"))
    assert len(inc_files) == 1 and stat.S_IMODE(inc_files[0].stat().st_mode) == 0o600


def test_ops_cache_multithread_save_has_no_tmp_race(tmp_path, monkeypatch):
    """验证同进程多线程并发写 ops_cache 原子写无临时文件竞争且权限为 0600。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    errors: List[Exception] = []

    def worker(idx: int) -> None:
        try:
            for j in range(15):
                ops_cache.save("http://grmp", "", "/ops", "10.0.0.1", [{"cmd_name": f"c_{idx}_{j}"}])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        futs = [pool.submit(worker, i) for i in range(12)]
        for f in futs:
            f.result()

    assert errors == []
    loaded = ops_cache.load("http://grmp", "", "/ops", "10.0.0.1")
    assert loaded and loaded[0]["cmd_name"].startswith("c_")
    leftovers = list((tmp_path / "grmp_ops").glob("*.tmp"))
    assert leftovers == []


# ================================================================ 8. 补充边界与健康/应急/首诊回归

def test_gate1_healthy_and_issues_found_validation_and_render():
    healthy = StructuredJudgment.from_dict({
        "status": "healthy",
        "kb_adoption": {"precedent_matched": False, "precedent_note": "巡检正常"},
        "observations": [{"metric": "连接使用率", "value": "35%"}],
    })
    assert validate(_make_ledger(), healthy).ok
    h_md = render_judgment(_make_ledger(), healthy)
    assert "巡检无待处理异常" in h_md and "连接使用率" in h_md

    issues_ok = StructuredJudgment.from_dict({
        "status": "issues_found",
        "health_issues": [
            {"severity": "P1", "title": "存在 24 个锁等待会话", "impact": "写入超时", "action": "核查 pid=1001", "evidence_ids": ["E2"]},
        ],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
    })
    assert validate(_make_ledger(), issues_ok).ok
    i_md = render_judgment(_make_ledger(), issues_ok)
    assert "待处理异常" in i_md and "存在 24 个锁等待会话" in i_md

    issues_bad = StructuredJudgment.from_dict({
        "status": "issues_found",
        "health_issues": [{"severity": "P1", "title": "无证据异常", "impact": "x", "action": "y", "evidence_ids": ["E99"]}],
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无"},
    })
    assert any(v.rule == "gate1.issue_evidence" for v in validate(_make_ledger(), issues_bad).violations)


def test_gate3_p2_obs_switch_allowed_and_env_fact_in_p1_blocked():
    ok_p2 = _valid_confirmed_dict(actions=[
        {"priority": "P2", "owner": "ops", "text": "当前缺慢语句采集数据，需运维开启 track_stmt_stat_level 才能监控后续慢 SQL"},
    ])
    assert not validate(_make_ledger(), StructuredJudgment.from_dict(ok_p2)).ok
    measured = EvidenceItem("E6", "慢语句巡检", "pid=1001 的慢语句未采集，需监控后续慢 SQL",
                            objects=("pid=1001", "track_stmt_stat_level"))
    ok_p2["actions"][0].update(root_cause_id="RC1", kind="加监控", evidence_ids=["E2", "E6"],
                               why="补足排队写入的慢语句采样", verify="复查慢语句采集",
                               risk_reason="增加采样开销")
    assert validate(_make_ledger(extra_items=(measured,)), StructuredJudgment.from_dict(ok_p2)).ok

    bad_env_fact = _valid_confirmed_dict(actions=[
        {"priority": "P1", "owner": "ops", "text": "当前环境为集中式主备架构", "evidence_ids": ["E1"]},
    ])
    res = validate(_make_ledger(), StructuredJudgment.from_dict(bad_env_fact))
    assert any(v.rule == "gate3.no_env_fact_in_high" for v in res.violations)


def test_gate3_d6_norm_and_runbook_allowed_and_unknown_env_version_blocked():
    rb = kbcatalog.Entry(
        id="RB-MEM-001", type="runbook", title="work_mem 与 enable_hashjoin 调优手册",
        summary="针对特定报表批处理可在会话级评估 enable_hashjoin", file="runbooks/RB-MEM-001.md",
        meta={"versions": "505.*", "action_conditions": ["仅限夜间报表会话"]},
    )
    cat = _make_catalog([rb])
    data = _valid_confirmed_dict(actions=[{
        "priority": "P1", "owner": "dba",
        "text": "参照手册在夜间报表会话评估调整 enable_hashjoin",
        "evidence_ids": ["E3"], "manual": True,
        "kb_ref_id": "RB-MEM-001", "kb_conditions": ["仅限夜间报表会话"],
    }])
    data["root_cause"] = {"title": "报表扫描耗时", "primary_object": "sql_8899",
                          "db_mechanism": "全表扫描", "app_view": "报表变慢", "evidence_ids": ["E3"],
                          "confirm_check": {k: ["E3"] for k in data["root_cause"]["confirm_check"]}}
    data["actions"][0].update(root_cause_id="RC1", why="对照报表计划", verify="复查报表耗时",
                              risk_reason="会影响同一会话的其他计划")
    assert not validate(_make_ledger(), StructuredJudgment.from_dict(data), env_profile={"version": "505.2"}, catalog=cat).ok
    data["actions"][0].update(kind="调参数", target="enable_hashjoin", executor="DBA", approval="需要且已取得")
    assert "gate3.guc_d6_param_unrelated" in {
        v.rule for v in validate(_make_ledger(), StructuredJudgment.from_dict(data), env_profile={"version": "505.2"}, catalog=cat).violations}
    cat = _make_catalog([replace(rb, summary="针对全表扫描的夜间报表，在会话级评估调整 enable_hashjoin")])
    assert validate(_make_ledger(), StructuredJudgment.from_dict(data), env_profile={"version": "505.2"}, catalog=cat).ok
    res_no_ver = validate(_make_ledger(), StructuredJudgment.from_dict(data), env_profile=None, catalog=cat)
    assert any(v.rule == "gate3.guc_d6_version_unknown" for v in res_no_ver.violations)


def test_gate3_high_action_without_measured_evidence_is_blocked():
    data = _valid_confirmed_dict(actions=[
        {"priority": "P0", "owner": "dba", "text": "断开会话", "evidence_ids": ["E4"]},
    ])
    res = validate(_make_ledger(), StructuredJudgment.from_dict(data))
    assert any(v.rule == "gate3.high_evidence" for v in res.violations)


def test_diagnose_cli_triage_creates_ledger_and_compact_summary(tmp_path, monkeypatch, capsys):
    """M7 硬约束验证：diagnose.py triage 的摘要与提交块严格 <= 2048 字节。

    1.7.2 rc7 起白名单检索提示(一句短话,不超过 WL_HINT_MAX_BYTES)放在提交块之前、不计入这个上限。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    fake_runner = _FakeRunner({
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100", "pid": 200, "block_pid": 100}],
        "lockwait.pairs": [{
            "holder_pid": 100, "holder_sessionid": "100", "holder_app": "order-api",
            "holder_state": "idle in transaction", "holder_xact_age_s": 180.0,
            "waiter_pid": 200, "waiter_sessionid": "200", "waiter_wait_s": 45.0,
        }],
        "health.long_xact": [],
        "topsql.top_sql": [{"unique_sql_id": "555", "total_sec": 80.0, "calls": 200, "avg_ms": 400.0}],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda _c, **_kw: (fake_runner, "inst1__appdb", None))
    assert cli_mod.main(["triage", "--query", "锁等待超时"]) == 0
    out = capsys.readouterr().out
    assert "台账文件：" in out and "判断模板" in out and "已核实证据组" in out
    short = json.loads(out.splitlines()[-2])
    assert short["root_causes"] == [{"candidate_id": "E2", "db_mechanism": "空闲事务持锁阻塞后续请求"}]
    hint = cli_mod.WL_SEARCH_HINT + "\n"
    assert out.count(hint) <= 1 and len(hint.encode("utf-8")) <= cli_mod.WL_HINT_MAX_BYTES + 1
    assert len(out.replace(hint, "", 1).encode("utf-8")) <= 2048


def test_plan_branch_returns_observed_plan_actions_in_same_call(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    plan = EvidenceItem(id="E7", source="sqltune.plan", metric="observed_plan", objects=("app.orders",),
                        summary="本次语句 select id from app.orders。估算执行计划：Seq Scan on orders。已核对索引目录。")
    ledger = replace(_make_ledger(), items=(plan,), eval_window={}, query_text="查询变慢：select id from app.orders")
    path = str(save_ledger(ledger))
    def run_plan(command):
        assert pathlib.Path(command[1]).name == "sqltune.py"
        assert command[2:] == ["--ledger", path, "--format", "brief", "--sql-stdin"]
        return cli_mod.subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(cli_mod.subprocess, "run", run_plan)
    assert cli_mod.main(["plan-branch", "--sql-stdin", "--ledger", path]) == 0
    choice, = json.loads(capsys.readouterr().out.split("\n", 1)[0])["action_candidates"]
    assert choice["cause_candidate_id"] == plan.id and choice["action"]["evidence_ids"] == [plan.id]


def test_triage_judgment_template_passes_gate_on_first_try(tmp_path, monkeypatch, capsys):
    """首诊包输出的判断模板填入文字后应能一次通过证据门(retry_count=0)。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    fake_runner = _FakeRunner({
        "lockwait.chain": [{"sessionid": "200", "block_sessionid": "100", "pid": 200, "block_pid": 100}],
        "lockwait.pairs": [{
            "holder_pid": 100, "holder_sessionid": "100", "holder_app": "order-api",
            "holder_state": "idle in transaction", "holder_xact_age_s": 120.0,
            "waiter_pid": 200, "waiter_sessionid": "200", "waiter_wait_s": 30.0,
        }],
        "health.long_xact": [{"pid": 100, "state": "idle in transaction", "xact_age_s": 120.0}],
        "topsql.top_sql": [{"unique_sql_id": "555", "total_sec": 80.0, "calls": 100, "avg_ms": 800.0}],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda _c, **_kw: (fake_runner, "inst1__appdb", None))
    assert cli_mod.main(["triage", "--query", "下单卡住", "--format", "json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    tpl = payload["judgment_template"]
    assert tpl["status"] == "confirmed"
    assert tpl["root_causes"][0]["confirm_check"]["exists_ids"]
    assert tpl["kb_adoption"]["precedent_note"]

    tpl["root_causes"][0]["title"] = "根会话 pid=100 空闲事务持锁阻塞下单写入"
    tpl["root_causes"][0]["primary_object"] = "pid=100 / order-api"
    tpl["root_causes"][0]["app_view"] = "order-api 开启事务后未提交"
    tpl["root_causes"][0]["db_mechanism"] = "未提交行锁阻塞后续 UPDATE"
    tpl["actions"][0]["text"] = "请应用侧排查并重启 order-api 异常连接，需人工执行"
    tpl["root_causes"][0]["impact"] = "后续写入等待"
    tpl["actions"][0].update(why="释放事务持有的锁", verify="复查等锁写入", risk_reason="事务将回滚")
    checked = prepare_submission(load_ledger(payload["ledger_file"]), tpl)
    assert checked.result.ok and "重启" not in checked.judgment.actions[0].text
    assert checked.judgment.actions[0].candidate_id == payload["pack"]["action_candidates"][0]["candidate_id"]
    tpl["actions"][0].update(text="请应用侧回收 order-api 的异常持锁连接", kind="应用侧处理",
                             executor="应用侧", approval="不需要")
    jfile = tmp_path / "j.json"
    jfile.write_text(json.dumps(tpl, ensure_ascii=False), encoding="utf-8")
    assert cli_mod.main(["render", "--ledger", payload["ledger_file"], "--judgment", str(jfile)]) == 0
    rendered = capsys.readouterr().out
    assert "空闲事务持锁阻塞下单写入" in rendered and "写作素材" in rendered
    assert load_ledger(payload["ledger_file"]).retry_count == 0


def test_build_judgment_template_prefills_db_normal_and_kb_hits():
    from common import timeline as tl
    from common.triage import budget as tbudget, summary as tsummary, time_model as tmodel

    p_norm = tpack.TriagePack(
        pack_id="P1", instance_key="inst__db", env_summary="5.0.3", eval_window={"begin": "now", "end": "now"},
        started_at=time.time(), elapsed_s=0.4, reliability=tl.ReliabilityInfo(),
        time_model=tmodel.TimeModelSummary(dominant_wait_class="OTHER", dominant_pct=0.0, db_time_ms=10.0),
        stop_decision=tbudget.StopDecision(should_stop=True, code=tbudget.STOP_DB_NORMAL, reason="数据库低负载"),
        evidence=(tpack.TriageEvidence(id="E1", source="triage.time_model", category="time_model", summary="低负载"),),
        kb_hits={"precedents": [{"id": "S2-20250120"}], "rules": [{"id": "GS-XACT-001"}], "defects": [], "runbooks": [], "docs": []},
    )
    tpl = tsummary.build_judgment_template(p_norm)
    assert tpl["status"] == "db_normal"
    assert tpl["kb_adoption"]["precedent_matched"] is None
    assert tpl["kb_adoption"]["precedent_id"] == "S2-20250120"
    assert tpl["kb_adoption"]["adopted_rule_ids"] == ["GS-XACT-001"]
    hint = tsummary.render_judgment_template(p_norm, "/tmp/led.json")
    assert "判断模板" in hint and "/tmp/led.json" in hint and "status=inconclusive" in hint


def test_diagnose_cli_recheck_reports_not_recovered_and_emergency_reports_blocker(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    ledger = _make_ledger()
    pack = build_pack(ledger, "md", judgment=StructuredJudgment.from_dict(_valid_confirmed_dict()))
    save_pack(pack)

    busy_runner = _FakeRunner({
        "lockwait.chain": [{"sessionid": "201", "block_sessionid": "101", "pid": 201, "block_pid": 101}],
        "emergency.snapshot_capture": [{"pid": 101, "sessionid": 101}],
        "topsql.top_sql": [{"unique_sql_id": "8899", "total_sec": 9.9, "calls": 50, "avg_ms": 198.0}],
        "change.recent_ddl": [],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda _c, **_kw: (busy_runner, "inst1__appdb", None))
    assert cli_mod.main(["recheck", "--instance-key", "inst1__appdb"]) == 0
    assert "未完全恢复" in capsys.readouterr().out

    assert cli_mod.main(["emergency"]) == 0
    em_out = capsys.readouterr().out
    assert "阻塞源头" in em_out and "根会话" in em_out


def test_emergency_report_resolves_holder_by_session_and_finishes_after_capture(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    runner = _FakeRunner({
        "lockwait.chain": [{"sessionid": "82", "block_sessionid": "71"}],
        "emergency.snapshot_capture": [
            {"pid": 71, "sessionid": 82, "app_name": "writer", "state": "active"},
            {"pid": 69, "sessionid": 71, "app_name": "batch", "state": "idle in transaction"},
        ],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda *a, **k: (runner, "demo", None))
    assert cli_mod.main(["emergency"]) == 0
    output = capsys.readouterr().out
    # r2:阻塞源头改由 common/emergency.py 给出,应用、状态带上标签
    assert "pid=69，应用 batch，状态 idle in transaction（下游受阻 1 个），sessionid=71" in output
    assert "需人工执行" in output and "由原连接安全提交或回滚" in output and "取得针对该会话的授权" in output
    assert "评估回滚代价" in output and "复查等待链" in output and "直接答复" in output
    assert len(json.loads(next((tmp_path / "incidents").glob("*.json")).read_text())["snapshot_rows"]) == 2


def test_window_without_retained_samples_goes_from_triage_to_final_material(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    runner = _FakeRunner({
        "env.obs_coverage": [
            {"src": "statement_history", "row_cnt": 8, "earliest": "2025-08-12 10:00", "latest": "2025-08-12 11:00"},
            {"src": "gs_asp", "row_cnt": 0},
        ],
        "wdr.wdr_enabled": [{"enable_wdr_snapshot": "off"}],
        "lockwait.chain": [{"sessionid": "82", "block_sessionid": "71"}],
    })
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda *a, **k: (runner, "demo", None))
    argv = ["triage", "--begin-time", "2025-08-11 22:00:00", "--end-time", "2025-08-11 22:30:00",
            "--query", "昨晚这一段为什么突然变慢", "--kb", str(tmp_path / "kb")]
    assert cli_mod.main(argv) == 0
    out = capsys.readouterr().out
    assert "STOP_EVIDENCE_INSUFFICIENT" in out and "直接 render" in out and "根会话" not in out
    judgment = json.loads(out.splitlines()[-2])
    ledger = next((tmp_path / "evidence" / "demo").glob("*.json"))
    assert [it.source for it in load_ledger(str(ledger)).items] == ["triage.history_coverage"]
    path = tmp_path / "result.json"
    path.write_text(json.dumps(judgment))
    assert cli_mod.main(["render", "--ledger", str(ledger), "--judgment", str(path)]) == 0
    material = capsys.readouterr().out
    assert "还不能确定根因" in material and "未覆盖所问时段" in material and "没有留存的语句历史" in material
    assert "请提供故障时段的数据库运行日志" in material and "pid=71" not in material


def test_merge_exemptions_pure_function_precedence_and_expiry():
    s = [
        Exemption(code="c1", object="t1", reason="shared-r", source=SOURCE_SHARED, action=ACTION_EXEMPT, expires_at="2028-01-01"),
        Exemption(code="c2", object="t2", reason="shared-deny", source=SOURCE_SHARED, action=ACTION_ENFORCE),
        Exemption(code="c3", object="t3", reason="expired-shared", source=SOURCE_SHARED, action=ACTION_EXEMPT, expires_at="2024-01-01"),
    ]
    l = [
        Exemption(code="c1", object="t1", reason="local-r", source=SOURCE_LOCAL, action=ACTION_EXEMPT, expires_at="2028-01-01"),
        Exemption(code="c2", object="t2", reason="local-try", source=SOURCE_LOCAL, action=ACTION_EXEMPT, expires_at="2028-01-01"),
        Exemption(code="c3", object="t3", reason="local-live", source=SOURCE_LOCAL, action=ACTION_EXEMPT, expires_at="2028-01-01"),
        Exemption(code="c4", object="t4", reason="local-expired", source=SOURCE_LOCAL, action=ACTION_EXEMPT, expires_at="2025-01-01"),
    ]
    merged = merge_exemptions(s, l, today="2026-12-04")
    by_k = {e.key(): e for e in merged}
    assert by_k[("c1", "t1")].reason == "shared-r"
    assert ("c2", "t2") not in by_k
    assert by_k[("c3", "t3")].reason == "local-live"
    assert ("c4", "t4") not in by_k


def test_diagnose_resolve_runner_uses_config_resolve_for_profile_key(tmp_path, monkeypatch):
    from common.config import Connection
    from common.env_profile.schema import EnvFingerprint, EnvProfile, VersionLayer
    from common.env_profile import store as ep_store

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    conn = Connection(
        name="orderdb", type="opengauss", driver="grmp", host="grmp", port=8080,
        user="gaussdb", data_ip="10.0.0.9", database="postgres",
    )
    key = ep_store.instance_key_for(conn)
    prof = EnvProfile(
        instance_key=key,
        summary_line="openGauss 5.0.3（PG 兼容，主库）",
        fingerprint=EnvFingerprint(version_raw="openGauss 5.0.3"),
        version_layer=VersionLayer(product="openGauss", major="5.0", patch="5.0.3"),
    )
    ep_store.save_profile(prof)

    class _NoConnRunner:
        pass

    monkeypatch.setattr(cli_mod.access, "for_conn", lambda _c, **_kw: _NoConnRunner())
    monkeypatch.setattr(cli_mod.gconfig, "resolve", lambda _c: conn)
    _runner, got_key, got_prof = cli_mod._resolve_runner_and_key("")
    assert got_key == key
    assert got_prof is not None and "5.0.3" in got_prof.summary_line


def test_health_apply_exemptions_bidirectional_shared_and_enforce(tmp_path, monkeypatch):
    from common.finding import Finding, Severity

    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    h_dir = _ROOT / "skills" / "gaussdb-health" / "scripts"
    for mod_name in ("health", "model", "report", "aggregate", "collectors", "counters", "thresholds", "window", "util", "render"):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.syspath_prepend(str(h_dir))
    spec = importlib.util.spec_from_file_location("wp5_health_mod", h_dir / "health.py")
    hmod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hmod)

    from model import DimResult, HealthEvidence
    from report import render_health

    def _make_ev():
        f = Finding(
            dimension="Dead Tuples", code="VACUUM_OVERDUE", severity=Severity.WARN,
            metric="死元组数 / 触发线", value="3000", threshold="350",
            evidence="app.t_quartz_noise：死元组 3000 已超过触发线 350；从未被 autovacuum 服务过。",
            skill="gaussdb-vacuum",
        )
        return HealthEvidence(
            conn="orderdb",
            dims=[DimResult(dimension="Dead Tuples & Bloat", findings=[f])],
            findings=[f],
            overall=Severity.WARN,
        )

    ev_none = _make_ev()
    assert hmod.apply_exemptions(ev_none, "orderdb", kb_dir=tmp_path / "empty_kb") == 0
    assert len(ev_none.findings) == 1 and ev_none.findings[0].code == "VACUUM_OVERDUE"
    assert ev_none.overall == Severity.WARN

    kb = tmp_path / "kb"
    (kb / "exemptions").mkdir(parents=True)
    (kb / "exemptions" / "shared.yaml").write_text(
        yaml.safe_dump({
            "exemptions": [{
                "code": "VACUUM_OVERDUE", "object": "app.t_quartz_noise", "instance": "*",
                "action": "exempt", "reason": "定时调度队列小表每日重建，共享清单已豁免",
                "approved_by": "dba-team", "expires_at": "2028-12-31",
            }]
        }, allow_unicode=True),
        encoding="utf-8",
    )
    ev_shared = _make_ev()
    assert hmod.apply_exemptions(ev_shared, "orderdb", kb_dir=kb) == 1
    assert ev_shared.findings == [] and ev_shared.overall == Severity.OK
    assert len(ev_shared.exempted) == 1 and ev_shared.exempted[0]["object"] == "app.t_quartz_noise"
    md = render_health(ev_shared)
    assert "已按豁免清单静默 1 项" in md and "app.t_quartz_noise" in md

    add_local_exemption("orderdb", code="VACUUM_OVERDUE", obj="app.t_quartz_noise", reason="本地临时豁免", expires_at="2028-12-31")
    (kb / "exemptions" / "shared.yaml").write_text(
        yaml.safe_dump({
            "exemptions": [{
                "code": "VACUUM_OVERDUE", "object": "app.t_quartz_noise", "instance": "*",
                "action": "enforce", "reason": "强制收回豁免", "approved_by": "ops-lead",
            }]
        }, allow_unicode=True),
        encoding="utf-8",
    )
    ev_enforced = _make_ev()
    assert hmod.apply_exemptions(ev_enforced, "orderdb", kb_dir=kb) == 0
    assert len(ev_enforced.findings) == 1 and ev_enforced.overall == Severity.WARN


def test_env_profile_compat_fallback_from_settings_and_clean_summary_line():
    from common.config import Connection
    from common.env_profile import parsers as ep_parsers
    from common.env_profile.schema import ConfigLayer, EnvFingerprint, MonitorLayer
    from common.grmp.safe_call import SafeResult

    conn = Connection(name="orderdb", type="opengauss", driver="grmp", host="grmp", port=8080, user="gaussdb", database="postgres")
    fp = EnvFingerprint(version_raw="(openGauss 5.0.3 build x)", in_recovery=False)
    empty = SafeResult(script="probe", ok=True, rows=[])
    st_res = SafeResult(script="config.settings", ok=True, rows=[
        {"name": "sql_compatibility", "setting": "PG"},
        {"name": "lower_case_table_names", "setting": "0"},
    ])
    vl = ep_parsers.parse_version_layer(conn, fp, empty, empty, settings_res=st_res)
    assert vl.compat_mode == "PG" and vl.product == "openGauss" and vl.patch == "5.0.3"
    line = ep_parsers.build_summary_line(vl, ConfigLayer(), MonitorLayer(), alias="orderdb")
    assert line == "orderdb｜openGauss 5.0.3，PG 兼容，主库"


def test_triage_analyze_lock_chain_merges_pair_rows_for_app_name_and_wait_time():
    chain_rows = [{"sessionid": "200", "block_sessionid": "100", "pid": 200, "block_pid": 100}]
    pair_rows = [{
        "holder_pid": 100, "holder_sessionid": "100", "holder_app": "order-api",
        "holder_state": "idle in transaction", "holder_xact_age_s": 380,
        "waiter_pid": 200, "waiter_app": "checkout-svc", "waiter_wait_s": 35, "lock_object": "app.orders",
    }]
    ls = tpack.analyze_lock_chain(chain_rows, [], pair_rows)
    assert ls.total_waiters == 1 and len(ls.root_sessions) == 1
    r0 = ls.root_sessions[0]
    assert r0["app_name"] == "order-api" and r0["xact_age_s"] == 380 and r0["max_wait_s"] == 35
    assert r0["lock_object"] == "app.orders" and "checkout-svc" in r0["waiter_apps"]


def test_triage_preserves_a_multiline_question_from_standard_input(tmp_path, monkeypatch, capsys):
    import io

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli_mod = _load_diagnose_module()
    runner = _FakeRunner({})
    monkeypatch.setattr(cli_mod, "_resolve_runner_and_key", lambda _c, **_kw: (runner, "inst1__appdb", None))
    question = "下单更新卡住。\n另一个查询变慢：`select id from app.orders where kind = 'paid'`"
    monkeypatch.setattr(sys, "stdin", io.StringIO(question))
    assert cli_mod.main(["triage", "--query-stdin"]) == 0
    output = capsys.readouterr().out
    ledger_path = next(line.split("：", 1)[1] for line in output.splitlines() if line.startswith("台账文件："))
    assert json.loads(pathlib.Path(ledger_path).read_text())["query_text"] == question
