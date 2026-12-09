"""WP2 环境深挖、行为预期推导、指纹缓存与登录集成单测。"""
from __future__ import annotations

import dataclasses
import importlib.util
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_LOGIN_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.path.insert(0, str(_ROOT))

from common import env_profile, session  # noqa: E402
from common.config import Connection  # noqa: E402
from common.env_profile import collector, expectations, parsers, schema, store  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402


def _conn(db: str = "orderdb", ip: str = "192.0.2.10", compat: str = "A") -> Connection:
    return Connection(
        name="192-0-2-10-%s" % db, type="gaussdb", host="127.0.0.1", port=8769,
        database=db, user="grmp", driver="grmp", data_ip=ip, app="api",
        route_db=db if db != "postgres" else "", compat=compat, lctn="0",
    )


def _sample_rows(ver: str = "openGauss 7.0.0-RC3 build f08516a2", collate: str = "en_US.utf8", guc_md5: str = "aaa111"):
    return {
        "env.fingerprint": [{
            "version": "PostgreSQL 9.2.4 (%s) compiled on linux" % ver,
            "start_time": "2026-12-04 01:00:00",
            "in_recovery": "0",
            "nondefault_guc_cnt": "42",
            "guc_md5": guc_md5,
            "stats_reset": "2026-12-01 00:00:00",
        }],
        "env.version_probe": [
            {"item": "version", "val": "PostgreSQL 9.2.4 (%s)" % ver},
            {"item": "in_recovery", "val": "0"},
            {"item": "rel:pg_catalog.pg_object", "val": "r"},
            {"item": "rel:dbe_perf.os_runtime", "val": "v"},
            *(
                [{"item": "col:pg_catalog.pg_stat_user_tables.last_idx_scan", "val": "1"},
                 {"item": "col:dbe_perf.statement.net_trans_time", "val": "1"}]
                if "7.0" in ver else []
            ),
        ],
        "login.account_privs": [{
            "rolname": "gaussdb", "is_super": "0", "is_sysadmin": "1", "is_monadmin": "1",
            "is_opradmin": "0", "is_auditadmin": "0", "is_replication": "0",
            "can_dbe_perf": "1", "can_snapshot": "1", "member_of": "gs_role_signal_backend",
        }],
        "config.settings": [
            {"name": "shared_buffers", "setting": "32768", "unit": "8kB", "boot_val": "4096", "source": "configuration file", "context": "postmaster"},
            {"name": "work_mem", "setting": "65536", "unit": "kB", "boot_val": "65536", "source": "default", "context": "user"},
            {"name": "max_connections", "setting": "200", "unit": "", "boot_val": "200", "source": "default", "context": "postmaster"},
            {"name": "autovacuum", "setting": "on", "unit": "", "boot_val": "on", "source": "default", "context": "sighup"},
            {"name": "autovacuum_vacuum_threshold", "setting": "50", "unit": "", "boot_val": "50", "source": "default", "context": "sighup"},
            {"name": "autovacuum_vacuum_scale_factor", "setting": "0.2", "unit": "", "boot_val": "0.2", "source": "default", "context": "sighup"},
            {"name": "lockwait_timeout", "setting": "1200000", "unit": "ms", "boot_val": "1200000", "source": "default", "context": "user"},
            {"name": "idle_in_transaction_session_timeout", "setting": "0", "unit": "ms", "boot_val": "0", "source": "default", "context": "user"},
            {"name": "lc_collate", "setting": collate, "unit": "", "boot_val": collate, "source": "override", "context": "internal"},
            {"name": "enable_wdr_snapshot", "setting": "on", "unit": "", "boot_val": "off", "source": "configuration file", "context": "sighup"},
            {"name": "enable_stmt_track", "setting": "on", "unit": "", "boot_val": "on", "source": "default", "context": "sighup"},
            {"name": "enable_asp", "setting": "on", "unit": "", "boot_val": "on", "source": "default", "context": "sighup"},
        ],
        "env.os_runtime": [
            {"name": "NUM_CPUS", "value": "16"},
            {"name": "PHYSICAL_MEMORY_BYTES", "value": str(32 * (1024 ** 3))},
            {"name": "LOAD", "value": "1.25"},
        ],
        "health.replication": [],
        "health.wal_slots": [],
        "health.storage": [{"kind": "database", "name": "orderdb", "bytes": str(1024 ** 3)}],
        "env.top_tables": [
            {"schema_name": "app", "table_name": "orders", "total_bytes": "536870912",
             "n_live_tup": "2000000", "n_dead_tup": "1000", "reloptions": ""},
            {"schema_name": "app", "table_name": "queue_job", "total_bytes": "1048576",
             "n_live_tup": "10000", "n_dead_tup": "8000",
             "reloptions": "autovacuum_vacuum_threshold=50000,autovacuum_vacuum_scale_factor=0.05"},
        ],
        "env.app_connections": [
            {"datname": "orderdb", "usename": "app", "app_name": "order-api", "client_ip": "192.0.2.20", "state": "idle", "conn_cnt": "8"},
        ],
        "env.scheduled_jobs": [],
        "env.obs_coverage": [
            {"src": "statement_history", "row_cnt": "500", "earliest": "2026-12-03 00:00:00", "latest": "2026-12-04 08:00:00"},
            {"src": "gs_asp", "row_cnt": "1200", "earliest": "2026-12-03 00:00:00", "latest": "2026-12-04 08:00:00"},
        ],
        "env.wdr_coverage": [{
            "total_snaps": "3", "min_snap_id": "1", "max_snap_id": "3",
            "earliest_ts": "2026-12-04 06:00:00", "latest_ts": "2026-12-04 08:00:00",
            "snaps_24h": "3", "snaps_7d": "3",
        }],
        "env.wdr_load_series": [
            {"snapshot_id": "1", "start_ts": "2026-12-04 06:00:00", "end_ts": "2026-12-04 06:10:00",
             "db_time": "1000000", "cpu_time": "500000", "data_io_time": "100000", "xact_commit": "100", "xact_rollback": "0"},
            {"snapshot_id": "2", "start_ts": "2026-12-04 06:10:00", "end_ts": "2026-12-04 06:20:00",
             "db_time": "61000000", "cpu_time": "30500000", "data_io_time": "6100000", "xact_commit": "6100", "xact_rollback": "0"},
            {"snapshot_id": "3", "start_ts": "2026-12-04 06:20:00", "end_ts": "2026-12-04 06:30:00",
             "db_time": "181000000", "cpu_time": "90500000", "data_io_time": "18100000", "xact_commit": "18100", "xact_rollback": "0"},
        ],
        "change.recent_ddl": [{"object_type": "r", "schema_name": "app", "object_name": "orders"}],
        "change.recent_stats": [{"schema_name": "app", "table_name": "orders"}],
    }


