"""独立评审一全量回归单测(对应评审报告第 7 节核心测试 #1/#2/#3/#4/#5/#9/#10)。"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import importlib.util
import pathlib
import re
import shlex
import stat
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from common import action_risk as ar  # noqa: E402
from common import io_util  # noqa: E402
from common.config import Connection  # noqa: E402
from common.env_profile import collector as ep_collector  # noqa: E402
from common.env_profile import expectations as ep_exp  # noqa: E402
from common.env_profile import parsers as ep_parsers  # noqa: E402
from common.env_profile import store as ep_store  # noqa: E402
from common.env_profile.schema import ConfigLayer, EnvFingerprint, EnvProfile, MonitorLayer, ParamLayer, VersionLayer  # noqa: E402
from common.evidence import EvidenceItem, EvidenceLedger, StructuredJudgment, validate  # noqa: E402
from common.grmp.safe_call import SafeResult  # noqa: E402
from common.kb import catalog as kbcatalog  # noqa: E402
from common.kb import env_weight as kbenv  # noqa: E402
from common.kb import query as kbquery  # noqa: E402
from common.kb import versions as kbversions  # noqa: E402
from common.memory import exemptions as mem_ex  # noqa: E402
from common.triage import compare as tcompare  # noqa: E402
from common.triage import dispatch as tdispatch  # noqa: E402
from common.triage import time_model as tmodel  # noqa: E402


# ================================================================ #1 SQL 输出列 <-> 消费者契约校验

def _extract_select_aliases(sql: str) -> Set[str]:
    """提取最外层 SELECT 列表的列别名/标识符(忽略字符串字面量),用于校验白名单 SQL 与消费者字段契约一致。"""
    # 先把单引号字符串替换成占位符,避免字面量里的 -- / () / FROM 干扰解析
    text = re.sub(r"'(?:''|[^'])*'", "''", sql)
    text = re.sub(r"--[^\n]*", "", text)
    depth = 0
    select_positions: List[int] = []
    i = 0
    low = text.lower()
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and low.startswith("select", i):
            prev_ok = i == 0 or not (low[i - 1].isalnum() or low[i - 1] == "_")
            nxt_ok = i + 6 >= len(low) or not (low[i + 6].isalnum() or low[i + 6] == "_")
            if prev_ok and nxt_ok:
                select_positions.append(i)
        i += 1
    assert select_positions, f"未找到顶层 SELECT:\n{sql}"
    chosen = select_positions[-1]
    if re.search(r"\bunion\s+all\b|\bunion\b", low):
        chosen = select_positions[0]
    start = chosen + 6
    depth = 0
    end = len(text)
    j = start
    while j < len(text):
        ch = text[j]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and (low.startswith("from", j) or low.startswith("union", j)):
            kw_len = 4 if low.startswith("from", j) else 5
            prev_ok = not (low[j - 1].isalnum() or low[j - 1] == "_")
            nxt_ok = j + kw_len >= len(low) or not (low[j + kw_len].isalnum() or low[j + kw_len] == "_")
            if prev_ok and nxt_ok:
                end = j
                break
        j += 1
    clause = text[start:end]
    items: List[str] = []
    buf: List[str] = []
    depth = 0
    for ch in clause:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            items.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        items.append("".join(buf).strip())

    cols: Set[str] = set()
    for item in items:
        item = item.rstrip("; \t\r\n")
        item = re.sub(r"^distinct\s+on\s*\([^)]*\)\s*", "", item, flags=re.I).strip()
        item = re.sub(r"^distinct\s+", "", item, flags=re.I).strip()
        m_as = re.search(r"\bAS\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*$", item, re.I)
        if m_as:
            cols.add(m_as.group(1).lower())
            continue
        item_no_cast = re.sub(r"::[a-zA-Z0-9_\[\]\s]+$", "", item).strip()
        m_tail = re.search(r"(?:^|[.\s])([a-zA-Z_][a-zA-Z0-9_]*)\s*$", item_no_cast)
        if m_tail:
            cols.add(m_tail.group(1).lower())
    return cols


def _load_yaml_sql(rel_path: str) -> str:
    data = yaml.safe_load((_ROOT / "scripts" / "registry" / rel_path).read_text(encoding="utf-8"))
    return str(data["sql"])


def test_r1_01_whitelist_sql_columns_match_consumers():
    """校验关键白名单 SQL 真实输出列与 compare/pack/action_risk/parsers 消费的列名完全一致(拦截 S1/S7/M8)。"""
    expected_contracts: Dict[str, Set[str]] = {
        "diag/xact_rollback_risk.yaml": {"pid", "sessionid", "usename", "app_name", "state", "xact_sec", "held_locks", "write_locks", "direct_waiters", "used_mem_mb"},
        "env/wdr_load_series.yaml": {"snapshot_id", "end_ts", "db_time"},
        "diag/wdr_wait_series.yaml": {"snapshot_id", "start_ts", "wait_type", "total_wait_us", "wait_cnt"},
        "change/config_diff.yaml": {"param_name", "old_val", "new_val"},
        "diag/sql_baseline_compare.yaml": {"sql_id", "cur_calls", "base_calls", "cur_db_ms", "base_db_ms", "query_sample"},
        "diag/sql_plan_drift.yaml": {"unique_query_id", "distinct_plans", "exec_cnt", "avg_ms", "max_ms", "min_ms"},
        "diag/table_impact.yaml": {"schema_name", "table_name", "total_bytes", "n_dead_tup", "index_cnt", "fk_in_cnt", "fk_out_cnt"},
        "env/fingerprint.yaml": {"version", "start_time", "in_recovery", "nondefault_guc_cnt", "guc_md5", "stats_reset"},
        "env/version_probe.yaml": {"item", "val"},
        "env/top_tables.yaml": {"schema_name", "table_name", "total_bytes", "n_live_tup", "n_dead_tup", "est_rows"},
        "env/scheduled_jobs.yaml": {"job_id", "job_name", "job_status", "is_enabled", "interval_expr", "next_run"},
        "change/recent_ddl.yaml": {"object_type", "schema_name", "object_name", "mtime"},
        "health/long_xact.yaml": {"pid", "usename", "state", "xact_age_s", "query"},
        "topsql/top_sql.yaml": {"unique_sql_id", "calls", "total_sec", "avg_ms", "query"},
    }
    for rel, required in expected_contracts.items():
        actual = _extract_select_aliases(_load_yaml_sql(rel))
        missing = required - actual
        assert not missing, f"{rel} 缺少消费者依赖列 {missing}，实际列: {sorted(actual)}"

    assert "used_mem_kb" not in _extract_select_aliases(_load_yaml_sql("diag/xact_rollback_risk.yaml"))
    r_high = ar.assess_terminate_session({"xact_sec": "10", "write_locks": "0", "used_mem_mb": "1536", "usename": "app"})
    assert r_high.level == ar.LEVEL_HIGH and "1536.0 MB" in r_high.rollback_cost

    rep = tcompare.compute_compare(
        cur_window=(20, 21),
        base_window=(10, 11),
        cur_load_rows=[{"snapshot_id": 20, "db_time": 0}, {"snapshot_id": 21, "end_ts": "2026-12-04 10:00:00", "db_time": 4000000}],
        base_load_rows=[{"snapshot_id": 10, "db_time": 0}, {"snapshot_id": 11, "end_ts": "2026-12-04 09:00:00", "db_time": 1000000}],
        cur_wait_rows=[{"snapshot_id": 20, "wait_type": "LOCK_EVENT", "total_wait_us": 0},
                       {"snapshot_id": 21, "wait_type": "LOCK_EVENT", "total_wait_us": 2500000}],
        base_wait_rows=[{"snapshot_id": 10, "wait_type": "LOCK_EVENT", "total_wait_us": 0},
                        {"snapshot_id": 11, "wait_type": "LOCK_EVENT", "total_wait_us": 500000}],
        sql_compare_rows=[],
        config_diff_rows=[{"param_name": "work_mem", "old_val": "64MB", "new_val": "16MB"}],
    )
    assert rep.db_time_delta_ms == pytest.approx(3000.0)
    assert rep.wait_deltas[0].wait_class == "LOCK_EVENT"
    assert rep.wait_deltas[0].delta_ms == pytest.approx(2000.0)
    assert rep.config_diffs[0]["param_name"] == "work_mem"


# ================================================================ #2 dispatch.py <-> 目标技能真实 argparse 联调

class _ParsedSentinel(BaseException):
    def __init__(self, ns: argparse.Namespace):
        self.ns = ns


def _assert_skill_parses_args(skill_script: pathlib.Path, argv: List[str], monkeypatch: pytest.MonkeyPatch) -> None:
    sdir = str(skill_script.parent)
    with monkeypatch.context() as mp:
        for m in list(sys.modules):
            mod = sys.modules.get(m)
            mfile = getattr(mod, "__file__", "") or ""
            if mfile and "/skills/gaussdb-" in mfile and not mfile.startswith(sdir):
                mp.delitem(sys.modules, m, raising=False)
        mp.syspath_prepend(sdir)
        mod_name = f"r1_cli_{skill_script.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, str(skill_script))
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        mp.setitem(sys.modules, mod_name, mod)
        spec.loader.exec_module(mod)

        if hasattr(mod, "build_parser"):
            ns = mod.build_parser().parse_args(argv)
            assert ns is not None
            return

        orig_parse = argparse.ArgumentParser.parse_args

        def _spy_parse(self, args=None, namespace=None):
            ns = orig_parse(self, args=args, namespace=namespace)
            raise _ParsedSentinel(ns)

        mp.setattr(argparse.ArgumentParser, "parse_args", _spy_parse)
        mp.setattr(sys, "argv", [str(skill_script), *argv])
        try:
            try:
                mod.main(argv)
            except TypeError:
                mod.main()
        except _ParsedSentinel as caught:
            assert caught.ns is not None
            return
    pytest.fail(f"{skill_script.name} 未触发 ArgumentParser.parse_args({argv})")


def test_r1_02_dispatch_branch_args_accepted_by_every_skill_parser(monkeypatch):
    """遍历 infer_candidate_branches 全部场景产出的命令行参数,用目标技能真实 argparse 校验零报错(拦截 S8)。"""
    scenarios = [
        dict(session_handle="s1", wdr_requested=True, begin_snap=10, end_snap=15, top_sql_ids=("9988",), dominant_wait_class="CPU"),
        dict(session_handle="s1", wdr_requested=True, top_sql_ids=()),
        dict(session_handle="s1", wdr_requested=True, begin_snap=10, end_snap=15, top_sql_ids=("9988",), has_kb_precedent=True),
        dict(session_handle="s1", query_text="报表变慢：SELECT amount FROM app.invoice"),
        dict(session_handle="s1", has_blocking_chain=True, dominant_wait_class="LOCK_EVENT", top_sql_ids=("4242",), has_recent_changes=True, has_kb_precedent=True, memory_pressure=True),
        dict(session_handle="s1", health_issue_count=3),
    ]
    checked = []
    for kw in scenarios:
        branches = tdispatch.infer_candidate_branches(**kw)
        plan = tdispatch.build_dispatch_plan(candidates=branches)
        for br in branches:
            rel = br.command.replace("$GSDB_SKILLS_DIR/", "")
            script_path = _ROOT / "skills" / rel
            assert script_path.is_file(), f"目标脚本不存在: {script_path}"
            command = tdispatch.branch_command(br, plan, "/tmp/ledger.json").split(" <<'", 1)[0]
            executable, *argv = shlex.split(command)[1:]
            actual_script = _ROOT / "skills" / executable.removeprefix("$GSDB_SKILLS_DIR/")
            assert "--branch-deadline" in argv
            _assert_skill_parses_args(actual_script, argv, monkeypatch)
            checked.append(br.id)
    assert len(checked) == 14 and set(checked) == {
        "B_WDR_LOAD", "B_WDR_SQL", "B_KB_NORM", "B_LOCK", "B_SQL", "B_MEM", "B_CHANGE", "B_KB",
        "B_HEALTH_WAIT", "B_HEALTH_VAC",
    }


# ================================================================ #3 子进程超慢查询退出耗时端到端测试

@pytest.mark.parametrize("mode", ["triage", "env_profile", "compare"])
def test_r1_03_subprocess_exits_promptly_after_slow_query_timeout(tmp_path, mode):
    """子进程内注入 5s 慢查询与 0.25s 超时,断言整个 Python 子进程退出总耗时 < 1.5s(拦截 S9)。"""
    script = f"""
