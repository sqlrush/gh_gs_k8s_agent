"""空闲连接大户只在「连接数逼近上限」有实测为证时才作候选(v1.7.0)。

原先某个应用的空闲连接又多、占比又高,首诊就记一条「应用 X 占着 N 个空闲连接…，导致连接数逼近上限」并给候选
「应用占着大量空闲连接，连接数逼近上限」—— 不看连接使用率。连接池常驻一百多个空闲连接、使用率才四成的健康库,
巡检画像全开时也会被列成候选,台账有候选就判不成健康,待人工确认里还会出现「连接数逼近上限」这句不实的话。钉住:
  1. 逼近上限 = 此刻客户端连接数 / max_connections 达到 NEAR_LIMIT_PCT;阈值不新造,与登录摘要的活跃连接提示
     (env_profile.apps.BUSY_NEAR_LIMIT_PCT)、健康检查 CONN_HIGH 的关注档(thresholds.conn_pct_notice)同一口径;
  2. 使用率不到阈值、或取不到 max_connections 时:不记空闲连接大户那条证据、不出候选,连接构成那条只写一句观察
     (哪个应用空闲连接最多、为什么不算逼近上限),全文不出现「逼近上限」的断言;
  3. 达到阈值时措辞与候选一字不改(诊断路径的连接题照旧);
  4. runtime 问连接数、巡检画像全开两条路径同一规则。
"""
import importlib.util
import pathlib
import sys
import types

import pytest

from common.env_profile import apps as app_conns
from common.inspect import levels
from common.inspect.profile import build_profile
from common.triage import conn_mix, pack, running_sql

AGENT = pathlib.Path(__file__).resolve().parents[1]
HEALTH_THRESHOLDS = AGENT / "skills/gaussdb-health/scripts/thresholds.py"
CONN_Q = "连接数快到上限了，是谁占的？"


def _conn(app, state, n, oldest=7200, newest=20, idle=7000):
    return {"datname": "db1", "usename": "u", "app_name": app, "client_ip": "10.0.0.1", "state": state,
            "conn_cnt": n, "max_xact_sec": 0, "oldest_conn_sec": oldest, "newest_conn_sec": newest, "max_idle_sec": idle}


# 一个应用常驻 150 个空闲连接(池在轮流复用:空闲最长只有几分钟),另有 50 个活跃:共 200 个客户端连接
POOL_ROWS = [_conn("trade-svc", "idle", 150, oldest=500000, newest=900, idle=240), _conn("order-svc", "active", 50)]


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)


def _sources(facts):
    return [f["source"] for f in facts]


def test_the_threshold_is_the_existing_near_limit_and_health_notice_level():
    spec = importlib.util.spec_from_file_location("_health_thresholds", HEALTH_THRESHOLDS)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod                     # dataclass 要按模块名找到自己
    spec.loader.exec_module(mod)
    assert conn_mix.NEAR_LIMIT_PCT == app_conns.BUSY_NEAR_LIMIT_PCT == mod.Thresholds().conn_pct_notice


@pytest.mark.parametrize("limit, near", [("500", False), ("251", False), ("250", True), ("220", True)])
def test_near_limit_needs_the_measured_usage(limit, near):
    assert conn_mix.near_limit(200, limit) is near


@pytest.mark.parametrize("limit", ["", "0", "abc", None])
def test_an_unknown_limit_is_not_near(limit):
    assert conn_mix.near_limit(200, limit) is False


def test_a_low_usage_keeps_the_mix_but_drops_the_hoarder_and_the_claim():
    facts = conn_mix.evidence(POOL_ROWS, "500")                         # 40%
    assert _sources(facts) == [conn_mix.MIX_SOURCE]
    summary = facts[0]["summary"]
    assert "连接使用率 40.0%（200 / max_connections = 500）" in summary
    assert "逼近上限" not in summary.replace("不算逼近上限", "")
    assert "空闲连接最多的是应用 trade-svc（150 个，占客户端连接 75.0%）" in summary
    assert "连接使用率未到 80%，不算逼近上限，只作观察" in summary


def test_an_unknown_limit_writes_why_it_cannot_tell():
    facts = conn_mix.evidence(POOL_ROWS, "")
    assert _sources(facts) == [conn_mix.MIX_SOURCE]
    summary = facts[0]["summary"]
    assert "连接使用率" not in summary
    assert "取不到 max_connections，判断不了是否逼近上限，只作观察" in summary


def test_no_note_when_no_app_hoards_idle_connections():
    rows = [_conn("app-a", "idle", conn_mix.IDLE_MIN - 1), _conn("app-b", "active", 20)]
    (mix,) = conn_mix.evidence(rows, "500")
    assert "空闲连接最多" not in mix["summary"] and "只作观察" not in mix["summary"]


def test_a_measured_near_limit_keeps_the_hoarder_and_its_wording():
    mix, idle = conn_mix.evidence(POOL_ROWS, "220")                     # 90.9%
    assert "只作观察" not in mix["summary"]
    assert idle["source"] == conn_mix.IDLE_SOURCE and idle["objects"] == ("trade-svc", "u")
    assert idle["summary"].startswith("应用 trade-svc（数据库账号 u）占着 150 个空闲连接（该应用共 150 个连接；")
    assert "上限 max_connections = 220），导致连接数逼近上限" in idle["summary"]


def _env(limit):
    return types.SimpleNamespace(param_layer={"max_connections": limit} if limit else {})


class _Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, values=None):
        return list(self.rows) if name == conn_mix.SCRIPT else []


def _causes(tmp_path, limit, *, profile=None, query=CONN_Q):
    result = pack.collect_triage(_Runner(POOL_ROWS), query_text=query, env_profile=_env(limit), profile=profile,
                                 kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    titles = [c["title"] for c in result.candidate_causes]
    text = " ".join(ev.summary for ev in result.evidence)
    return titles, text


@pytest.mark.parametrize("profile", [None, "all_on"])
def test_low_usage_gives_no_connection_candidate_on_either_path(tmp_path, profile):
    prof = build_profile(levels.L0, "", None, {}) if profile else None
    titles, text = _causes(tmp_path, "500", profile=prof, query=CONN_Q if prof is None else "")
    assert conn_mix.IDLE_TITLE not in titles and not any("空闲连接" in t for t in titles)
    assert "导致连接数逼近上限" not in text


@pytest.mark.parametrize("profile", [None, "all_on"])
def test_near_limit_keeps_the_connection_candidate_on_either_path(tmp_path, profile):
    prof = build_profile(levels.L0, "", None, {}) if profile else None
    titles, _ = _causes(tmp_path, "220", profile=prof, query=CONN_Q if prof is None else "")
    assert conn_mix.IDLE_TITLE in titles