class _FakeRunner:
    def __init__(self, data=None, *, fail=None, delay=None):
        self.data = dict(data or {})
        self.fail = dict(fail or {})
        self.delay = dict(delay or {})
        self.calls = []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in self.delay:
            time.sleep(self.delay[script])
        if script in self.fail:
            raise self.fail[script]
        return list(self.data.get(script, []))


# ---------------------------------------------------------------- 1. Schema 与持久化

def test_schema_round_trip_and_immutability():
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn())
    restored = schema.EnvProfile.from_dict(p.to_dict())
    assert restored == p
    assert "openGauss 5.0.3 / 7.0.0-RC3" in p.version_layer.verified_on
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.summary_line = "mutated"  # type: ignore[misc]


def test_account_privs_brief_label_formats_roles_and_schemas():
    admin = schema.AccountPrivs(rolname="gaussdb", sysadmin=True, monadmin=True, can_dbe_perf=True, can_snapshot=True)
    assert "sysadmin/monadmin" in admin.brief_label() and "dbe_perf、snapshot" in admin.brief_label()
    plain = schema.AccountPrivs(rolname="app_ro")
    assert "普通账号" in plain.brief_label() and "无系统视图授权" in plain.brief_label()


def test_store_saves_0600_and_isolates_databases(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    p1 = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn("orderdb"))
    p2 = collector.collect_env_profile(_FakeRunner(_sample_rows(guc_md5="bbb222")), _conn("paydb"))
    path1 = store.save_profile(p1)
    path2 = store.save_profile(p2)
    assert path1 is not None and path2 is not None and path1 != path2
    assert oct(path1.stat().st_mode & 0o777) == "0o600"
    assert store.load_profile(p1.instance_key) == p1
    assert store.load_profile(p2.instance_key) == p2
    assert store.delete_profile(p1.instance_key) is True
    assert store.load_profile(p1.instance_key) is None