import pathlib, sys, time
sys.path.insert(0, {str(_ROOT)!r})
from common.config import Connection
from common.env_profile import collector as ep_c
from common.env_profile.schema import EnvFingerprint
from common.triage import pack as tp, compare as tc

class SlowRunner:
    conn = None
    def run(self, name, params=None, **kw):
        time.sleep(5.0)
        return []

r = SlowRunner()
mode = {mode!r}
if mode == "triage":
    tp.collect_triage(r, kb_dir=pathlib.Path({str(tmp_path / 'nokb')!r}), detail_dir=pathlib.Path({str(tmp_path / 'd')!r}), timeout_s=0.25)
elif mode == "env_profile":
    c = Connection(name="s", type="opengauss", driver="grmp", host="127.0.0.1", port=5432, user="u", database="d")
    ep_c.collect_env_profile(r, c, fingerprint=EnvFingerprint(version_raw="openGauss 5.0.3"), timeout_s=0.25)
elif mode == "compare":
    tc.collect_compare(r, cur_begin=2, cur_end=3, base_begin=1, base_end=2, timeout_s=0.25)
"""
    t0 = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=6.0)
    elapsed = time.monotonic() - t0
    assert proc.returncode == 0, proc.stderr
    assert elapsed < 1.5, f"{mode} 子进程退出被慢线程阻塞: {elapsed:.2f}s"


# ================================================================ #4 D6 真实磁盘 KB 端到端对抗测试

def _build_real_d6_kb(tmp_path: pathlib.Path) -> pathlib.Path:
    kb = tmp_path / "kb"
    (kb / "cases").mkdir(parents=True)
    (kb / "runbooks").mkdir()
    (kb / "graph").mkdir()
    (kb / "VERSION").write_text("2026.12\n", encoding="utf-8")
    (kb / "kb.yaml").write_text("embeddings: {source: none}\n", encoding="utf-8")
    old_id = "S2-20240501-PAY-旧版调大random_page_cost"
    new_id = "S2-20251001-PAY-新版走索引不改成本参数"
    anti_id = "S2-20250601-PAY-禁止盲调内存参数反例"
    (kb / "cases" / f"{old_id}.md").write_text(f"""---
