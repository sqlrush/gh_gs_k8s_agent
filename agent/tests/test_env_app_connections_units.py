"""G2(v1.6.1):env.app_connections 加连接建立时间与空闲时长三列,接进登录环境档案。

钉住:
  1. SQL 只加列(原有 7 列名字与顺序不变),三列的算法与 max_xact_sec 同一写法(clock_timestamp() 相减、::bigint、
     空值折 0),最长空闲只算 state = 'idle';
  2. 解析:新列取成整数秒;旧白名单(没有这三列)解析成 None,不是 0;
  3. 按「应用@地址」汇总:连接数相加、空闲条数、最早取最大、最晚取最小、空闲最久只看 idle 组,内核后台线程不列;
  4. 登录摘要里出「接入应用连接」一行;缓存档案标「建档时的快照,不是此刻」;旧正文 / 旧缓存各自写明;
  5. 旧白名单经 stale.Guard:缺列被记成 STALE 但照常返回行,档案照建。
"""
from __future__ import annotations

import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.config import Connection  # noqa: E402
from common.env_profile import apps, parsers, schema  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.safe_call import SafeResult, safe_run  # noqa: E402

OLD_COLS = ("datname", "usename", "app_name", "client_ip", "state", "conn_cnt", "max_xact_sec")
NEW_COLS = ("oldest_conn_sec", "newest_conn_sec", "max_idle_sec")


def _row(app="order-api", ip="192.0.2.20", state="idle", cnt="8", oldest="259200", newest="120", idle="18000",
         db="orderdb", user="app"):
    return {"datname": db, "usename": user, "app_name": app, "client_ip": ip, "state": state, "conn_cnt": cnt,
            "max_xact_sec": "0", "oldest_conn_sec": oldest, "newest_conn_sec": newest, "max_idle_sec": idle}


def _old(row):
    return {k: v for k, v in row.items() if k not in NEW_COLS}


def _sql():
    return Registry().find("env.app_connections").script_content


# ---------------------------------------------------------------- 1. SQL

def test_sql_only_appends_the_three_columns_after_the_original_ones():
    cols = stale.expected_columns("env.app_connections")
    assert cols == OLD_COLS + NEW_COLS


def test_new_columns_use_the_same_time_arithmetic_as_max_xact_sec():
    sql = _sql()
    rec = Registry().find("env.app_connections")
    assert rec.database_type == routing.POSTGRES and rec.readonly is True
    for col, src in (("oldest_conn_sec", "max(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))"),
                     ("newest_conn_sec", "min(EXTRACT(EPOCH FROM (clock_timestamp() - backend_start)))")):
        line = next(ln for ln in sql.splitlines() if re.search(r"\bAS\s+%s\b" % col, ln))
        assert src in line and "::bigint, 0)" in line, (col, line)
    idle = sql[sql.index("CASE WHEN state = 'idle'"):sql.index("AS max_idle_sec")]
    assert "clock_timestamp() - state_change" in idle and "::bigint, 0)" in idle
    code = "\n".join(ln.split("--", 1)[0] for ln in sql.splitlines())
    assert "now()" not in code and "||" not in code


# ---------------------------------------------------------------- 2. 解析

def test_parse_new_columns_as_integer_seconds():
    got = apps.parse_app_rows([_row()])[0]
    assert got["oldest_conn_sec"] == 259200 and got["newest_conn_sec"] == 120 and got["max_idle_sec"] == 18000
    assert got["conn_cnt"] == 8 and got["max_xact_sec"] == 0
    assert apps.time_columns_state([got]) == apps.TIME_OK


def test_old_whitelist_rows_parse_to_none_not_zero():
    got = apps.parse_app_rows([_old(_row())])[0]
    assert all(got[c] is None for c in NEW_COLS), "缺列不能折成 0:0 秒会被读成「刚建立」"
    assert apps.time_columns_state([got]) == apps.TIME_OLD_BODY
    assert apps.time_columns_state([{"app_name": "x", "conn_cnt": 1}]) == apps.TIME_OLD_CACHE


def test_input_rows_are_not_mutated():
    row = _row()
    before = dict(row)
    apps.parse_app_rows([row])
    assert row == before


# ---------------------------------------------------------------- 3. 汇总

