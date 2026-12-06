"""v1.6.0 新增 20 条只读白名单的单项降级与失败兜底单测(D4.1 / D4.4)。

钉住四件事:
  1. 20 条新脚本全部在 registry 中可加载、readonly=True、执行库划分准确(16 postgres + 4 appbusiness)、
     全部被技能代码调用(交付与自检都会纳管);
  2. 20 条中任意一条执行报 QueryError 或超时时,对应技能封装返回 SafeResult(ok=False) 而不抛异常,
     批量采集中单条失败不影响其余条目;
  3. 20 条中任意一条在中间件未登记时,经 stale.Guard 识别为 MISSING 且归属 scripts-delta-20261204.sql,
     SafeResult 保留 stale_finding 供报告开头展示「白名单没对齐」;
  4. 调用方契约错误(ParamError)不被 safe_run 静默吞掉,确保参数写错立刻暴露。
"""
from __future__ import annotations

import importlib.util
import pathlib
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT))

from common.grmp import routing, stale  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.placeholder import ParamError  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.safe_call import (  # noqa: E402
    SafeResult,
    collect_stale_findings,
    format_unavailable,
    safe_run,
)


def _load_module(name: str, rel_path: str):
    path = _AGENT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


env_queries = _load_module("v160_env_queries", "skills/gaussdb-login/scripts/env_queries.py")
root_clues = _load_module("v160_root_clues", "skills/gaussdb-lockwait/scripts/root_clues.py")
diag_queries = _load_module("v160_diag_queries", "skills/gaussdb-health/scripts/diag_queries.py")
selfcheck = _load_module("v160_selfcheck", "skills/gaussdb-login/scripts/selfcheck.py")

NEW_20_CALLS = {
    "login.account_privs": lambda r: env_queries.fetch_account_privs(r),
    "env.version_probe": lambda r: env_queries.fetch_version_probe(r),
    "env.fingerprint": lambda r: env_queries.fetch_fingerprint(r),
    "env.os_runtime": lambda r: env_queries.fetch_os_runtime(r),
    "env.top_tables": lambda r: env_queries.fetch_top_tables(r, limit=20),
    "env.app_connections": lambda r: env_queries.fetch_app_connections(r, limit=50),
    "env.scheduled_jobs": lambda r: env_queries.fetch_scheduled_jobs(r, limit=50),
    "env.obs_coverage": lambda r: env_queries.fetch_obs_coverage(r),
    "env.wdr_coverage": lambda r: env_queries.fetch_wdr_coverage(r),
    "env.wdr_load_series": lambda r: env_queries.fetch_wdr_load_series(r, 1, 2),
    "diag.wdr_wait_series": lambda r: diag_queries.fetch_wdr_wait_series(r, 1, 2),
    "diag.sql_plan_drift": lambda r: diag_queries.fetch_sql_plan_drift(r, "2026-12-04 00:00:00", "2026-12-04 01:00:00", 20),
    "diag.sql_baseline_compare": lambda r: diag_queries.fetch_sql_baseline_compare(r, 3, 4, 1, 2, 20),
    "lockwait.root_clues": lambda r: root_clues.fetch_root_clues(r, 12345, limit=20),
    "change.recent_ddl": lambda r: diag_queries.fetch_recent_ddl(r, hours=24, limit=50),
    "change.recent_stats": lambda r: diag_queries.fetch_recent_stats(r, hours=24, limit=50),
    "change.config_diff": lambda r: diag_queries.fetch_config_diff(r, 1, 2),
    "diag.table_impact": lambda r: diag_queries.fetch_table_impact(r, ["orders", "customers"]),
    "diag.xact_rollback_risk": lambda r: diag_queries.fetch_xact_rollback_risk(r, 12345),
    "emergency.snapshot_capture": lambda r: diag_queries.capture_emergency_snapshot(r, limit=50),
}

EXPECTED_APPBUSINESS = frozenset({
    "env.top_tables",
    "change.recent_ddl",
    "change.recent_stats",
    "diag.table_impact",
})


class _Client:
    def __init__(self, unregistered=()):
        self._unreg = set(unregistered)

    def registered(self, name: str) -> bool:
        return name not in self._unreg


class _FakeRunner:
    def __init__(self, *, fail_map=None, rows_map=None, unregistered=()):
        self.client = _Client(unregistered)
        self._fail_map = dict(fail_map or {})
        self._rows_map = dict(rows_map or {})
        self.calls = []

    def run(self, script: str, values=None):
        self.calls.append((script, dict(values or {})))
        if script in self._fail_map:
            raise self._fail_map[script]
        return self._rows_map.get(script, [{"ok": "1"}])


