"""v1.7.0 巡检新增的四条白名单 SQL,与接上它们的技能代码、巡检分级入口(finding_triage)。

四条:diag.asp_wait_series、diag.asp_sql_series、diag.stmt_hist_series(拐点定位的分钟级序列),
health.archive_status(归档进度)。钉住:
  1. 能加载、只读、执行库是 postgres(gs_asp / statement_history / 系统视图都只在 postgres 库可查),不在业务库路由表里;
  2. 占位符都声明了、DateTime 由作者写引号、参数类型能过校验,不合法的取值在渲染前就被拒;
  3. 输出列能离线认出来(不用 WITH),列名唯一、没有无名列 —— 白名单对齐检查(stale)能核对缺列;
  4. 每条都被技能 .py 按全名引用(交付守卫);封装在执行失败、超时、没登记时单项降级;
  5. 归档进度只在 archive_mode = on 时查,没开归档时这一维与原来一字不差;
  6. 巡检分级:四桶 → P 级上限,长期如此的降为观察项,基线快照里记的是需处理的发现代码。
"""
import importlib.util
import pathlib
import re
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
# 几个技能都有同名模块(model / util ……):先清掉别的测试留下的,再按健康检查的目录导入(写法同 test_health_walslots_units)
for _m in ("model", "thresholds", "util", "archstatus"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_AGENT / "skills" / "gaussdb-health" / "scripts"))
sys.path.insert(0, str(_AGENT))

from common import finding_triage as ftri  # noqa: E402
from common.finding import Finding, Severity  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.columns import check_columns  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402
from common.grmp.placeholder import ParamError, extract_placeholders, render  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from common.memory.store import BaselineSnapshot  # noqa: E402

import archstatus  # noqa: E402
from model import DIM_LOGS, DimResult  # noqa: E402


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, _AGENT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


diag_queries = _load_module("v170_diag_queries", "skills/gaussdb-health/scripts/diag_queries.py")
selfcheck = _load_module("v170_selfcheck", "skills/gaussdb-login/scripts/selfcheck.py")

REG = Registry()
WINDOW = {"begin_time": "2026-12-11 09:00:00", "end_time": "2026-12-11 10:00:00"}
NEW = {
    "diag.asp_wait_series": (dict(WINDOW, limit="2000"),
                             ("minute_ts", "wait_event", "sample_rows", "sample_points", "avg_active")),
    "diag.asp_sql_series": (dict(WINDOW, top="10", limit="2000"),
                            ("minute_ts", "sql_id", "sample_rows", "sample_points", "avg_active", "query_sample")),
    "diag.stmt_hist_series": (dict(WINDOW, limit="2000"),
                              ("minute_ts", "stmt_cnt", "slow_cnt", "avg_ms", "total_ms", "cpu_ms", "io_ms", "lock_ms")),
    "health.archive_status": ({}, ("node_name", "archive_node", "archive_lsn", "current_lsn", "lag_bytes",
                                   "force_recycle_warn", "now")),
}
CALLS = {
    "diag.asp_wait_series": lambda r: diag_queries.fetch_asp_wait_series(r, WINDOW["begin_time"], WINDOW["end_time"]),
    "diag.asp_sql_series": lambda r: diag_queries.fetch_asp_sql_series(r, WINDOW["begin_time"], WINDOW["end_time"]),
    "diag.stmt_hist_series": lambda r: diag_queries.fetch_stmt_hist_series(r, WINDOW["begin_time"], WINDOW["end_time"]),
}
_WRITE = re.compile(r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|VACUUM|ANALYZE|COPY)\b", re.I)


class _Client:
    def __init__(self, unregistered=()):
        self._unreg = set(unregistered)

    def registered(self, name):
        return name not in self._unreg


class FakeRunner:
    def __init__(self, rows=None, fail=None, unregistered=()):
        self.client = _Client(unregistered)
        self.rows, self.fail, self.calls = dict(rows or {}), dict(fail or {}), []

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if script in self.fail:
            raise self.fail[script]
        return self.rows.get(script, [])


# ---------------------------------------------------------------- 登记

@pytest.mark.parametrize("name", sorted(NEW))
def test_registered_readonly_on_postgres_and_referenced_by_skills(name):
    rec = REG.find(name)
    assert rec.readonly is True
    assert rec.database_type == routing.POSTGRES and name not in routing.BUSINESS_DB_SCRIPTS
    assert name in selfcheck.used_names(REG), "%s 没有被任何技能 .py 按全名引用" % name
    assert not _WRITE.search(rec.script_content)


