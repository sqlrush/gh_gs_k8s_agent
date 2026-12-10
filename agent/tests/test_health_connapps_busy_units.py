"""体检 Connections by App 抬头:活跃连接像故障现象的应用补一句先跑首诊 / 锁等待(connapps.build + apps.busy_hint)。

登录摘要「按应用汇总的连接」已经按 apps.busy_hint 补提示(test_env_app_busy_hint_units.py);体检抬头点名连接最多的
几个应用时用同一判据,免得读体检报告的人同样只凭「谁占的」作答。钉住:
  1. 某个应用同时活跃达到 BUSY_ACTIVE_ABNORMAL 条时,抬头里它后面带提示;只是空闲多的应用不带;
  2. 连接使用率达到 BUSY_NEAR_LIMIT_PCT% 以上、某个应用活跃达到 BUSY_ACTIVE_NEAR_LIMIT 条时也带,上限取概览的 max_conn;
  3. 满足条件、但排在抬头前几名之后的应用也点名带提示;
  4. 都不满足时抬头与原来逐字相同;取不到概览时只按第 1 条判断。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate", "render", "counters",
           "running_sql", "concurrency", "connapps", "wal"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import connapps  # noqa: E402
from common import access  # noqa: E402
from common.env_profile import apps as app_conns  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
HINT = "【注意：同时活跃"
ABN, NEAR, PCT = app_conns.BUSY_ACTIVE_ABNORMAL, app_conns.BUSY_ACTIVE_NEAR_LIMIT, app_conns.BUSY_NEAR_LIMIT_PCT


def _grp(app, ip, state, cnt):
    return {"datname": "appdb", "usename": "u", "app_name": app, "client_ip": ip, "state": state, "conn_cnt": str(cnt),
            "max_xact_sec": "0", "oldest_conn_sec": "3600", "newest_conn_sec": "60", "max_idle_sec": "30"}


class _Runner:
    def __init__(self, backends=None, max_conn=None):
        self.overview = None if max_conn is None else [{"numbackends": str(backends), "max_conn": str(max_conn)}]

    def run(self, name, params=None):
        if name == connapps.OVERVIEW_SCRIPT and self.overview is not None:
            return self.overview
        raise access.QueryError("脚本 %s 未登记" % name)


def _headline(rows, runner):
    return connapps.build(runner, connapps.summarize(rows), TH, 10).headline


def _segment(head, app):
    start = head.index(app + " 共")
    nxt = head.find("；svc-", start + 1)
    return head[start:nxt if nxt > 0 else len(head)]


def test_hundreds_of_active_connections_get_the_hint_without_usage():
    rows = [_grp("svc-idle", "192.0.2.1", "idle", ABN * 3), _grp("svc-busy", "192.0.2.2", "active", ABN)]
    head = _headline(rows, _Runner())
    assert HINT in _segment(head, "svc-busy") and "gaussdb-diagnose triage" in _segment(head, "svc-busy")
    assert HINT not in _segment(head, "svc-idle") and head.count(HINT) == 1


def test_near_the_limit_uses_the_overview_max_connections():
    rows = [_grp("svc-idle", "192.0.2.1", "idle", 400), _grp("svc-busy", "192.0.2.2", "active", NEAR)]
    total = 400 + NEAR
    limit = int(total * 100 / PCT)
    head = _headline(rows, _Runner(backends=total, max_conn=limit))
    assert "全部连接 %d 条已到可用上限 %d 的" % (total, limit) in _segment(head, "svc-busy")
    assert HINT not in _headline(rows, _Runner(backends=total, max_conn=total * 4))


def test_a_busy_app_after_the_headline_top_is_still_named():
    rows = [_grp("svc-a%d" % i, "192.0.2.%d" % (10 + i), "idle", ABN * 5 - i) for i in range(connapps.TOP_IN_HEADLINE + 1)]
    rows.append(_grp("svc-busy", "192.0.2.2", "active", ABN))
    head = _headline(rows, _Runner())
    assert "svc-a%d" % connapps.TOP_IN_HEADLINE not in head          # 普通的第 4 名照旧不进抬头
    assert HINT in _segment(head, "svc-busy")


def test_quiet_apps_keep_the_old_headline():
    rows = [_grp("svc-a", "192.0.2.1", "idle", 300), _grp("svc-b", "192.0.2.2", "active", NEAR - 1)]
    a = connapps.summarize(rows)
    old = "全部客户端连接 %d 条（%s）：%s" % (a.total, connapps.SCOPE, "；".join(app_conns.app_text(g) for g in a.groups))
    assert _headline(rows, _Runner(backends=a.total, max_conn=a.total)) == old
    assert _headline(rows, _Runner()) == old
