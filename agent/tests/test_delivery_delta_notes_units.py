"""白名单增量的说明文件(docs/delivery/delta-notes.yaml)不许有重复的脚本名(2026-11-19)。

YAML 里同一个键写两次不报错,后一个静默覆盖前一个。这份文件新的说明写在前面、旧的留在后面,
于是 v1.4.14 的增量 scripts-delta-20261116.sql 里 vacuum.dead_tuples 的变更说明被一条更早的旧说明顶替了
(SQL 正文是对的,说明写错了)。工具读这份文件时遇到重复键直接报错;仓库里这份文件也要能被它读进来。
"""
import importlib.util
import pathlib
import sys

import pytest

_AGENT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("delivery_delta_under_test", _AGENT / "tools" / "delivery_delta.py")
dd = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = dd
_spec.loader.exec_module(dd)


def test_duplicate_script_names_in_the_notes_are_refused():
    with pytest.raises(ValueError, match="vacuum.dead_tuples"):
        dd.load_notes("changed:\n  vacuum.dead_tuples: 新说明\n  lockwait.pairs: x\n  vacuum.dead_tuples: 旧说明\n")


def test_the_notes_in_the_repo_have_no_duplicates_and_cover_this_round():
    notes = dd.load_notes(dd.NOTES.read_text(encoding="utf-8"))
    for name in ("lockwait.pairs", "health.stale_stats", "perf.table_stat", "explain.kernel_funcs"):
        assert "concat" in notes["changed"][name], name
    # v1.5.2 那一轮(scripts-delta-20261125):布尔列改 1/0、名字类改 ::text(M 兼容库上取值形态),新增 YAML 计划
    for name in ("health.unused_index", "sqltune.indexes", "proctune.indexes", "vacuum.dead_tuples"):
        assert "1/0" in notes["changed"][name] and "::text" in notes["changed"][name], name
    for name in ("sqlreview.tables", "sqlreview.indexes", "health.table_writes"):
        assert "1/0" in notes["changed"][name], name
    for name in ("explain.relation_schemas", "sqltune.column_stats", "topproc.top_procs"):
        assert "::text" in notes["changed"][name], name
    assert "YAML" in notes["added"]["sqltune.plan_yaml"][0]
    # v1.5.5 这一轮(scripts-delta-20261201):时段锁回看改读落表的 gs_asp,内存分析新增两条,
    # 复制槽落后量只在 restart_lsn 有效时计算、活跃会话多取 unique_sql_id;读 ASP 内存视图的 3 条列为不再使用
    for name in ("lockwait.hist_status", "lockwait.hist_pairs", "lockwait.hist_sessions"):
        _title, reads, _purpose = notes["added"][name]
        assert "gs_asp" in reads and "local_active_session" not in reads, name
    assert "gs_session_memory_detail" in notes["added"]["memanalyze.session_ctx_top"][1]
    assert "dbe_perf.statement" in notes["added"]["memanalyze.sql_sort_hash"][1]
    assert "restart_lsn" in notes["changed"]["health.wal_slots"]
    assert "unique_sql_id" in notes["changed"]["memanalyze.activity"]
    asp = {n: why for n, why in notes["removed"].items() if n.startswith("lockwait.asp_")}
    assert set(asp) == {"lockwait.asp_pairs", "lockwait.asp_sessions", "lockwait.asp_status"}
    for name, why in asp.items():
        assert "local_active_session" in why and "lockwait.hist_" in why, name
    # v1.6.0 这一轮(scripts-delta-20261204):新增 20 条只读白名单说明完整
    v160_added = (
        "login.account_privs", "env.version_probe", "env.fingerprint", "env.os_runtime", "env.top_tables",
        "env.app_connections", "env.scheduled_jobs", "env.obs_coverage", "env.wdr_coverage", "env.wdr_load_series",
        "diag.wdr_wait_series", "diag.sql_plan_drift", "diag.sql_baseline_compare", "lockwait.root_clues",
        "change.recent_ddl", "change.recent_stats", "change.config_diff", "diag.table_impact",
        "diag.xact_rollback_risk", "emergency.snapshot_capture",
    )
    for name in v160_added:
        title, reads, purpose = notes["added"][name]
        assert title and reads and "只读" in purpose, name
    # v1.6.1 这一轮(scripts-delta-20261208):新增 4 条说明完整;env.top_tables 候选集并入按实际总大小取的一批,
    # env.app_connections、health.replication 只加列
    for name in ("health.standby_replay", "diag.asp_app_series", "vacuum.table_freeze_age", "config.db_role_settings"):
        title, reads, purpose = notes["added"][name]
        assert title and reads and "只读" in purpose, name
    assert "gs_asp" in notes["added"]["diag.asp_app_series"][1]
    assert "local_active_session" not in notes["added"]["diag.asp_app_series"][1], "生产禁查 ASP 内存视图"
    assert "pg_db_role_setting" in notes["added"]["config.db_role_settings"][1]
    assert "appbusiness" in notes["added"]["vacuum.table_freeze_age"][2]
    why = notes["changed"]["env.top_tables"]
    assert "pg_total_relation_size" in why and "TOAST" in why and "只读" in why
    assert "max_idle_sec" in notes["changed"]["env.app_connections"]
    assert "lag_bytes" in notes["changed"]["health.replication"] and "网络段" in notes["changed"]["health.replication"]


# ---- 文件头按实际改了哪些字段写(2026-11-19):本版 4 条只改脚本正文,模板却写「UPDATE 会同时写 database_type 与
# parameter_config」—— 中间件团队据此会去核对执行库与参数,白费功夫,也会误以为执行库被重写了。

def _head(changed, pchanged=frozenset(), tchanged=frozenset()):
    text = dd.render([], changed, {"changed": {n: "说明" for n in changed}}, 132, 132, "2026-11-19", set(pchanged), set(tchanged))
    return text.split("一、新增")[0]


def test_header_says_only_the_body_changes_when_no_routing_or_params_changed():
    head = _head(["lockwait.pairs", "health.stale_stats"])
    assert "只改脚本正文(script_content)" in head and "不动执行库" in head
    assert "会同时写 database_type 与 parameter_config" not in head


def test_header_names_the_updates_that_rewrite_routing_or_params():
    head = _head(["lockwait.pairs", "health.stale_stats"], tchanged={"lockwait.pairs"})
    assert "lockwait.pairs" in head and "同时写 database_type 与 parameter_config" in head
    assert "其余 1 条只改脚本正文" in head