id: {old_id}
title: 旧版调大 random_page_cost 处置案例
system: PAY
occurred_at: "2024-05-01"
conclusion: 已确认
source: 故障复盘
versions: ["505.*"]
action_conditions: ["仅限夜间批量窗口"]
---
## 现场
批量查询走了全表扫描。
## 判断
成本估算偏差。
## 处置
在夜间批量窗口调整 random_page_cost 为 1.5。
""", encoding="utf-8")
    (kb / "cases" / f"{new_id}.md").write_text(f"""---
id: {new_id}
title: 新版走索引优化不改成本参数
system: PAY
occurred_at: "2025-10-01"
conclusion: 已确认
source: 故障复盘
versions: ["505.*"]
---
## 现场
批量查询走了全表扫描。
## 判断
缺少组合索引。
## 处置
通过重建组合索引解决。
""", encoding="utf-8")
    (kb / "graph" / "edges.yaml").write_text(f"""- src: {{kind: rootcause, name: 成本估算偏差}}
  rel: handled_by
  dst: {{kind: action, name: 调整 random_page_cost}}
  confidence: 1.0
  source: 故障复盘
  case: {old_id}
  valid_from: "2024-05-01"
  valid_to: "2025-10-01"
  superseded_by: {new_id}
  status: accepted
