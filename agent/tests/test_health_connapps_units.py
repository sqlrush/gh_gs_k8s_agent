"""按应用汇总的连接(connapps.py,v1.6.1 r2)。假 runner,不连库。

**要钉死的事:** 用户问「连接冲到上限、几个应用拿不到连接」时,体检原来只有连接使用率与按状态的会话数,点不出是哪个
应用占的。现在:按应用名合计(跨客户端地址合并、不含内核后台线程,与登录摘要同一个函数 apps.by_app),单独一张表,
直接跑 --include conn 的文字报告里也看得到;Connections 抬头带上连接最多的几个应用;连接使用率越阈值时点名连接最多的应用。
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

import collectors  # noqa: E402
import connapps  # noqa: E402
import health  # noqa: E402
import model  # noqa: E402
import report  # noqa: E402
from common import access  # noqa: E402
from common.env_profile import apps as app_conns  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()


def _grp(app, ip, state, cnt, oldest=3600, newest=60, idle=30, old_body=False):
    row = {"datname": "appdb", "usename": "u_" + (app or "x"), "app_name": app, "client_ip": ip, "state": state,
           "conn_cnt": str(cnt), "max_xact_sec": "0"}
    if not old_body:
        row.update(oldest_conn_sec=str(oldest), newest_conn_sec=str(newest), max_idle_sec=str(idle))
    return row


# 一个应用摊在两台主机上(合计 600 条、最晚一条 20 秒前刚建立);另一个应用 150 条;未设置应用名 30 条;内核线程不算
_APPS = [_grp("order-svc", "10.0.0.1", "idle", 280, newest=20), _grp("order-svc", "10.0.0.2", "idle", 300, newest=45),
         _grp("order-svc", "10.0.0.2", "active", 20, newest=90),
         _grp("report-svc", "10.0.0.3", "idle", 150, oldest=86400 * 3, newest=7200),
         _grp("", "10.0.0.4", "idle", 30), _grp("WDRSnapshot", "local", "idle", 1), _grp("Wal Writer", "local", "", 1)]


class _Runner:
    def __init__(self, apps=None, backends=980, max_conn=1000, **over):
        self.calls = []
        self.t = {"env.app_connections": _APPS if apps is None else apps,
                  "health.overview": [{"cache_hit_pct": "99", "numbackends": str(backends), "max_conn": str(max_conn),
                                       "in_recovery": "f", "oldest_xact_s": "0"}],
                  "health.conn_states": [{"state": "active", "cnt": "20"}, {"state": "idle", "cnt": "760"}]}
        self.t.update(over)

    def run(self, name, params=None):
        self.calls.append((name, dict(params or {})))
        got = self.t.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _dims(runner, top=10):
    conn, apps = collectors.collect_conn_and_apps(runner, TH, top)
    assert conn.dimension == model.DIM_CONN and apps.dimension == model.DIM_CONN_APPS
    return conn, apps


def test_apps_are_summed_across_addresses_and_kernel_threads_are_left_out():
    _conn, d = _dims(_Runner())
    assert d.headers == connapps.HEADERS
    assert [r[0] for r in d.rows] == ["order-svc", "report-svc", app_conns.UNSET_APP]
    assert d.rows[0][:4] == ["order-svc", "600", "580", "2"], "两台主机合成一行,空闲 580"
    assert d.rows[0][4] == "1.0 小时" and d.rows[0][5] == "20 秒前", "最晚一条取两台里最近建立的那条"
    assert d.rows[1][4] == "3.0 天"
    assert d.headline.startswith("全部客户端连接 780 条（按应用名合计，不分客户端地址，不含内核后台线程）：order-svc 共 600 条")


def test_the_same_script_and_limit_as_the_login_summary():
    r = _Runner()
    _dims(r)
    assert (app_conns.SCRIPT, {"limit": app_conns.ROW_LIMIT}) in r.calls
    assert sum(1 for n, _p in r.calls if n == app_conns.SCRIPT) == 1, "两维共用一次取数"


def test_connections_headline_names_the_top_apps():
    conn, _d = _dims(_Runner())
    assert conn.headline.startswith("共 780：active 20、idle 760、IIT 0；")
    assert conn.headline.endswith("连接最多的应用：order-svc 600 条（空闲 580，最晚一条 20 秒前建立）、"
                                  "report-svc 150 条（空闲 150，最晚一条 2.0 小时前建立）、"
                                  "%s 30 条（空闲 30，最晚一条 1 分钟前建立）" % app_conns.UNSET_APP)


def test_rows_follow_top_and_the_rest_is_summed():
    _conn, d = _dims(_Runner(), top=1)
    assert [r[0] for r in d.rows] == ["order-svc", "其余 2 个应用"] and d.rows[1][1:3] == ["180", "180"]


def test_connection_usage_over_the_threshold_names_the_biggest_app():
    _conn, d = _dims(_Runner(backends=980))
    f = d.findings[0]
    assert f.code == "CONN_TOP_APP" and f.severity == model.Severity.WARN
    assert f.metric == "连接最多的应用 order-svc", "应用名进指标,台账据此认出对象"
    assert f.value == "600 条（占全部客户端连接 77%，最晚一条 20 秒前建立）"
    assert "98%（980/1000）" in f.evidence and "来自 2 个客户端地址" in f.evidence


def test_severity_follows_the_connection_usage_and_low_usage_has_no_finding():
    _c, notice = _dims(_Runner(backends=850))
    assert [f.severity for f in notice.findings] == [model.Severity.NOTICE]
    _c, quiet = _dims(_Runner(backends=300))
    assert quiet.findings == []
    _c, unknown = _dims(_Runner(**{"health.overview": access.QueryError("超时")}))
    assert unknown.available and unknown.findings == [], "使用率取不到时不判,表照出"


def test_old_body_without_time_columns_still_gives_counts_and_says_why():
    old = [_grp("order-svc", "10.0.0.1", "idle", 5, old_body=True), _grp("report-svc", "10.0.0.3", "idle", 2,
                                                                          old_body=True)]
    conn, d = _dims(_Runner(apps=old))
    assert d.available and d.rows[0][:2] == ["order-svc", "5"] and d.rows[0][4:] == ["取不到", "取不到"]
    assert "旧正文" in d.headline and "旧正文" in d.note
    assert "order-svc 5 条（空闲 5）" in conn.headline and "最晚一条" not in conn.headline


def test_script_error_degrades_only_the_app_table():
    conn, d = _dims(_Runner(**{"env.app_connections": access.QueryError("权限不足")}))
    assert d.available is False and "权限不足" in d.note
    assert conn.available and conn.headline == "共 780：active 20、idle 760、IIT 0", "Connections 维度不受影响"


def test_a_full_fetch_says_the_totals_may_be_short():
    rows = [_grp("svc%03d" % i, "10.0.0.%d" % (i % 200), "idle", 1) for i in range(app_conns.ROW_LIMIT)]
    _conn, d = _dims(_Runner(apps=rows))
    assert "合计可能偏少" in d.headline


def test_no_client_connections_is_said_plainly():
    conn, d = _dims(_Runner(apps=[_grp("WDRSnapshot", "local", "idle", 1)]))
    assert d.available and d.rows == [] and d.headline.startswith("没有客户端连接")
    assert "连接最多的应用" not in conn.headline


def test_include_conn_text_report_shows_the_app_table():
    """直接跑 --include conn(不经 record)时,文字报告里也要看得到是哪些应用占的连接。"""
    ev = health.run_health(_Runner(), ["conn"], [], 10, TH, sub_results=[])
    assert [d.dimension for d in ev.dims] == [model.DIM_CONN, model.DIM_CONN_APPS]
    out = report.render_health(ev)
    assert "## Connections by App" in out and "| order-svc | 600 | 580 | 2 |" in out
    assert "CONN_TOP_APP" in out or "连接最多的应用 order-svc" in out
    ev = health.run_health(_Runner(), ["overview"], ["conn"], 10, TH, sub_results=[])
    assert model.DIM_CONN_APPS not in [d.dimension for d in ev.dims], "--exclude conn 两张一起排除"