def test_all_20_new_scripts_registered_readonly_and_referenced_by_skills():
    reg = Registry()
    used = selfcheck.used_names(reg)
    assert len(NEW_20_CALLS) == 20
    for name in sorted(NEW_20_CALLS):
        rec = reg.find(name)
        assert rec.readonly is True, name
        want_db = routing.APPBUSINESS if name in EXPECTED_APPBUSINESS else routing.POSTGRES
        assert rec.database_type == want_db, name
        assert name in used, "%s 未被任何技能 .py 引用" % name


@pytest.mark.parametrize("script", sorted(NEW_20_CALLS))
def test_each_new_script_degrades_cleanly_on_query_error(script):
    """每一条新增 SQL 执行失败时都必须单项降级,不得抛出异常中断流程。"""
    runner = _FakeRunner(fail_map={script: QueryError("permission denied for %s" % script)})
    res = NEW_20_CALLS[script](runner)
    assert isinstance(res, SafeResult)
    assert res.script == script
    assert res.ok is False
    assert res.rows == ()
    assert "permission denied" in res.error
    assert res.is_stale is False


@pytest.mark.parametrize("script", sorted(NEW_20_CALLS))
def test_each_new_script_degrades_cleanly_on_timeout(script):
    """每一条新增 SQL 超时时都必须单项降级,保留超时原因。"""
    runner = _FakeRunner(fail_map={script: TimeoutError("statement timeout")})
    res = NEW_20_CALLS[script](runner)
    assert res.ok is False
    assert res.script == script
    assert "statement timeout" in res.error


@pytest.mark.parametrize("script", sorted(NEW_20_CALLS))
def test_each_new_script_surfaces_missing_delta_through_guard(script):
    """中间件未导入 20261204 增量时,20 条均能降级并准确指向 scripts-delta-20261204.sql。"""
    guard = stale.Guard(_FakeRunner(unregistered={script}))
    res = NEW_20_CALLS[script](guard)
    assert res.ok is False
    assert res.is_stale is True
    assert res.stale_finding is not None
    assert res.stale_finding.script == script
    assert res.stale_finding.kind == stale.MISSING
    assert stale.delta_of(res.stale_finding) == "scripts-delta-20261204.sql"


@pytest.mark.parametrize("script", sorted(NEW_20_CALLS))
def test_each_new_script_succeeds_and_returns_immutable_rows(script):
    runner = _FakeRunner(rows_map={script: [{"k": "v"}]})
    res = NEW_20_CALLS[script](runner)
    assert res.ok is True
    assert res.script == script
    assert res.rows == ({"k": "v"},)
    assert res.to_dict()["row_count"] == 1


def test_collect_env_bundle_isolates_single_failure():
    """批量环境采集中单条失败时,其余 9 项照常成功,降级清单只列出失败项。"""
    runner = stale.Guard(_FakeRunner(
        fail_map={"env.scheduled_jobs": QueryError("pg_job permission denied")},
        unregistered={"env.os_runtime"},
    ))
    bundle = env_queries.collect_env_bundle(runner, limit=10, wdr_enabled=True, begin_snap=1, end_snap=2)
    assert len(bundle) == 10
    assert bundle["env.scheduled_jobs"].ok is False
    assert bundle["env.os_runtime"].ok is False and bundle["env.os_runtime"].is_stale is True
    ok_scripts = [k for k, v in bundle.items() if v.ok]
    assert len(ok_scripts) == 8
    findings = collect_stale_findings(bundle.values())
    assert [f.script for f in findings] == ["env.os_runtime"]
    notes = format_unavailable(bundle.values())
    assert any("env.scheduled_jobs" in line for line in notes)
    assert any("env.os_runtime" in line for line in notes)


def test_skip_reason_and_empty_table_names_do_not_call_runner():
    runner = _FakeRunner()
    wdr = env_queries.fetch_wdr_coverage(runner, wdr_enabled=False)
    assert wdr.ok is False and "enable_wdr_snapshot=off" in wdr.skipped_reason
    tbl = diag_queries.fetch_table_impact(runner, [])
    assert tbl.ok is False and "未提供" in tbl.skipped_reason
    assert runner.calls == []


def test_contract_errors_are_not_swallowed_by_safe_run():
    """ParamError 等调用契约缺陷必须穿透 safe_run,不能被静默降级。"""
    runner = _FakeRunner(fail_map={"env.top_tables": ParamError("bad limit")})
    with pytest.raises(ParamError):
        safe_run(runner, "env.top_tables", {"limit": "not-an-int"})