""", encoding="utf-8")
    (kb / "cases" / f"{anti_id}.md").write_text(f"""---
id: {anti_id}
title: 禁止盲调内存参数反例
system: PAY
occurred_at: "2025-06-01"
conclusion: 已确认
source: 故障复盘
versions: ["505.*"]
anti_patterns:
  - "严禁调大 shared_buffers 试图掩盖全表扫描"
---
## 现场
全表扫描引发缓冲池命中率低。
## 判断
缺少覆盖索引。
## 处置
优化慢 SQL 索引。
""", encoding="utf-8")
    (kb / "runbooks" / "RB-GUC-001.md").write_text("""---
id: RB-GUC-001
type: runbook
title: 废弃参数调整手册
source: 运维手册
topics: ["sql"]
status: superseded
superseded_by: RB-GUC-002
versions: ["505.*"]
---
## 摘要
旧方案调整 random_page_cost(已废弃)。
## 适用场景
旧方案调整 random_page_cost。
""", encoding="utf-8")
    (kb / "runbooks" / "RB-GUC-002.md").write_text("""---
id: RB-GUC-002
type: runbook
title: 特定场景 random_page_cost 评估手册
source: 运维手册
topics: ["sql"]
versions: ["505.*"]
action_conditions:
  - "仅限全 SSD 存储且经业务审批的窗口"