def test_by_source_folds_states_and_skips_kernel_threads():
    parsed = apps.parse_app_rows([
        _row(state="idle", cnt="100", oldest="259200", newest="600", idle="18000"),
        _row(state="active", cnt="20", oldest="3600", newest="2", idle="0"),
        _row(app="batch", ip="192.0.2.30", state="active", cnt="3", oldest="60", newest="10", idle="0"),
        _row(app="WDRSnapshot", ip="local", state="idle", cnt="1", oldest="999999", newest="999999", idle="50"),
    ])
    src = apps.by_source(parsed)
    assert [g["app_name"] for g in src] == ["order-api", "batch"], "内核后台线程不是接入应用"
    order = src[0]
    assert order["conn_cnt"] == 120 and order["idle_cnt"] == 100
    assert order["oldest_conn_sec"] == 259200 and order["newest_conn_sec"] == 2
    assert order["max_idle_sec"] == 18000, "空闲最久只看 idle 组"
    assert src[1]["max_idle_sec"] is None, "没有 idle 组时空闲最久是「无」,不是 0"


def test_human_secs():
    assert apps.human_secs(40) == "40 秒" and apps.human_secs(720) == "12 分钟"
    assert apps.human_secs(18000) == "5.0 小时" and apps.human_secs(259200) == "3.0 天"
    assert apps.human_secs(None) == "未知"


# ---------------------------------------------------------------- 4. 登录摘要

def _profile(rows, built_at="2026-12-07T10:31:00+08:00"):
    layer = schema.ConfigLayer(apps=apps.parse_app_rows(rows))
    return schema.EnvProfile(config_layer=layer, built_at=built_at)


def test_login_summary_shows_when_connections_were_made_and_idle_time():
    text = parsers.format_login_summary(_profile([
        _row(state="idle", cnt="100", oldest="259200", newest="600", idle="18000"),
        _row(state="active", cnt="20", oldest="3600", newest="120", idle="0"),
    ]))
    line = next(ln for ln in text.splitlines() if "接入应用连接" in ln)
    assert "登录时采样" in line
    assert "order-api@192.0.2.20 共 120 条（空闲 100）" in line
    assert "最早一条已连 3.0 天" in line and "最晚一条 2 分钟前建立" in line and "空闲最久 5.0 小时" in line
    assert "旧正文" not in line


def test_cached_profile_is_labelled_as_a_past_snapshot():
    text = parsers.format_login_summary(_profile([_row()]), from_cache=True)
    assert "建档时 12-07 10:31 的快照，不是此刻" in text


def test_old_whitelist_body_still_shows_counts_and_says_why_times_are_missing():
    text = parsers.format_login_summary(_profile([_old(_row())]))
    line = next(ln for ln in text.splitlines() if "接入应用连接" in ln)
    assert "order-api@192.0.2.20 共 8 条（空闲 8）" in line and "最早一条" not in line
    assert apps.OLD_BODY_NOTE in line


def test_old_cached_profile_without_the_keys_says_refresh():
    layer = schema.ConfigLayer(apps=({"app_name": "order-api", "client_ip": "192.0.2.20", "state": "idle",
                                      "conn_cnt": 8},))
    text = parsers.format_login_summary(schema.EnvProfile(config_layer=layer), from_cache=True)
    assert apps.OLD_CACHE_NOTE in text and "--refresh-env" in text


def test_no_client_apps_no_line():
    text = parsers.format_login_summary(_profile([_row(app="Asp", ip="local")]))
    assert "接入应用连接" not in text


def test_more_sources_than_shown_are_counted():
    rows = [_row(app="app%d" % i, ip="192.0.2.%d" % (40 + i), cnt=str(10 - i)) for i in range(5)]
    line = apps.summary_line(apps.parse_app_rows(rows))
    assert line.count("@") == apps.TOP_SOURCES and "另有 2 组未列出" in line


def test_schema_round_trip_keeps_none_and_seconds():
    p = _profile([_row(), _old(_row(app="legacy"))])
    restored = schema.EnvProfile.from_dict(p.to_dict())
    assert restored.config_layer.apps == p.config_layer.apps


def test_parse_config_layer_feeds_apps_through_the_shared_parser():
    conn = Connection(name="c", type="gaussdb", host="127.0.0.1", port=1, database="orderdb", user="u")
    empty = SafeResult(script="x", ok=True)
    res = SafeResult(script="env.app_connections", ok=True, rows=(_row(),))
    layer = parsers.parse_config_layer(conn, empty, empty, empty, empty, empty, res, empty)
    assert layer.apps[0]["oldest_conn_sec"] == 259200 and layer.apps[0]["max_idle_sec"] == 18000
    failed = SafeResult(script="env.app_connections", ok=False, error="timeout")
    assert parsers.parse_config_layer(conn, empty, empty, empty, empty, empty, failed, empty).apps == ()


# ---------------------------------------------------------------- 5. 旧白名单经 Guard

class _OldRunner:
    def run(self, script, values=None):
        assert script == "env.app_connections"
        return [_old(_row())]