def test_store_rejects_corrupt_or_mismatched_schema_version(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    p = store.profile_path("bad")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{broken json", encoding="utf-8")
    assert store.load_profile("bad") is None
    p.write_text('{"schema_version": "0.1", "instance_key": "bad"}', encoding="utf-8")
    assert store.load_profile("bad") is None


def test_store_writes_nothing_without_state_dir(tmp_path, monkeypatch):
    from common import config
    monkeypatch.delenv("GSDB_HOME", raising=False)
    monkeypatch.delenv("GDAA_HOME", raising=False)
    monkeypatch.setattr(config, "_DEFAULT_STATE_DIR", tmp_path / "absent")
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn())
    assert store.save_profile(p) is None
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("field,val", [
    ("version_raw", "other"),
    ("start_time", "2026-12-05 00:00:00"),
    ("in_recovery", True),
    ("nondefault_guc_cnt", 99),
    ("guc_md5", "changed"),
    ("stats_reset", "2026-12-04 00:00:00"),
])
def test_fingerprint_mismatch_on_any_changed_field(field, val):
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn())
    assert store.fingerprint_matches(p, p.fingerprint) is True
    mutated = dataclasses.replace(p.fingerprint, **{field: val})
    assert store.fingerprint_matches(p, mutated) is False


# ---------------------------------------------------------------- 2. 行为预期引擎

@pytest.mark.parametrize("raw,unit,want", [
    ("64MB", "kB", 64.0),
    ("65536", "kB", 64.0),
    ("32768", "8kB", 256.0),
    ("2GB", "kB", 2048.0),
    ("1048576B", "kB", 1.0),
    ("", "kB", None),
    ("invalid", "kB", None),
])
def test_parse_memory_mb_units(raw, unit, want):
    assert expectations.parse_memory_mb(raw, default_unit=unit) == want


def test_parse_reloptions_handles_multiple_pairs():
    opts = expectations.parse_reloptions("autovacuum_vacuum_threshold=50000, autovacuum_enabled=false")
    assert opts == {"autovacuum_vacuum_threshold": "50000", "autovacuum_enabled": "false"}


def test_autovacuum_expectation_distinguishes_global_guc_and_table_reloptions():
    rows = _sample_rows()
    missing = collector.collect_env_profile(_FakeRunner(rows), _conn())
    assert all(t.source == "unavailable" and t.trigger_dead_tup is None for t in missing.expectations.autovacuum_triggers)
    for row, estimate in zip(rows["env.top_tables"], ("2000000", "10000")):
        row["est_rows"] = estimate
    p = collector.collect_env_profile(_FakeRunner(rows), _conn())
    by_tbl = {t.table: t for t in p.expectations.autovacuum_triggers}
    orders = by_tbl["app.orders"]
    assert orders.source == "global_guc" and orders.trigger_dead_tup == 400050 and orders.enabled is True
    qjob = by_tbl["app.queue_job"]
    assert qjob.source == "table_reloptions" and qjob.threshold == 50000 and qjob.scale == 0.05
    assert qjob.trigger_dead_tup == 50500


def test_autovacuum_table_disabled_flag():
    params = schema.ParamLayer(groups={"autovacuum": {"autovacuum": "on"}})
    cfg = schema.ConfigLayer(top_tables=({"schema": "app", "table": "t", "n_live_tup": 1000, "reloptions": "autovacuum_enabled=false"},))
    exp = expectations.derive_expectations(schema.VersionLayer(), params, cfg, schema.MonitorLayer())
    assert exp.autovacuum_triggers[0].enabled is False and exp.autovacuum_triggers[0].source == "table_reloptions"