---
## 摘要
全 SSD 存储且经业务审批的窗口评估调整 random_page_cost。
## 适用场景
在全 SSD 存储且经业务审批的窗口评估调整 random_page_cost。
""", encoding="utf-8")
    return kb


def _disk_d6_judge(tmp_path):
    kb = _build_real_d6_kb(tmp_path)
    cat = kbcatalog.load(kb)
    prof = EnvProfile(
        instance_key="pay__db",
        fingerprint=EnvFingerprint(version_raw="PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1 build 123)"),
        version_layer=VersionLayer(product="GaussDB", major="505", patch="505.2.1", compat_mode="A"),
    )
    ledger = EvidenceLedger(
        ledger_id="L-D6", instance_key="pay__db", env_summary="505.2.1", started_at=time.time(),
        items=(
            EvidenceItem(id="E1", source="triage.time_model", kind="measured", summary="CPU 占比 80%", ts="10:02", confirmed=True),
            EvidenceItem(id="E2", source="triage.sql_delta", kind="measured", summary="orders 过滤列缺索引，全表扫描耗时 12s", objects=("orders",), confirmed=True),
        ),
    )

    def _judge(action: Dict[str, Any]):
        data = {
            "status": "confirmed",
            "root_cause": {
                "title": "慢查询导致 CPU 飙高", "app_view": "应用查询缺索引", "db_mechanism": "全表扫描",
                "primary_object": "orders", "evidence_ids": ["E1", "E2"],
                "confirm_check": {"exists_ids": ["E2"], "time_match_ids": ["E1"], "magnitude_ids": ["E1"], "chain_closed_ids": ["E2"]},
            },
            "kb_adoption": {"precedent_matched": False, "precedent_note": "已核对"},
            "actions": [{"root_cause_id": "RC1", "why": "验证替代计划", "verify": "复查扫描耗时",
                         "risk_reason": "参数会影响其他计划", **action}],
        }
        return validate(ledger, StructuredJudgment.from_dict(data), env_profile=prof, catalog=cat)

    return _judge


def test_r1_04_d6_real_disk_kb_adversarial_cases(tmp_path):
    """覆盖 S14a/S14b/M12 全部 8 个真实磁盘 KB 对抗场景。"""
    _judge = _disk_d6_judge(tmp_path)
    old_id = "S2-20240501-PAY-旧版调大random_page_cost"
    anti_id = "S2-20250601-PAY-禁止盲调内存参数反例"
    # ① 图边 superseded_by 案例必须拦截(S14a)
    r1 = _judge({"priority": "P1", "owner": "dba", "text": "评估调整 random_page_cost", "evidence_ids": ["E2"], "manual": True, "kb_ref_id": old_id, "kb_conditions": ["仅限夜间批量窗口"]})
    assert any(v.rule == "gate3.guc_d6_superseded" for v in r1.violations), r1.violations

    # ② runbook status: superseded 必须拦截(S14a)
    r2 = _judge({"priority": "P1", "owner": "dba", "text": "评估调整 random_page_cost", "evidence_ids": ["E2"], "manual": True, "kb_ref_id": "RB-GUC-001"})
    assert any(v.rule == "gate3.guc_d6_superseded" for v in r2.violations), r2.violations

    # ③ 仅在 anti_patterns 出现的反向禁止案例不得反向放行(M12)
    r3 = _judge({"priority": "P1", "owner": "dba", "text": "调大 shared_buffers", "evidence_ids": ["E2"], "manual": True, "kb_ref_id": anti_id})
    assert any(v.rule == "gate3.guc_d6_param_unrelated" for v in r3.violations), r3.violations

    # ④ 虚构无关 kb_conditions 不得绕过声明前提(M12)
    r4 = _judge({"priority": "P1", "owner": "dba", "text": "调整 random_page_cost", "evidence_ids": ["E2"], "manual": True, "kb_ref_id": "RB-GUC-002", "kb_conditions": ["随便编的条件"]})
    assert any(v.rule == "gate3.guc_d6_conditions_missing" for v in r4.violations), r4.violations

    # ⑤ 纯英文 ALTER SYSTEM SET 零 KB 引用必须拦截(S14b)
    r5 = _judge({"priority": "P1", "owner": "dba", "text": "ALTER SYSTEM SET random_page_cost = 1.1;", "evidence_ids": ["E2"], "manual": True})
    assert not r5.ok and any("guc" in v.rule for v in r5.violations), r5.violations

    # ⑥ 50 项清单外的内核 GUC (enable_double_write) 零 KB 引用必须拦截(S14b)
    r6 = _judge({"priority": "P1", "owner": "dba", "text": "建议关闭 enable_double_write 降低写入开销", "evidence_ids": ["E2"], "manual": True})
    assert not r6.ok and any("guc" in v.rule for v in r6.violations), r6.violations

    # ⑦ 「不用重启即可调大 ...」正向调参句不得被否定词误豁免(S14b)
    r7 = _judge({"priority": "P1", "owner": "dba", "text": "不用重启即可调大 random_page_cost 到 1.1", "evidence_ids": ["E2"], "manual": True})
    assert not r7.ok and any("guc" in v.rule for v in r7.violations), r7.violations

    # ⑧ 505 正常 banner(PostgreSQL 9.2.4 (GaussDB Kernel 505.2.1)) + 合规手册 + 匹配条件必须放行(M12)
    action = {"priority": "P1", "owner": "dba", "text": "参照手册在全 SSD 存储窗口评估调整 random_page_cost", "evidence_ids": ["E2"], "manual": True, "kb_ref_id": "RB-GUC-002", "kb_conditions": ["仅限全 SSD 存储且经业务审批的窗口"]}
    assert "gate3.guc_d6_target" in {v.rule for v in _judge(action).violations}
    r8 = _judge({**action, "kind": "调参数", "target": "random_page_cost", "executor": "DBA", "approval": "需要且已取得"})
    assert r8.ok, r8.violations


# ================================================================ #5 KB 检索取代与版本列表端到端测试

def test_r1_05_kb_superseded_penalized_and_version_list_filtered(tmp_path):
    """特征完全相同的现行案例 vs 图边被取代案例,断言保留 superseded 且分值 <= 0.5x;版本列表严格过滤(S10/S11/L3)。"""
    kb = tmp_path / "kb"
    (kb / "cases").mkdir(parents=True)
    (kb / "graph").mkdir()
    (kb / "VERSION").write_text("2026.12\n", encoding="utf-8")
    (kb / "kb.yaml").write_text("embeddings: {source: none}\n", encoding="utf-8")

    act_id = "S2-20251001-DEMOA-空闲事务行锁阻塞现行"
    sup_id = "S2-20241001-DEMOA-空闲事务行锁阻塞旧版"
    c503_id = "S2-20250501-DEMOA-仅503适用行锁阻塞"
    common_body = """system: DEMOA