def test_old_whitelist_is_noted_as_stale_but_rows_still_come_back():
    guard = stale.Guard(_OldRunner())
    res = safe_run(guard, "env.app_connections", {"limit": 50})
    assert res.ok and len(res.rows) == 1, "缺列只记下、不抛:连接数照样能用"
    found = guard.found
    assert [f.script for f in found] == ["env.app_connections"] and found[0].kind == stale.STALE
    assert all(c in found[0].detail for c in NEW_COLS)
    assert apps.time_columns_state(apps.parse_app_rows(res.rows)) == apps.TIME_OLD_BODY


# ---------------------------------------------------------------- 6. 复用缓存时重采连接分布

def _seed_cache(tmp_path, monkeypatch, rows=None):
    """落一份缓存档案(建档时的连接快照是 rows),返回 (连接, 缓存档案, 指纹行)。"""
    from common.env_profile import collector, store
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    conn = Connection(name="og-postgres", type="gaussdb", host="127.0.0.1", port=1, database="postgres", user="u")
    fp = {"version": "PostgreSQL 9.2.4 (openGauss 7.0.0-RC3 build x)", "start_time": "2026-12-01 00:00:00",
          "in_recovery": "0", "nondefault_guc_cnt": "1", "guc_md5": "m1", "stats_reset": ""}
    cached = collector.collect_env_profile(_CacheRunner({"env.fingerprint": [fp],
                                                         "env.app_connections": rows or [_row()]}), conn)
    store.save_profile(cached)
    return conn, cached, fp


class _CacheRunner:
    def __init__(self, data, fail=None):
        self.data, self.fail, self.calls = dict(data), dict(fail or {}), []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in self.fail:
            raise self.fail[script]
        return list(self.data.get(script, []))


def test_reused_profile_resamples_connections_and_labels_them_live(tmp_path, monkeypatch):
    from common.env_profile import collector, store
    conn, cached, fp = _seed_cache(tmp_path, monkeypatch)
    fresh = [_row(cnt="300", oldest="30", newest="1", idle="5")]          # 连接风暴:刚建立的一大批
    runner = _CacheRunner({"env.fingerprint": [fp], "env.app_connections": fresh})
    profile, reused = collector.build_or_reuse_profile(runner, conn)
    assert reused is True, "重采连接分布不改变「复用缓存(指纹未变)」的判定"
    assert "env.app_connections" in runner.calls
    assert profile.config_layer.apps_live is True and profile.config_layer.apps[0]["conn_cnt"] == 300
    line = next(ln for ln in parsers.format_login_summary(profile, from_cache=True).splitlines() if "接入应用连接" in ln)
    assert "登录时采样" in line and "共 300 条" in line and "不是此刻" not in line
    on_disk = store.load_profile(cached.instance_key)
    assert on_disk.config_layer.apps[0]["conn_cnt"] == 8 and on_disk.config_layer.apps_live is False, \
        "重采结果不落盘:落盘的保持建档时快照"
    assert "apps_live" not in profile.to_dict()["config_layer"]


def test_failed_resample_falls_back_to_the_cached_snapshot_and_says_so(tmp_path, monkeypatch):
    from common.env_profile import collector
    from common.grmp.errors import QueryError
    conn, cached, fp = _seed_cache(tmp_path, monkeypatch)
    runner = _CacheRunner({"env.fingerprint": [fp]}, fail={"env.app_connections": QueryError("permission denied")})
    profile, reused = collector.build_or_reuse_profile(runner, conn)
    assert reused is True and profile.config_layer.apps == cached.config_layer.apps
    assert profile.config_layer.apps_live is False
    assert any(s.startswith("env.app_connections:") and "permission denied" in s
               for s in profile.monitor_layer.skipped_items)
    text = parsers.format_login_summary(profile, from_cache=True)
    line = next(ln for ln in text.splitlines() if "接入应用连接" in ln)
    assert "这次重采失败，以下是建档时" in line and "的快照，不是此刻" in line and "共 8 条" in line


def test_status_reads_the_disk_snapshot_and_labels_it_not_now(tmp_path, monkeypatch):
    from common.env_profile import store
    conn, cached, _fp = _seed_cache(tmp_path, monkeypatch)
    text = parsers.format_login_summary(store.load_profile(cached.instance_key), from_cache=True)
    assert "建档时" in text and "的快照，不是此刻" in text and "重采失败" not in text


def test_fresh_build_failure_of_the_resample_is_not_mislabelled_live():
    # 业务库表级刷新让 reused=False(登录头写「实时建档」),但连接分布重采失败:仍要标快照
    line = apps.summary_line(apps.parse_app_rows([_row()]), built_at="2026-12-07T10:31:00+08:00",
                             from_cache=False, live=False, refresh_failed=True)
    assert "这次重采失败，以下是建档时 12-07 10:31 的快照，不是此刻" in line