@pytest.mark.parametrize("collate,want", [
    ("C", True),
    ("POSIX", True),
    ("en_US.utf8", False),
    ("zh_CN.utf8", False),
    ("", None),
])
def test_like_prefix_btree_expectation_by_collate(collate, want):
    params = schema.ParamLayer(groups={"optimizer": {"lc_collate": collate}} if collate else {})
    exp = expectations.derive_expectations(schema.VersionLayer(), params, schema.ConfigLayer(), schema.MonitorLayer())
    assert exp.like_prefix_btree_usable is want


def test_lock_wait_behavior_and_capability_boundaries():
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn())
    assert "库级配置" in p.expectations.lock_wait_behavior and "空闲事务超时已关闭" in p.expectations.lock_wait_behavior
    assert p.expectations.sort_spill_threshold_mb == 64.0
    assert p.expectations.conn_queue_threshold == 200
    assert "wdr_window_compare" in p.expectations.can_answer
    assert "disk_free_capacity" in p.expectations.cannot_answer
    assert "os_iops_detail" in p.expectations.cannot_answer


@pytest.mark.parametrize("session_limit", [None, "0"])
def test_idle_holder_configuration_does_not_predict_waiter_lifetime(session_limit):
    values = {"lockwait_timeout": "1800ms", "statement_timeout": "6000ms",
              "idle_in_transaction_session_timeout": "0"}
    if session_limit is not None:
        values["session_timeout"] = session_limit
    params = schema.ParamLayer(groups={"timeout": values})
    behavior = expectations.derive_expectations(
        schema.VersionLayer(), params, schema.ConfigLayer(), schema.MonitorLayer()
    ).lock_wait_behavior
    assert "库级配置" in behavior and "空闲事务超时已关闭" in behavior
    assert "个别会话可能单独设置" in behavior and "持锁空闲事务不会自动断开" not in behavior
    assert "lockwait_timeout = 1.8 秒" in behavior and "statement_timeout = 6 秒" in behavior
    assert "等待者会持续挂起" not in behavior


def test_login_profile_and_cached_status_use_recorded_connection_settings():
    stale = schema.BehaviorExpectation(lock_wait_behavior="旧档预计等待者还会等 700 秒")
    for data, expected in (({"lockwait_timeout": "8500ms", "session_timeout": "17s"}, True), ({}, False)):
        profile = schema.EnvProfile(param_layer=schema.ParamLayer(groups={"timeout": data}), expectations=stale)
        for from_cache in (True, False):
            text = parsers.format_login_summary(profile, from_cache=from_cache)
            assert "700 秒" not in text
            assert ("库级配置" in text and "lockwait_timeout = 8.5 秒" in text and "session_timeout = 17 秒" in text) == expected
            assert ("个别会话可能单独设置" in text) == expected


def test_standby_and_disabled_wdr_update_cannot_answer():
    v = schema.VersionLayer(role="standby")
    m = schema.MonitorLayer(wdr={"enabled": False, "total_snaps": 0})
    exp = expectations.derive_expectations(v, schema.ParamLayer(), schema.ConfigLayer(), m)
    assert "statement_history_on_standby" in exp.cannot_answer
    assert "wdr_window_compare" in exp.cannot_answer


# ---------------------------------------------------------------- 3. 采集器、双版差异、超时降级、指纹复用

def test_dual_version_capability_matrix_and_collate_diff():
    p503 = collector.collect_env_profile(_FakeRunner(_sample_rows("openGauss-lite 5.0.3 build 89d144c2", "C")), _conn())
    p700 = collector.collect_env_profile(_FakeRunner(_sample_rows("openGauss 7.0.0-RC3 build f08516a2", "en_US.utf8")), _conn())
    assert p503.version_layer.major == "5.0" and p503.expectations.like_prefix_btree_usable is True
    assert p700.version_layer.major == "7.0" and p700.expectations.like_prefix_btree_usable is False
    assert "col:pg_catalog.pg_stat_user_tables.last_idx_scan" not in p503.version_layer.capabilities
    assert p700.version_layer.capabilities["col:pg_catalog.pg_stat_user_tables.last_idx_scan"] is True