occurred_at: "2025-10-01"
conclusion: 已确认
source: 复盘
versions: ["5.0.*", "505.*"]
dominant_wait_class: LOCK_EVENT
onset_shape: sudden
---
## 现场
order-api 空闲事务持有行锁阻塞订单更新。
## 判断
应用长事务未提交。
## 处置
排查应用长事务连接。
"""
    (kb / "cases" / f"{act_id}.md").write_text(f"---\nid: {act_id}\ntitle: 空闲事务行锁阻塞现用方案\n" + common_body, encoding="utf-8")
    (kb / "cases" / f"{sup_id}.md").write_text(f"---\nid: {sup_id}\ntitle: 空闲事务行锁阻塞旧方案\n" + common_body, encoding="utf-8")
    (kb / "cases" / f"{c503_id}.md").write_text(f"""---
id: {c503_id}
title: 仅 503 适用的行锁阻塞案例
system: DEMOA
occurred_at: "2025-10-01"
conclusion: 已确认
source: 复盘
versions: ["503"]
dominant_wait_class: LOCK_EVENT
onset_shape: sudden
---
## 现场
order-api 空闲事务持有行锁阻塞订单更新。
## 判断
应用长事务未提交。
## 处置
排查应用长事务连接。
""", encoding="utf-8")
    (kb / "graph" / "edges.yaml").write_text(f"""- src: {{kind: rootcause, name: 应用长事务未提交}}
  rel: handled_by
  dst: {{kind: action, name: 直接强杀旧方案}}
  confidence: 1.0
  source: 复盘
  case: {sup_id}
  valid_from: "2024-10-01"
  valid_to: "2025-10-01"
  superseded_by: {act_id}
  status: accepted
