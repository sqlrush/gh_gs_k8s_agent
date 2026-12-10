"""登录环境档案:按应用汇总全部连接(不分客户端地址)。

原先登录摘要只按「应用@客户端地址」列连接最多的 3 组,其余写「另有 N 组未列出」;同一个应用分布在多台主机上时,
「谁占了连接」只能从前 3 组去拼,拼不出总数。现在钉住:
  1. 按应用名汇总全部分组(跨客户端地址、库、账号):总条数、各状态条数、来自几个客户端地址,多的在前;
  2. 内核后台线程不算进任何应用,也不算进合计;
  3. 应用多于展示上限时写明还剩几个应用、共多少条;取回的分组达到上限时写明合计可能偏少;
  4. 这一行与「接入应用连接」用同一个时刻标签(登录时采样 / 建档时的快照);
  5. 建档时取分组的上限与这里判断「取满」用的是同一个常量。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.env_profile import apps, collector, parsers, schema  # noqa: E402

TOTALS = "按应用汇总的连接"


def _row(app, ip, state="idle", cnt=1):
    return {"datname": "appdb", "usename": "app", "app_name": app, "client_ip": ip, "state": state,
            "conn_cnt": str(cnt), "max_xact_sec": "0", "oldest_conn_sec": "600", "newest_conn_sec": "60",
            "max_idle_sec": "30" if state == "idle" else "0"}


def _spread_rows():
    """一个应用摊在 10 个地址上(每个地址条数都不多),另一个应用集中在 2 个地址上。"""
    rows = [_row("svc-a", "192.0.2.%d" % (10 + i), "active", 30) for i in range(10)]
    rows += [_row("svc-b", "192.0.2.50", "idle", 200), _row("svc-b", "192.0.2.51", "idle", 190)]
    rows += [_row("svc-c", "192.0.2.60", "idle in transaction", 2), _row("svc-c", "192.0.2.60", "active", 3)]
    rows += [_row("WDRSnapshot", "local", "idle", 1), _row("Asp", "local", "active", 1)]
    return apps.parse_app_rows(rows)


def _line(text):
    return next(ln for ln in text.splitlines() if TOTALS in ln)


def test_an_app_spread_over_many_addresses_is_summed_into_one_total():
    groups = apps.by_app(_spread_rows())
    assert [(g["app_name"], g["conn_cnt"]) for g in groups] == [("svc-b", 390), ("svc-a", 300), ("svc-c", 5)]
    assert len(groups[1]["hosts"]) == 10 and groups[1]["states"] == {"active": 300}


def test_the_totals_line_lists_states_address_counts_and_the_grand_total():
    line = _line(apps.summary_line(_spread_rows()))
    assert "全部 695 条" in line and "不含内核后台线程" in line
    assert "svc-b 共 390 条（空闲 390；来自 2 个客户端地址；最早一条已连 10 分钟、最晚一条 1 分钟前建立）" in line
    assert "svc-a 共 300 条（活跃 300；来自 10 个客户端地址；最早一条已连 10 分钟、最晚一条 1 分钟前建立）" in line
    assert "svc-c 共 5 条（活跃 3、事务中空闲 2；来自 1 个客户端地址；最早一条已连 10 分钟、最晚一条 1 分钟前建立）" in line
    assert line.index("svc-b") < line.index("svc-a") < line.index("svc-c")
    assert "WDRSnapshot" not in line and "Asp" not in line


def test_the_per_address_line_is_kept_and_points_to_the_totals():
    text = apps.summary_line(_spread_rows())
    source = next(ln for ln in text.splitlines() if "接入应用连接" in ln)
    assert source.count("@") == apps.TOP_SOURCES and "另有 10 组未列出" in source and TOTALS in source


def test_more_apps_than_shown_are_counted_with_their_connections():
    rows = apps.parse_app_rows([_row("svc-%02d" % i, "192.0.2.%d" % i, "idle", 20 - i) for i in range(12)])
    line = _line(apps.summary_line(rows))
    assert line.count("个客户端地址") == apps.TOP_APPS
    rest = sum(20 - i for i in range(apps.TOP_APPS, 12))
    assert "另有 %d 个应用共 %d 条" % (12 - apps.TOP_APPS, rest) in line


def test_a_full_fetch_says_the_totals_may_be_short():
    rows = apps.parse_app_rows([_row("svc", "192.0.2.%d" % (i % 250), "idle", 1) for i in range(apps.ROW_LIMIT)])
    assert "合计可能偏少" in _line(apps.summary_line(rows))
    assert "合计可能偏少" not in _line(apps.summary_line(rows[:-1]))


def test_unknown_states_and_unnamed_apps_are_still_counted():
    rows = apps.parse_app_rows([_row("", "192.0.2.9", "fastpath function call", 2), _row("", "192.0.2.9", "idle", 1)])
    assert "（未设置应用名） 共 3 条（空闲 1、fastpath function call 2；来自 1 个客户端地址；最早一条已连 10 分钟、最晚一条 1 分钟前建立）" in _line(
        apps.summary_line(rows))


def test_only_kernel_threads_give_no_totals_line():
    rows = apps.parse_app_rows([_row("WDRSnapshot", "local"), _row("Asp", "local", "active")])
    assert TOTALS not in apps.summary_line(rows)


def test_the_totals_carry_the_same_snapshot_label_as_the_per_address_line():
    profile = schema.EnvProfile(config_layer=schema.ConfigLayer(apps=_spread_rows()),
                                built_at="2026-12-07T10:31:00+08:00")
    text = parsers.format_login_summary(profile, from_cache=True)
    assert "建档时 12-07 10:31 的快照，不是此刻" in _line(text)
    assert "登录时采样" in _line(parsers.format_login_summary(profile))


def test_the_collector_fetches_up_to_the_same_limit_the_summary_checks():
    calls = []

    class Runner:
        def run(self, script, values=None):
            calls.append((script, dict(values or {})))
            return []

    collector._fetch_app_connections(Runner())
    assert calls == [(apps.SCRIPT, {"limit": apps.ROW_LIMIT})]
    assert apps.ROW_LIMIT >= 200, "按应用汇总要取全部分组:各应用摊在多台主机、多种状态上时 50 组不够"


def test_inputs_are_not_mutated():
    rows = _spread_rows()
    before = [dict(r) for r in rows]
    apps.by_app(rows)
    apps.summary_line(rows)
    assert [dict(r) for r in rows] == before


# ---------------------------------------------------------------- 共用接口(登录摘要、体检、首诊同一份合计)

def _timed(app, ip, state, cnt, oldest, newest, idle):
    return {"datname": "appdb", "usename": "app", "app_name": app, "client_ip": ip, "state": state,
            "conn_cnt": str(cnt), "max_xact_sec": "0", "oldest_conn_sec": str(oldest),
            "newest_conn_sec": str(newest), "max_idle_sec": str(idle)}


def test_by_app_returns_the_agreed_fields_from_raw_rows():
    rows = [_timed("svc-a", "192.0.2.2", "idle", 40, 7200, 30, 3600),
            _timed("svc-a", "192.0.2.1", "idle", 10, 9000, 300, 5000),
            _timed("svc-a", "192.0.2.1", "active", 5, 86400, 5, 0)]
    (g,) = apps.by_app(rows)                                   # 原始行(字符串)直接给
    assert g["app_name"] == "svc-a" and g["conn_cnt"] == 55 and g["idle_cnt"] == 50
    assert g["states"] == {"idle": 50, "active": 5}
    assert g["hosts"] == ("192.0.2.1", "192.0.2.2") and g["host_cnt"] == 2
    assert (g["oldest_conn_sec"], g["newest_conn_sec"]) == (86400, 5)
    assert (g["idle_oldest_sec"], g["idle_newest_sec"], g["max_idle_sec"]) == (9000, 30, 5000)
    assert apps.by_app(apps.parse_app_rows(rows)) == apps.by_app(rows), "解析过的行与原始行结果一致"


def test_without_time_columns_the_times_are_none_not_zero():
    old = [{k: v for k, v in _timed("svc-a", "192.0.2.1", "idle", 3, 1, 1, 1).items() if not k.endswith("_sec")
            or k == "max_xact_sec"}]
    (g,) = apps.by_app(old)
    assert g["conn_cnt"] == 3 and g["idle_cnt"] == 3
    assert all(g[k] is None for k in ("oldest_conn_sec", "newest_conn_sec", "idle_oldest_sec", "idle_newest_sec",
                                      "max_idle_sec"))


def test_an_app_without_idle_connections_has_no_idle_times():
    (g,) = apps.by_app([_timed("svc-a", "192.0.2.1", "active", 3, 100, 10, 0)])
    assert g["idle_cnt"] == 0 and g["idle_oldest_sec"] is None and g["max_idle_sec"] is None


def test_old_whitelist_rows_show_no_connection_ages_in_the_totals():
    old = [{k: v for k, v in _row("svc-a", "192.0.2.1", "idle", 3).items()
            if k not in ("oldest_conn_sec", "newest_conn_sec", "max_idle_sec")}]
    line = _line(apps.summary_line(apps.parse_app_rows(old)))
    assert "svc-a 共 3 条（空闲 3；来自 1 个客户端地址）" in line and "最早一条" not in line.split("：", 1)[1]