@pytest.mark.parametrize("name", sorted(NEW))
def test_placeholders_declared_and_render_with_valid_values(name):
    rec = REG.find(name)
    values, _cols = NEW[name]
    assert sorted(extract_placeholders(rec.script_content)) == sorted(p.key for p in rec.params) == sorted(values)
    sql = render(rec.script_content, rec.params, values, Settings())
    assert "{{" not in sql
    for p in rec.params:
        if p.type.upper() == "DATETIME":                                       # DateTime 由作者写引号(placeholder.py)
            assert re.search(r"'\{\{%s\}\}'" % p.key, rec.script_content), p.key


@pytest.mark.parametrize("name, key, bad", [
    ("diag.asp_wait_series", "begin_time", "2026-12-11'; DROP TABLE x; --"),
    ("diag.asp_sql_series", "top", "10 OR 1=1"),
    ("diag.stmt_hist_series", "limit", "-1; SELECT 1"),
])
def test_bad_values_are_refused_before_rendering(name, key, bad):
    rec = REG.find(name)
    values = dict(NEW[name][0], **{key: bad})
    with pytest.raises(ParamError):
        render(rec.script_content, rec.params, values, Settings())


@pytest.mark.parametrize("name", sorted(NEW))
def test_output_columns_are_recognised_offline_and_unique(name):
    cols = stale.expected_columns(name)
    assert cols == NEW[name][1]
    check_columns(list(cols), name)


# ---------------------------------------------------------------- 封装的降级

@pytest.mark.parametrize("script", sorted(CALLS))
def test_wrappers_pass_window_and_limits(script):
    runner = FakeRunner(rows={script: [{"minute_ts": "2026-12-11 09:00:00"}]})
    res = CALLS[script](runner)
    assert res.ok and res.rows == ({"minute_ts": "2026-12-11 09:00:00"},)
    sent = runner.calls[0][1]
    assert sent["begin_time"] == WINDOW["begin_time"] and sent["limit"] == diag_queries.SERIES_ROW_LIMIT
    assert script in diag_queries.DIAG_SCRIPTS


@pytest.mark.parametrize("script", sorted(CALLS))
@pytest.mark.parametrize("exc", [QueryError("permission denied"), TimeoutError("statement timeout")])
def test_wrappers_degrade_on_failure(script, exc):
    res = CALLS[script](FakeRunner(fail={script: exc}))
    assert res.ok is False and res.rows == () and str(exc) in res.error


@pytest.mark.parametrize("script", sorted(CALLS))
def test_wrappers_surface_unregistered_script(script):
    res = CALLS[script](stale.Guard(FakeRunner(unregistered={script})))
    assert res.ok is False and res.is_stale and res.stale_finding.kind == stale.MISSING


# ---------------------------------------------------------------- 归档进度

ARCH_ROW = {"node_name": "dn_6001", "archive_node": "dn_6001", "archive_lsn": "0/5000000", "current_lsn": "3/0",
            "lag_bytes": str(12 << 30), "force_recycle_warn": "0", "now": "2026-12-11 10:00:00"}


def _dim():
    return DimResult(dimension=DIM_LOGS, available=True, headers=["指标", "值"])


@pytest.mark.parametrize("mode", ["off", "", "未知", None])
def test_archive_status_is_not_queried_when_archiving_is_off(mode):
    runner, d = FakeRunner(), _dim()
    assert archstatus.collect_into(runner, d, mode) == 0
    assert runner.calls == [] and d.rows == [] and d.findings == [] and d.env_notes == []


def test_archive_lag_and_force_recycle_are_findings():
    rows = [ARCH_ROW, dict(ARCH_ROW, node_name="dn_6002", lag_bytes="1024", force_recycle_warn="1")]
    d = _dim()
    assert archstatus.collect_into(FakeRunner(rows={archstatus.SCRIPT: rows}), d, "on") == 2
    codes = [(f.code, f.severity) for f in d.findings]
    assert codes == [("ARCHIVE_LAG", Severity.WARN), ("ARCHIVE_FORCE_RECYCLE", Severity.CRITICAL)]
    assert d.rows[0][0] == "归档进度 dn_6001" and "12.0G" in d.rows[0][1]
    assert "已有日志因归档跟不上被强制回收" in d.rows[1][1]