""", encoding="utf-8")

    # 1. 5.0.3 环境:act_id 排第一,sup_id 保留 superseded 元数据且分数 <= 0.55 * act_id
    ctx_503 = kbenv.EnvQueryContext(
        product="openGauss", version="5.0.3", system="DEMOA",
        dominant_wait_class="LOCK_EVENT", onset_shape="sudden",
        signals=("锁阻塞", "idle in transaction"), objects=("order-api",),
    )
    res_503 = kbquery.search_with_env("锁阻塞", ctx_503, kb_dir=kb)
    assert res_503.items, res_503.status
    cases_503 = {r.short_id: r for r in res_503.items[0].cases}
    assert act_id in cases_503 and sup_id in cases_503
    assert res_503.items[0].cases[0].short_id == act_id
    assert cases_503[sup_id].meta.get("superseded"), "图边取代元数据不得被特征召回抹掉"
    assert cases_503[sup_id].score <= cases_503[act_id].score * 0.55

    # 2. 7.0.0 环境:versions=["503"] 必须判 NOT_APPLICABLE 且不被召回(S11)
    assert kbversions.judge({"versions": ["503"]}, {"version": "7.0.0-RC3"}).state == kbversions.NOT_APPLICABLE
    ctx_700 = kbenv.EnvQueryContext(
        product="openGauss", version="7.0.0-RC3", system="DEMOA",
        dominant_wait_class="LOCK_EVENT", onset_shape="sudden",
        signals=("锁阻塞", "idle in transaction"), objects=("order-api",),
    )
    res_700 = kbquery.search_with_env("锁阻塞", ctx_700, kb_dir=kb)
    assert c503_id not in [r.short_id for r in res_700.items[0].cases]

    # 3. 全角逗号版本串正确分割(L3)
    assert kbversions.version_matches("503，505", "505.2") is True
    assert kbversions.version_matches("503，505", "7.0.0") is False


# ================================================================ #9 环境档案单项失败与极端边界单测

def test_r1_09_env_profile_partial_failures_and_edge_cases(tmp_path, monkeypatch):
    """覆盖 S5/S6/M3/M4/M5:单项失败不伪造结论且不覆写好缓存、C.utf8 判 False、reltuples=0 降级、线程池与超时预期、小 work_mem。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    conn = Connection(name="prod", type="opengauss", driver="grmp", host="10.0.0.9", port=5432, user="u", database="appdb")

    # 1. C.utf8 判 False 且优先取目标业务库 datcollate(S5)
    vp_res = SafeResult(script="env.version_probe", ok=True, rows=[
        {"item": "db_collate:appdb", "val": "C.utf8"},
        {"item": "db_collate:postgres", "val": "C"},
        {"item": "db_compat:appdb", "val": "A"},
    ])
    vl = ep_parsers.parse_version_layer(conn, EnvFingerprint(version_raw="openGauss 7.0.0"), vp_res, SafeResult(script="p", ok=True, rows=[]))
    assert vl.db_collate == "C.utf8" and vl.compat_mode == "A"
    like_ok, lc = ep_exp._derive_like_btree(vl, ParamLayer())
    assert like_ok is False and lc == "C.utf8"
    assert ep_exp._derive_like_btree(VersionLayer(db_collate="C"), ParamLayer())[0] is True
    assert ep_exp._derive_like_btree(VersionLayer(db_collate="POSIX"), ParamLayer())[0] is True

    # 2. 单项失败不伪造结论(S6)
    fail = SafeResult(script="x", ok=False, error="permission denied")
    pl_fail = ep_parsers.build_param_layer(fail)
    assert pl_fail.groups == {}
    cl_fail = ep_parsers.parse_config_layer(conn, fail, fail, fail, fail, fail, fail, fail)
    assert cl_fail.replication["mode"] == "unknown"
    ml_fail = ep_parsers.parse_monitor_layer(fail, fail, None, ["env.wdr_coverage:permission denied"])
    assert ml_fail.wdr["enabled"] is None and ml_fail.wdr["status"] == "unknown"

    # 3. 磁盘已有好档案,当核心采集失败时不得覆写好缓存(S6)
    good = EnvProfile(
        instance_key=ep_store.instance_key_for(conn),
        built_at=_dt.datetime.now().isoformat(timespec="seconds"),
        summary_line="prod｜openGauss 5.0.3",
        fingerprint=EnvFingerprint(version_raw="openGauss 5.0.3", guc_md5="abc123"),
        version_layer=VersionLayer(product="openGauss", major="5.0", patch="5.0.3"),
    )
    ep_store.save_profile(good)

    from common.access import QueryError

    class _AllFailRunner:
        def run(self, name, params=None, **kw):
            raise QueryError("db timeout")

    ep_collector.build_or_reuse_profile(_AllFailRunner(), conn, timeout_s=0.5)
    still_good = ep_store.load_profile(ep_store.instance_key_for(conn))
    assert still_good is not None and still_good.fingerprint.guc_md5 == "abc123"

    # 4. 缓存 TTL 过期检测(M5)
    old_prof = EnvProfile(
        instance_key="k",
        built_at=(_dt.datetime.now() - _dt.timedelta(hours=30)).isoformat(timespec="seconds"),
    )
    assert ep_store.is_expired(old_prof, ttl_s=3600) is True
    assert ep_store.is_expired(good, ttl_s=3600) is False

    # 5. reltuples=0 vs n_live_tup=5000 + enable_thread_pool=on + session_timeout>0 + work_mem=512kB(M3/M4)
    st_ok = SafeResult(script="config.settings", ok=True, rows=[
        {"name": "autovacuum_vacuum_threshold", "setting": "50"},
        {"name": "autovacuum_vacuum_scale_factor", "setting": "0.2"},
        {"name": "max_connections", "setting": "500"},
        {"name": "enable_thread_pool", "setting": "on"},
        {"name": "thread_pool_attr", "setting": "16,2,(nobind)"},
        {"name": "idle_in_transaction_session_timeout", "setting": "0", "unit": "ms"},
        {"name": "session_timeout", "setting": "600", "unit": "s"},
        {"name": "work_mem", "setting": "512", "unit": "kB"},
    ])
    pl_ok = ep_parsers.build_param_layer(st_ok)
    cl_tbl = ConfigLayer(top_tables=({"schema": "app", "table": "t1", "n_live_tup": 5000, "est_rows": 0, "reloptions": ""},))
    be = ep_exp.derive_expectations(vl, pl_ok, cl_tbl, ml_fail)
    assert be.conn_queue_threshold == 16
    assert "session_timeout" in be.lock_wait_behavior
    assert be.autovacuum_triggers[0].trigger_dead_tup == 50  # 按 est_rows(reltuples)=0 计算
    assert be.sort_spill_threshold_mb == pytest.approx(0.5)
    summary_md = ep_parsers.format_login_summary(EnvProfile(
        instance_key="k", summary_line="prod｜openGauss 7.0.0",
        version_layer=vl, param_layer=pl_ok, config_layer=cl_tbl, monitor_layer=ml_fail, expectations=be,
    ))
    assert "512KB" in summary_md and "0MB" not in summary_md