def test_wdr_load_series_computes_p50_and_p90_baselines():
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn())
    assert p.monitor_layer.baselines["source"] == "wdr_7d"
    metrics = p.monitor_layer.baselines["metrics"]
    assert metrics["db_time_ms_per_s"]["p50"] == 150.0
    assert metrics["db_time_ms_per_s"]["p90"] == 200.0
    assert metrics["xact_per_s"]["p50"] == 15.0


def test_single_item_failure_and_timeout_degrade_without_blocking():
    runner = _FakeRunner(
        _sample_rows(),
        fail={"env.scheduled_jobs": QueryError("pg_job denied")},
        delay={"env.os_runtime": 1.2},
    )
    t0 = time.monotonic()
    p = collector.collect_env_profile(runner, _conn(), timeout_s=0.25, max_workers=4)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.9, "慢查询被单项超时跳过,不能拖死主线程"
    assert any("env.scheduled_jobs" in s for s in p.monitor_layer.skipped_items)
    assert any("env.os_runtime:超时" in s for s in p.monitor_layer.skipped_items)
    assert p.version_layer.privs.sysadmin is True
    assert p.param_layer.get("shared_buffers") == "256MB"


def test_build_or_reuse_profile_caches_and_refreshes_on_fingerprint_change(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    c = _conn()
    r1 = _FakeRunner(_sample_rows(guc_md5="md5_v1"))
    p1, reused1 = collector.build_or_reuse_profile(r1, c)
    assert reused1 is False and len(r1.calls) >= 14

    r2 = _FakeRunner(_sample_rows(guc_md5="md5_v1"))
    p2, reused2 = collector.build_or_reuse_profile(r2, c)
    # v1.6.1:复用缓存时连接分布(env.app_connections)也随指纹一起重采
    assert reused2 is True and p2 == p1
    assert sorted(r2.calls) == ["env.app_connections", "env.fingerprint", "env.top_tables"]

    r3 = _FakeRunner(_sample_rows(guc_md5="md5_v2"))
    p3, reused3 = collector.build_or_reuse_profile(r3, c)
    assert reused3 is False and p3.fingerprint.guc_md5 == "md5_v2" and len(r3.calls) >= 14

    r4 = _FakeRunner(_sample_rows(guc_md5="md5_v2"))
    _, reused4 = collector.build_or_reuse_profile(r4, c, force_refresh=True)
    assert reused4 is False and len(r4.calls) >= 14


def test_business_table_options_are_refreshed_even_with_unchanged_postgres_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    conn = _conn()
    rows = _sample_rows()
    table = rows["env.top_tables"][0]
    table.update(est_rows=100, reloptions="autovacuum_vacuum_threshold=31")
    first, _ = collector.build_or_reuse_profile(_FakeRunner(rows), conn)
    assert first.expectations.autovacuum_triggers[0].trigger_dead_tup == 51
    table["reloptions"] = "autovacuum_vacuum_threshold=43210"
    updated, reused = collector.build_or_reuse_profile(_FakeRunner(rows), conn)
    assert not reused and updated.built_at == first.built_at
    assert updated.expectations.autovacuum_triggers[0].trigger_dead_tup == 43230
    assert collector.build_or_reuse_profile(_FakeRunner(rows), conn) == (updated, True)

    failed = _FakeRunner(rows, fail={"env.top_tables": OSError("业务库不可用")})
    degraded, _ = collector.build_or_reuse_profile(failed, conn)
    assert not degraded.config_layer.top_tables and not degraded.expectations.autovacuum_triggers
    assert any(item.startswith("env.top_tables:") for item in degraded.monitor_layer.skipped_items)
    assert store.load_profile(degraded.instance_key) == degraded


def test_kb_context_matches_profile_rules_and_defects(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    for sub in ("profiles", "rules", "baselines", "defects"):
        (kb / sub).mkdir(parents=True)
    (kb / "profiles" / "EP-ORDER.md").write_text(
        "---\nid: EP-ORDER\ntype: profile\ntitle: 订单库环境画像\nsystem: ORDER\nproduct: openGauss\nversion: 7.0.0\naliases: [orderdb]\n---\n## 摘要\n订单系统测试库画像。\n",
        encoding="utf-8",
    )
    (kb / "defects" / "KD-0001.md").write_text(
        "---\nid: KD-0001\ntype: defect\ntitle: 测试缺陷\nsource: 内部记录\ntopics: [锁等待]\nproduct: openGauss\naffected_versions: 7.0.*\n---\n## 摘要\n7.0 受影响测试缺陷。\n",
        encoding="utf-8",
    )
    (kb / "defects" / "KD-0002.md").write_text(
        "---\nid: KD-0002\ntype: defect\ntitle: 已修复缺陷\nsource: 内部记录\ntopics: [锁等待]\nproduct: openGauss\naffected_versions: 5.0.*\nfixed_in: 6.0.0\n---\n## 摘要\n已修复缺陷。\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GSDB_KB_DIR", str(kb))
    p = collector.collect_env_profile(_FakeRunner(_sample_rows()), _conn("orderdb"))
    assert p.kb_context.profile_id == "EP-ORDER" and p.kb_context.system == "ORDER"
    assert p.kb_context.matched_defects == ("KD-0001",)
    assert p.version_layer.known_defects == ("KD-0001",)


# ---------------------------------------------------------------- 4. login.py 集成

def _load_login():
    spec = importlib.util.spec_from_file_location("login_wp2_under_test", _LOGIN_SCRIPTS / "login.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_login_integrates_env_profile_cache_refresh_and_status(tmp_path, monkeypatch, capsys):
    login = _load_login()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setenv("GRMP_AUTH_TOKEN", "test-token")
    (tmp_path / "config.yaml").write_text(
        "connection_mode: api\napi_connection:\n  - host: 127.0.0.1\n    port: 8769\n    token_env: GRMP_AUTH_TOKEN\n",
        encoding="utf-8",
    )
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    session.use(None)
    monkeypatch.setattr(login, "_verify", lambda conn: (True, "中间件应答正常"))
    monkeypatch.setattr(login, "_probe_role", lambda conn: "主库（in_recovery=false）")
    monkeypatch.setattr(login, "_check_database", lambda conn: login.DbCheck("ok", conn.database, user="gaussdb"))
    monkeypatch.setattr(login.sessinfo, "probe_version", lambda conn: "openGauss 7.0.0-RC3")
    monkeypatch.setattr(login, "whitelist", lambda conn: ["env.fingerprint", "env.version_probe", "login.account_privs"])
    runner = _FakeRunner(_sample_rows())
    monkeypatch.setattr(login.access, "runner_for", lambda conn: runner)

    assert login.main(["--ip", "192.0.2.10", "--database", "postgres"]) == 0
    out1 = capsys.readouterr().out
    assert "| 账号权限 |" in out1 and "sysadmin/monadmin" in out1
    assert "环境档案摘要（实时建档）" in out1 and "前缀 LIKE 普通索引默认不可用" in out1

    runner.calls.clear()
    assert login.main(["--ip", "192.0.2.10", "--database", "postgres"]) == 0
    out2 = capsys.readouterr().out
    # v1.6.1:复用缓存时连接分布随指纹一起重采,摘要里标「登录时采样」
    assert "环境档案摘要（复用缓存" in out2 and sorted(runner.calls) == ["env.app_connections", "env.fingerprint"]
    assert "**接入应用连接**（登录时采样）" in out2

    runner.calls.clear()
    assert login.main(["--ip", "192.0.2.10", "--database", "postgres", "--refresh-env"]) == 0
    out3 = capsys.readouterr().out
    assert "环境档案摘要（实时建档）" in out3 and len(runner.calls) >= 14

    handle = session.list_sessions()[0].handle
    monkeypatch.setattr(login.access, "runner_for", lambda conn: (_ for _ in ()).throw(AssertionError("status 不查库")))
    assert login.main(["--status", "--session", handle]) == 0
    out_st = capsys.readouterr().out
    assert "环境档案摘要（复用缓存" in out_st and "openGauss 7.0.0-RC3" in out_st
    assert "的快照，不是此刻" in out_st, "--status 不查库,连接分布是落盘的建档时快照"
    session.use(None)


def test_session_override_is_reported_separately_from_the_database_configuration():
    from common.grmp.safe_call import SafeResult
    from common.triage.time_model import add_lock_timeout

    values = [{"name": "lockwait_timeout", "setting": "1800000", "unit": "ms", "source": "configuration file"},
              {"name": "statement_timeout", "setting": "15000", "unit": "ms", "source": "session"}]
    params = parsers.build_param_layer(SafeResult(script="config.settings", ok=True, rows=tuple(values)))
    profile = schema.EnvProfile(param_layer=params)
    summary = parsers.format_login_summary(profile)
    assert "库级配置 lockwait_timeout = 1800 秒（个别会话可能单独设置）" in summary
    assert "当前连接配置 statement_timeout = 15 秒" in summary
    rows = []
    add_lock_timeout(lambda source, category, text, **kwargs: rows.append(text), profile, include_statement_timeout=True)
    assert rows == ["库级配置 lockwait_timeout = 1800 秒（个别会话可能单独设置）", "当前连接配置 statement_timeout = 15 秒"]


def test_answer_environment_uses_only_a_recorded_profile_and_target_named_in_this_question():
    from common.env_profile.parsers import answer_environment

    key = "192.0.2.17__inventory"
    summary = "route-demo｜openGauss 7.0.0-RC3，A 兼容，主库"
    info = answer_environment(summary, key, "实例 192.0.2.17 的 inventory 库有哪些变更？")
    assert info["identifiers"] == ["192.0.2.17", "inventory"]
    assert info["kernel"] == "7.0.0-RC3" and "主库" in info["sentence"]
    assert "route-demo" not in info["sentence"] and key not in info["sentence"]
    other = answer_environment(summary, key, "查询 192.0.2.170 的 inventory_archive 库")
    assert other["identifiers"] == [] and "192.0.2." not in other["sentence"]
    assert answer_environment("route-demo | openGauss 5.0.3", key, "")["identifiers"] == []
    assert not answer_environment("未建档实例", key, "inventory")
    assert not answer_environment(key, key, "inventory")
    assert not answer_environment("应用环境编号 98541.7", key, "")
    mixed = answer_environment("openGauss 5.0.3，记录编号 76432，主库", key, "")
    assert "5.0.3" in mixed["sentence"] and "76432" not in mixed["sentence"]


def test_followup_can_reuse_a_public_instance_name_only_from_the_same_connection(monkeypatch):
    from common.env_profile.store import public_environment
    import json

    summary = "demo-primary｜openGauss 5.0.3，PG 兼容，主库"
    initial = public_environment(summary, "demo__inventory", "demo-primary 的近期变更")
    monkeypatch.setenv("GSDB_ENV_NAMES", json.dumps({initial["target"]: initial["identifiers"]}))
    followup = public_environment(summary, "demo__inventory", "还有其他变化吗？")
    assert followup["identifiers"] == ["demo-primary"]
    other = public_environment(summary, "other__inventory", "还有其他变化吗？")
    assert other["identifiers"] == [] and "demo-primary" not in other["sentence"]


# ---------------------------------------------------------------- 线程池阈值的说法(1.6.1)

@pytest.mark.parametrize("params,threshold,expect,absent", [
    ({"enable_thread_pool": "on", "thread_pool_attr": "800, 2, (nobind)", "max_connections": "1000"},
     800, ("线程池 800 个工作线程", "空闲会话不占线程", "max_connections=1000"), "连接上限 800"),
    ({"enable_thread_pool": "off", "max_connections": "1000"}, 997, ("连接上限 997",), "线程池"),
    # 开了线程池但池大小解析不出来,阈值退回 max_connections,仍按连接上限说
    ({"enable_thread_pool": "on", "thread_pool_attr": "坏的", "max_connections": "1000"},
     1000, ("连接上限 1000",), "线程池"),
])
def test_thread_pool_threshold_is_not_called_a_connection_limit(params, threshold, expect, absent):
    """线程池限制的是同时执行的会话数;写成「连接上限 800」会让人以为连接到 800 就满了。"""
    text = parsers._conn_limit_text(params, threshold)
    assert all(e in text for e in expect)
    assert absent not in text
