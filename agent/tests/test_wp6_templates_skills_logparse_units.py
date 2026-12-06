"""WP6 单元测试:输出分流、时段对比、高风险同行复核、日志解读技能、统一误报降噪与既有技能调度接入。"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import stat
import sys
import time
from typing import Any, Dict, List, Optional

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import finding_triage, output_split  # noqa: E402
from common.evidence import (  # noqa: E402
    EvidenceItem,
    EvidenceLedger,
    StructuredJudgment,
    build_critic_checklist,
    load_latest,
    load_ledger,
    needs_peer_review,
    save_ledger,
)
from common.finding import Finding, Severity  # noqa: E402
from common.memory import ACTION_EXEMPT, SOURCE_SHARED, Exemption  # noqa: E402
from common.triage import compare as tcompare  # noqa: E402


_SIBLING_CONFLICTS = ("model", "render", "util", "thresholds", "baseline", "interp", "appendix", "recheck", "mdreport", "followup")


def _load_module(rel_path: str, name: str):
    path = _ROOT / rel_path
    pdir = str(path.parent)
    for k in _SIBLING_CONFLICTS:
        sys.modules.pop(k, None)
    if pdir in sys.path:
        sys.path.remove(pdir)
    sys.path.insert(0, pdir)
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ================================================================ 1. common/output_split.py

def test_output_split_trims_to_2kb_and_persists_0600(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    big_md = "\n".join(f"- 指标明细第 {i} 行：" + "数据内容" * 20 for i in range(60))
    res = output_split.emit_split("gaussdb-health", big_md, {"rows": list(range(60))}, instance_key="db1__app")
    assert res.truncated is True
    assert len(res.summary.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES
    assert "完整明细：" in res.summary
    p = pathlib.Path(res.detail_file)
    assert p.is_file() and stat.S_IMODE(p.stat().st_mode) == 0o600


def test_output_split_full_mode_keeps_entire_text(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    big_md = "整段完整输出\n" * 300
    res = output_split.emit_split("gaussdb-sqltune", big_md, full=True)
    assert res.truncated is False
    assert big_md.strip() in res.summary


def test_output_split_persist_text_appendix_retention(tmp_path):
    for i in range(5):
        p = output_split.persist_text_appendix("gaussdb-wdr", f"# 附录 {i}\n", instance_key=f"k{i}", detail_dir=tmp_path, max_files=3)
        assert p is not None and p.is_file()
    assert len(list(tmp_path.glob("*.md"))) <= 3


# ================================================================ 2. common/triage/compare.py & diagnose compare

class _FakeRunner:
    def __init__(self, responses: Dict[str, List[Dict[str, Any]]]):
        self._responses = responses
        self.conn = None

    def run(self, name: str, params: Optional[Dict[str, Any]] = None, **_kw: Any):
        if name == "env.wdr_load_series":
            b = int((params or {}).get("begin_snap", 0))
            return self._responses.get(f"load_{b}", [])
        if name == "diag.wdr_wait_series":
            b = int((params or {}).get("begin_snap", 0))
            return self._responses.get(f"wait_{b}", [])
        return list(self._responses.get(name, []))


def test_compare_compute_and_collect_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    # 使用真实白名单 SQL 输出列(db_time 微秒、wait_type/total_wait_us、param_name)
    runner = _FakeRunner({
        "load_10": [{"snapshot_id": 10, "db_time": 0}, {"snapshot_id": 11, "end_ts": "2026-12-04 09:00:00", "db_time": 1000000}],
        "load_20": [{"snapshot_id": 20, "db_time": 0}, {"snapshot_id": 21, "end_ts": "2026-12-04 10:00:00", "db_time": 4500000}],
        "wait_10": [{"snapshot_id": 10, "wait_type": "LOCK_EVENT", "total_wait_us": 0},
                    {"snapshot_id": 11, "wait_type": "LOCK_EVENT", "event": "transactionid", "total_wait_us": 100000}],
        "wait_20": [{"snapshot_id": 20, "wait_type": "LOCK_EVENT", "total_wait_us": 0},
                    {"snapshot_id": 21, "wait_type": "LOCK_EVENT", "event": "transactionid", "total_wait_us": 3200000}],
        "diag.sql_baseline_compare": [{
            "sql_id": "9901", "cur_calls": 500, "base_calls": 100,
            "cur_db_ms": 3500.0, "base_db_ms": 200.0, "query_sample": "UPDATE orders SET status=1 WHERE id=?",
        }],
        "change.config_diff": [{"param_name": "work_mem", "old_val": "64MB", "new_val": "16MB"}],
    })
    rep = tcompare.collect_compare(runner, cur_begin=20, cur_end=21, base_begin=10, base_end=11)
    assert rep.db_time_delta_ms == pytest.approx(3500.0)
    assert rep.db_time_ratio == pytest.approx(4.5)
    assert rep.wait_deltas[0].wait_class == "LOCK_EVENT"
    assert len(rep.config_diffs) == 1 and len(rep.evidence) >= 3
    md = tcompare.render_compare_markdown(rep)
    assert "时段对比" in md and "LOCK_EVENT" in md and "work_mem" in md

    diag_cli = _load_module("skills/gaussdb-diagnose/scripts/diagnose.py", "wp6_diagnose_cli")
    monkeypatch.setattr(diag_cli, "_resolve_runner_and_key", lambda _c, **_kw: (runner, "inst__db", None))
    led = EvidenceLedger(ledger_id="L-CMP", instance_key="inst__db", env_summary="505.2", started_at=time.time())
    lpath = save_ledger(led)
    assert diag_cli.main([
        "compare", "--cur-begin", "20", "--cur-end", "21", "--base-begin", "10", "--base-end", "11",
        "--ledger", str(lpath),
    ]) == 0
    assert "时段对比" in capsys.readouterr().out
    assert len(load_ledger(str(lpath)).items) >= 3


# ================================================================ 3. common/evidence/peer_review.py

def _high_risk_lock_case():
    led = EvidenceLedger(
        ledger_id="L-PR", instance_key="inst__db", env_summary="505.2", started_at=time.time(),
        items=(
            EvidenceItem(id="E1", source="triage", kind="measured", summary="LOCK_EVENT 82%", ts="10:01", confirmed=True),
            EvidenceItem(id="E2", source="triage", kind="measured", summary="pid=1001 持有 80 写锁，阻塞写入", objects=("pid=1001",), confirmed=True),
        ),
    )
    jdict = {
        "status": "confirmed",
        "root_cause": {
            "title": "批量入账长事务持锁未提交", "primary_object": "pid=1001",
            "app_view": "批处理未分批提交导致核心表行锁排队",
            "db_mechanism": "pid=1001 持 80 写锁阻塞业务更新",
            "evidence_ids": ["E1", "E2"],
            "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E2"]},
        },
        "kb_adoption": {"precedent_matched": False, "precedent_note": "无匹配先例"},
        "actions": [{
            "priority": "P0", "owner": "dba", "text": "评估后终止阻塞根会话 pid=1001", "target": "pid=1001",
            "evidence_ids": ["E2"], "manual": True,
            "root_cause_id": "RC1", "why": "释放排队写入需要的锁", "verify": "核对阻塞链是否消失",
            "risk": {"level": "高", "rollback_cost": "大规模回滚", "peer_review_required": True},
        }],
    }
    return led, jdict


def test_peer_review_triggers_on_high_risk_p0_and_passes_after_reviewed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    led, jdict = _high_risk_lock_case()
    lpath = save_ledger(led)
    judgment = StructuredJudgment.from_dict(jdict)
    assert needs_peer_review(judgment) is True
    cl = build_critic_checklist(led, judgment)
    assert cl.triggered and len(cl.questions) == 4 and "反例排查" in cl.render_markdown()

    diag_cli = _load_module("skills/gaussdb-diagnose/scripts/diagnose.py", "wp6_diagnose_pr")
    jf = tmp_path / "j.json"
    jf.write_text(json.dumps(jdict), encoding="utf-8")
    render = ["render", "--ledger", str(lpath), "--judgment", str(jf)]
    for flags in ([], ["--peer-reviewed"]):
        assert diag_cli.main(render + flags) == 2
        assert "gate3.action_approval" in capsys.readouterr().err
        assert load_latest(led.instance_key) is None

    jdict["actions"][0].update(kind="结束会话", executor="DBA", approval="需要且已取得")
    jf.write_text(json.dumps(jdict), encoding="utf-8")
    assert diag_cli.main(render) == 3
    review = capsys.readouterr().err
    assert "同行复核检查单" in review and "pid=1001" in review
    assert load_latest(led.instance_key) is None
    assert diag_cli.main(render + ["--peer-reviewed"]) == 0
    assert "已确证核心根因" in capsys.readouterr().out
    pack = load_latest(led.instance_key)
    assert pack and not pack.degraded
    action, = pack.judgment.actions
    assert (action.kind, action.target, action.executor, action.approval) == ("结束会话", "pid=1001", "DBA", "需要且已取得")


# ================================================================ 4. gaussdb-logparse

def test_logparse_parses_all_event_types_window_and_appends_ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    lp = _load_module("skills/gaussdb-logparse/scripts/logparse.py", "wp6_logparse")
    sample = "\n".join([
        "2026-12-04 09:00:00 ERROR: deadlock detected (old window)",
        "2026-12-04 10:02:10 ERROR: deadlock detected",
        "2026-12-04 10:03:05 ERROR: memory is temporarily unavailable",
        "2026-12-04 10:04:00 ERROR: canceling statement due to lock wait timeout",
        "2026-12-04 10:04:30 LOG: automatic vacuum of table public.orders: truncated 12 pages",
        "2026-12-04 10:05:00 LOG: duration: 1520.4 ms statement: SELECT * FROM orders",
        "2026-12-04 10:05:10 LOG: duration: 12.0 ms statement: SELECT 1",
    ])
    log_file = tmp_path / "db.log"
    log_file.write_text(sample, encoding="utf-8")

    rep = lp.parse_log_text(sample, begin="2026-12-04 10:00:00", end="2026-12-04 10:10:00")
    assert rep.counts["deadlock"] == 1
    assert rep.counts["oom"] == 1
    assert rep.counts["timeout"] == 1
    assert rep.counts["autovacuum"] == 1
    assert rep.counts["slow_log"] == 1  # 12ms < 500ms 被忽略
    assert len(rep.timeline) >= 4 and len(rep.evidence) >= 4

    led = EvidenceLedger(ledger_id="L-LOG", instance_key="inst__db", env_summary="505.2")
    lpath = save_ledger(led)
    assert lp.main([str(log_file), "--from", "2026-12-04 10:00:00", "--to", "2026-12-04 10:10:00", "--ledger", str(lpath)]) == 0
    out = capsys.readouterr().out
    assert "数据库日志解读" in out and len(out.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES
    assert len(load_ledger(str(lpath)).items) == len(rep.evidence)


# ================================================================ 5. 统一误报降噪与既有技能改造

def test_finding_triage_classifies_exempted_env_fact_small_table_and_maint_sql():
    ex = Exemption(code="VACUUM_OVERDUE", object="public.quartz_triggers", reason="队列表", source=SOURCE_SHARED, action=ACTION_EXEMPT)
    findings = [
        {"code": "VACUUM_OVERDUE", "object": "public.quartz_triggers", "evidence": "死元组 10000"},
        {"code": "VACUUM_OVERDUE", "object": "public.small_cfg", "table_bytes": 12 * 1024 * 1024, "evidence": "死元组 8000"},
        {"code": "SLOWSQL", "evidence": "CREATE INDEX CONCURRENTLY idx_ord ON orders(id) 耗时 90s"},
        {"code": "WAL_SLOT_INFO", "evidence": "复制槽 gs_roach_full 保留位置无效（restart_lsn=0/0），不保留 WAL"},
        {"code": "LOCK_BLOCKING", "evidence": "根会话 pid=1001 阻塞 20 会话"},
    ]
    triaged = finding_triage.classify_findings(findings, exemptions=[ex])
    assert len(triaged.exempted) == 1
    assert len(triaged.env_facts) == 1
    assert len(triaged.observations) == 2
    assert len(triaged.actionable) == 1
    assert triaged.actionable[0].finding["code"] == "LOCK_BLOCKING"


def test_vacuum_partition_small_table_noise_and_walslot_window_and_config_kb():
    vrules = _load_module("skills/gaussdb-vacuum/scripts/rules.py", "wp6_vrules")
    th = vrules.default_thresholds()
    settings = {"autovacuum_vacuum_threshold": "50", "autovacuum_vacuum_scale_factor": "0.2"}
    small_tbl = {"schema": "public", "table": "t_quartz", "reltuples": 1000, "n_live_tup": 1000,
                 "n_dead_tup": 10000, "table_bytes": 8 * 1024 * 1024, "last_autovacuum_age_s": 7200, "reloptions": ""}
    big_tbl = {"schema": "public", "table": "orders", "reltuples": 500000, "n_live_tup": 500000,
               "n_dead_tup": 300000, "table_bytes": 500 * 1024 * 1024, "last_autovacuum_age_s": 7200, "reloptions": ""}
    act, obs = vrules.partition_table_findings([small_tbl, big_tbl], settings, [], th)
    assert len(obs) == 1 and obs[0]["table"] == "public.t_quartz"
    assert any("public.orders" in f.evidence for f in act)
    assert not any("public.t_quartz" in f.evidence for f in act)

    wslots = _load_module("skills/gaussdb-health/scripts/walslots.py", "wp6_wslots")
    unknown_disk = wslots.estimate_slot_risk_window(2 * 1024**3)
    assert "无法只读获取 OS 磁盘剩余空间" in unknown_disk and "先确认下游" in unknown_disk
    known_disk = wslots.estimate_slot_risk_window(2 * 1024**3, wal_bytes_per_hour=1024**3, free_disk_bytes=4 * 1024**3)
    assert "4.0 小时" in known_disk and "紧急" in known_disk

    caudit = _load_module("skills/gaussdb-config/scripts/audit.py", "wp6_caudit")
    cbase = _load_module("skills/gaussdb-config/scripts/baseline.py", "wp6_cbase")
    st = {
        "statement_timeout": cbase.Setting("statement_timeout", "0", "ms", 0.0, "0", "0", "user", "default", "", ""),
        "fsync": cbase.Setting("fsync", "on", "", None, "on", "on", "sighup", "default", "", ""),
    }
    flist, _notes = caudit.audit_with_kb(st, kb_rules=[{"id": "GS-CFG-001", "param": "statement_timeout", "expected": "30000"}])
    assert any(f.code == "CFG_KB_NORM_MISMATCH" and "GS-CFG-001" in f.evidence for f in flist)
    assert not any(f.code == "CFG_NO_TIMEOUT" for f in flist)


def test_wdr_dispatch_plan_compact_appendix_and_proctune_dispatch_plan(tmp_path):
    wfollow = _load_module("skills/gaussdb-wdr/scripts/followup.py", "wp6_wfollow")
    steps = [
        wfollow.Step("WDR_TOPSQL_CPU_HEAVY", "分析热点 SQL", "python3 ../gaussdb-sqltune/scripts/sqltune.py 1001", False),
        wfollow.Step("WDR_WAIT_CLASS_SKEW", "回看历史锁", "python3 ../gaussdb-lockwait/scripts/lockwait.py --from 'a' --to 'b'", False),
        wfollow.Step("WDR_TEMP_SPILL", "分析落盘 SQL", "python3 ../gaussdb-sqltune/scripts/sqltune.py 2002", False),
    ]
    plan = wfollow.build_wdr_dispatch_plan(steps, session_handle="s1", env={"GSDB_FANOUT_MAX": "3"})
    assert plan.mode == "fanout" and len(plan.branches) == 3
    plan_off = wfollow.build_wdr_dispatch_plan(steps, session_handle="s1", env={"GSDB_FANOUT_MAX": "0"})
    assert plan_off.mode == "single"

    # WDR compact appendix 落盘测试
    mdrep = _load_module("skills/gaussdb-wdr/scripts/mdreport.py", "wp6_mdrep")
    wmod = _load_module("skills/gaussdb-wdr/scripts/model.py", "wp6_wmod")
    fake_m = type("M", (), {
        "nothing_collected": False, "conn": "db1", "target": "", "unavailable_text": "",
        "window": type("W", (), {"begin_id": 1, "begin_ts": "2026-12-04 10:00", "end_id": 2, "end_ts": "2026-12-04 10:10", "duration_min": 10.0, "scope": "node", "node": "dn1"})(),
        "overall": wmod.Severity.WARN, "driver": "锁等待", "badge": "ok", "summary": "短结论",
        "matrix": [], "load_app_view": "", "load_mechanism": "", "findings": [], "conclusion": "总结",
        "followups": [], "missing": [], "unanchored": [], "unverified": [], "kb_dropped": [],
        "sql_texts": {}, "plans": {}, "hist_plans": {},
        "raw_tables": [
            type("T", (), {"title": "Other Panoramas", "headline": "大表", "headers": ["col1", "col2"],
                           "rows": [[f"k{i}", "x" * 120] for i in range(40)], "footer": ""})(),
        ],
    })()
    compact_md = mdrep.emit_markdown(fake_m, compact_appendix=True, appendix_dir=tmp_path)
    assert "完整全景数据与 SQL/执行计划附录已落盘" in compact_md
    assert len(list(tmp_path.glob("*.md"))) == 1

    # proctune 调度计划测试
    pt = _load_module("skills/gaussdb-proctune/scripts/proctune.py", "wp6_pt")
    pe = pt.ProcEvidence(
        proc=None, structure=[], runtime_note="", gucs=[],
        embedded=[
            pt.EmbeddedStmt(10, "SELECT", "SELECT * FROM t1"),
            pt.EmbeddedStmt(25, "UPDATE", "UPDATE t2 SET x=1"),
            pt.EmbeddedStmt(30, "SELECT", "SELECT id FROM t2"),
        ],
    )
    pplan = pt.build_proctune_dispatch_plan(pe, session_handle="s1", env={"GSDB_FANOUT_MAX": "3"})
    assert pplan.mode == "fanout" and len(pplan.branches) == 2
    assert [b.stdin for b in pplan.branches] == ["SELECT * FROM t1", "SELECT id FROM t2"]