# ================================================================ #10 阶跃拐点、并发原子写与坏豁免告警

def test_r1_10_onset_step_atomic_write_0600_and_bad_exemption_warn(tmp_path, capsys):
    """覆盖 M6/M9/M15:阶跃曲线判 sudden、多线程原子写 0600 无残留、坏共享豁免 YAML 打 stderr 告警。"""
    shape, onset_ts, ratio = tmodel.detect_onset_shape([
        ("2026-12-04 09:00:00", 100.0),
        ("2026-12-04 09:10:00", 500.0),
        ("2026-12-04 09:20:00", 500.0),
        ("2026-12-04 09:30:00", 500.0),
        ("2026-12-04 09:40:00", 500.0),
    ])
    assert shape == "sudden" and onset_ts == "2026-12-04 09:10:00" and ratio >= 4.5

    target = tmp_path / "state" / "concurrent.json"
    errs: List[Exception] = []

    def _w(i: int) -> None:
        try:
            for j in range(10):
                io_util.atomic_write_0600(target, f'{{"w": {i}, "j": {j}}}')
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for f in [pool.submit(_w, i) for i in range(8)]:
            f.result()
    assert errs == []
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(target.parent.glob("*.tmp")) == []

    kb = tmp_path / "bad_kb"
    (kb / "exemptions").mkdir(parents=True)
    (kb / "exemptions" / "shared.yaml").write_text("exemptions: [\nbad_yaml: :::", encoding="utf-8")
    loaded = mem_ex.load_shared_exemptions(kb)
    assert list(loaded) == []
    err_txt = capsys.readouterr().err
    assert "共享豁免文件" in err_txt and "解析失败" in err_txt