def test_archive_status_failure_is_an_env_note_not_a_risk():
    d = _dim()
    runner = FakeRunner(fail={archstatus.SCRIPT: QueryError("relation gs_global_archive_status does not exist")})
    assert archstatus.collect_into(runner, d, "on") == 0
    assert d.findings == [] and d.rows == []
    assert d.env_notes and "归档进度:未取得" in d.env_notes[0] and "主 DN" in d.env_notes[0]


def test_archive_status_unregistered_is_left_to_the_whitelist_section():
    d = _dim()
    guard = stale.Guard(FakeRunner(unregistered={archstatus.SCRIPT}))
    assert archstatus.collect_into(guard, d, "on") == 0
    assert d.env_notes == [] and d.findings == []


def test_unknown_lag_is_shown_but_not_judged():
    d = _dim()
    archstatus.collect_into(FakeRunner(rows={archstatus.SCRIPT: [dict(ARCH_ROW, lag_bytes=None)]}), d, "on")
    assert d.findings == [] and "算不出" in d.rows[0][1]


# ---------------------------------------------------------------- 巡检分级(finding_triage)

def _f(code, sev=Severity.WARN, evidence="x"):
    return Finding("dim", code, sev, "m", "1", "0", evidence)


def test_buckets_cap_the_inspection_level():
    grades = ftri.grade_for_inspection([
        _f("LOCK_WAIT_LONG", Severity.CRITICAL),
        _f("WAL_SLOT_INACTIVE", Severity.CRITICAL, "保留位置无效,不保留 WAL"),
        _f("SLOWSQL_TOP", Severity.CRITICAL, "CREATE INDEX idx ON t(c)"),
        _f("XACT_IDLE", Severity.NOTICE),
    ])
    got = [(g.code, g.bucket, g.level) for g in grades]
    assert got == [("LOCK_WAIT_LONG", ftri.BUCKET_ACTIONABLE, "P0"), ("WAL_SLOT_INACTIVE", ftri.BUCKET_ENV_FACT, "none"),
                   ("SLOWSQL_TOP", ftri.BUCKET_OBSERVATION, "P2"), ("XACT_IDLE", ftri.BUCKET_ACTIONABLE, "P2")]
    assert ftri.grading_dict(grades)["top_level"] == "P0"


def test_long_standing_findings_become_observations():
    grades = ftri.grade_for_inspection([_f("CONN_HIGH", Severity.CRITICAL)], persistent_codes=["conn_high"])
    assert (grades[0].bucket, grades[0].level) == (ftri.BUCKET_OBSERVATION, "P2")
    assert "长期如此" in grades[0].note


def test_baseline_round_trip_needs_enough_history():
    metrics = ftri.baseline_metrics(ftri.grade_for_inspection([_f("CONN_HIGH"), _f("WAL_SLOT_INACTIVE", evidence="单机部署")]))
    assert metrics == {ftri.BASELINE_CODES_KEY: ["CONN_HIGH"]}
    snaps = [BaselineSnapshot(captured_at="t%d" % i, metrics=metrics) for i in range(ftri.PERSISTENT_MIN_RUNS)]
    assert ftri.persistent_codes_from(snaps) == ("CONN_HIGH",)
    assert ftri.persistent_codes_from(snaps[:-1]) == ()
    mixed = snaps[:-1] + [BaselineSnapshot(captured_at="t9", metrics={ftri.BASELINE_CODES_KEY: []})]
    assert ftri.persistent_codes_from(mixed) == ()


@pytest.mark.parametrize("severity, level", [(3, "P0"), (2, "P1"), (1, "P2"), (0, "none"), ("WARN", "P1"),
                                             ("Severity.CRITICAL", "P0"), ("奇怪", "P2")])
def test_severity_to_level(severity, level):
    assert ftri.severity_level({"severity": severity}) == level


def test_cap_level_rejects_unknown_levels():
    assert ftri.cap_level("P0", "P2") == "P2" and ftri.cap_level("P2", "P0") == "P2"
    with pytest.raises(ValueError):
        ftri.cap_level("P5", "P0")


def test_runtime_classification_is_unchanged():
    triaged = ftri.classify_findings([_f("LOCK_WAIT_LONG"), _f("WAL_SLOT_INACTIVE", evidence="单机部署")])
    assert [c.finding.code for c in triaged.actionable] == ["LOCK_WAIT_LONG"]
    assert [c.finding.code for c in triaged.env_facts] == ["WAL_SLOT_INACTIVE"]
