"""G3(v1.6.1):时段体检里按分钟、按应用的活跃会话走势(diag.asp_app_series,只读落表的 gs_asp)。

钉住:
  1. 脚本:只读、在 postgres 库执行、只读 gs_asp;采样时刻数按 sampleid 数、不受按库过滤影响;后台线程不进应用行;
     库名空串表示不限库,两个判空条件都在;起止与 LIMIT 写法同 lockwait.hist_*;
  2. 平均活跃会话 = 行数 ÷ 采样时刻数;合桶时是行数之和 ÷ 时刻数之和,不是各分钟平均再平均;
  3. 占位行(sample_rows = 0)只算分钟与时刻数;没有样本的分钟、开头 / 结尾缺口、截断都写进标题;
  4. 标题每次写明「只含活跃会话、空闲连接不留历史」;
  5. 旧白名单没有这条脚本 / 取数失败:只这一维不可用,写明原因,经 Guard 记成 MISSING;整条时段体检照常出报告。
"""
from __future__ import annotations

import datetime as dt
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "health", "aggregate", "render",
           "window", "counters", "asp_series"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import asp_series as A  # noqa: E402
import health  # noqa: E402
import window as W  # noqa: E402
from common import access  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.placeholder import ParamDef, render  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from model import DIM_WIN_ASP, DimResult  # noqa: E402


def t(s):
    return dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def row(minute, app, rows, points):
    return {"minute_ts": minute, "app_name": app, "sample_rows": str(rows), "sample_points": str(points),
            "avg_active": "%.2f" % (rows / float(points))}


# 10:00 order-api 12 行 / 6 个时刻(平均 2);10:01 没有客户端活跃(占位行);10:02 风暴:order-api 60 / 6、batch 3 / 6
STORM = [row("2026-12-07 10:00:00", "order-api", 12, 6), row("2026-12-07 10:00:00", "batch", 3, 6),
         row("2026-12-07 10:01:00", "", 0, 6),
         row("2026-12-07 10:02:00", "order-api", 60, 6), row("2026-12-07 10:02:00", "batch", 3, 6)]


# ---------------------------------------------------------------- 1. 脚本

def _rec():
    return Registry().find(A.ASP_APP_SERIES)


def test_script_is_readonly_on_postgres_and_reads_only_gs_asp():
    rec = _rec()
    assert rec.readonly is True and rec.database_type == routing.POSTGRES
    sql = rec.script_content
    assert "FROM gs_asp a" in sql and "dbe_perf" not in sql and "local_active_session" not in sql
    assert "count(DISTINCT s.sampleid)" in sql, "采样时刻数按 sampleid 数(同一次采样各行 sample_time 有微秒差)"
    assert "s.client_port IS NOT NULL" in sql, "后台线程不进应用行"
    m_part = sql[sql.index("m AS ("):sql.index("g AS (")]
    assert "datname" not in m_part and "client_port" not in m_part, "分母用全部样本,不受过滤影响"
    assert "LEFT JOIN g" in sql, "有样本但没有客户端活跃的分钟也要出一行"
    assert "'{{datname}}' IS NULL OR '{{datname}}' = ''" in sql
    assert "CAST('{{begin_time}}' AS TIMESTAMP)" in sql and "LIMIT {{limit}}" in sql


def test_script_params_render_with_empty_database_name():
    rec = _rec()
    assert [p.key for p in rec.params] == ["begin_time", "end_time", "datname", "limit"]
    sql = render(rec.script_content, [ParamDef(p.key, p.type) for p in rec.params],
                 {"begin_time": "2026-12-07 10:00:00", "end_time": "2026-12-07 11:00:00", "datname": "",
                  "limit": "3000"}, Settings())
    assert "{{" not in sql and "'' IS NULL OR '' = ''" in sql


def test_script_name_is_referenced_by_a_skill():
    text = (_SCRIPTS / "asp_series.py").read_text(encoding="utf-8")
    assert '"diag.asp_app_series"' in text


# ---------------------------------------------------------------- 2. 平均值

def test_avg_active_is_rows_over_sample_points():
    assert A.avg_active(12, 6) == pytest.approx(2.0)
    assert A.avg_active(0, 6) == 0.0
    assert A.avg_active(5, 0) is None, "没有采样时刻时是「无」,不是 0"


def test_per_minute_totals_and_placeholder_minute():
    s = A.parse(STORM)
    assert s.minutes == ["2026-12-07 10:00:00", "2026-12-07 10:01:00", "2026-12-07 10:02:00"]
    assert all(c.rows > 0 for c in s.cells), "占位行不进应用行"
    assert A.per_minute_totals(s) == [("2026-12-07 10:00:00", pytest.approx(2.5)),
                                      ("2026-12-07 10:01:00", 0.0),
                                      ("2026-12-07 10:02:00", pytest.approx(10.5))]


def test_bucket_average_is_sum_of_rows_over_sum_of_points():
    # 两分钟时刻数不同:10:00 有 2 个时刻、采到 10 行(平均 5);10:01 有 8 个时刻、采到 8 行(平均 1)。
    # 合成一桶应是 18 ÷ 10 = 1.8,不是 (5 + 1) ÷ 2 = 3
    s = A.parse([row("2026-12-07 10:00:00", "a", 10, 2), row("2026-12-07 10:01:00", "a", 8, 8)])
    assert A.buckets(s, max_rows=1) == [("2026-12-07 10:00:00", "2026-12-07 10:01:00")]
    assert [r[2] for r in A.table_rows(s)] == ["5.00", "1.00"], "60 行以内一分钟一行"
    assert A.table_rows(s, max_rows=1) == [["12-07 10:00 – 10:01", "10", "1.80", "a 1.80"]]


def test_many_minutes_are_merged_into_at_most_sixty_rows():
    rows = [row((t("2026-12-07 08:00:00") + dt.timedelta(minutes=i)).strftime(A.TS_FMT), "a", 6, 6)
            for i in range(150)]
    s = A.parse(rows)
    table = A.table_rows(s)
    assert len(table) <= A.MAX_TABLE_ROWS and len(table) == 50
    assert table[0][0] == "12-07 08:00 – 08:02" and table[0][1] == "18" and table[0][2] == "1.00"


def test_table_rows_list_top_apps_with_their_own_average():
    table = A.table_rows(A.parse(STORM))
    assert table[2] == ["12-07 10:02", "6", "10.50", "order-api 10.00、batch 0.50"]
    assert table[1][2] == "0.00" and table[1][3] == "—"


def test_empty_app_name_is_labelled():
    s = A.parse([row("2026-12-07 10:00:00", "", 6, 6)])
    assert A.NO_APP in A.table_rows(s)[0][3]


# ---------------------------------------------------------------- 3. 标题:峰值、缺口、截断

def test_headline_names_peak_minute_app_and_scope():
    d = A.build_dim(A.parse(STORM), t("2026-12-07 10:00:00"), t("2026-12-07 10:03:00"))
    assert d.available and d.dimension == DIM_WIN_ASP
    assert "峰值 10.50（10:02，主要是 order-api 10.00、batch 0.50）" in d.headline
    assert "中位数 2.50" in d.headline and "（3 分钟）" in d.headline
    assert A.SCOPE_NOTE in d.headline, "每次都写明只含活跃会话"
    assert "截断" not in d.headline and "没有落表样本" not in d.headline


def test_gaps_at_start_end_and_holes_are_named():
    s = A.parse([row("2026-12-07 10:05:00", "a", 6, 6), row("2026-12-07 10:08:00", "a", 6, 6)])
    text = A.gap_text(s, t("2026-12-07 10:00:00"), t("2026-12-07 12:00:00"))
    assert "开头 12-07 10:00 – 10:05 没有落表样本" in text
    assert "最后 12-07 10:09 – 12:00 没有落表样本（多半还在内存里没落表" in text
    assert "中间有 2 分钟没有样本" in text


def test_no_gap_when_window_is_covered():
    s = A.parse(STORM)
    assert A.gap_text(s, t("2026-12-07 10:00:30"), t("2026-12-07 10:03:00")) == ""


def test_truncation_is_reported():
    rows = [row("2026-12-07 10:00:00", "a%d" % i, 1, 6) for i in range(5)]
    s = A.parse(rows, limit=5)
    assert s.truncated
    d = A.build_dim(s, t("2026-12-07 10:00:00"), t("2026-12-07 10:01:00"))
    assert "被截断" in d.headline and "缩短时段" in d.headline


def test_no_samples_in_window_cannot_be_looked_back():
    d = A.build_dim(A.parse([]), t("2026-12-07 10:00:00"), t("2026-12-07 11:00:00"))
    assert not d.available and d.headline == "回看不了"
    assert "没有样本" in d.note and "空闲连接本来就不采" in d.note


# ---------------------------------------------------------------- 4. 取数与降级

class _Runner:
    def __init__(self, rows=None, exc=None, registered=True):
        self.rows, self.exc, self.calls = rows or [], exc, []
        self.client = type("C", (), {"registered": lambda _s, name: registered})()

    def run(self, script, values=None):
        self.calls.append((script, dict(values or {})))
        if self.exc:
            raise self.exc
        return self.rows


def test_fetch_passes_window_database_and_limit():
    r = _Runner(STORM)
    d = A.series_dim(r, t("2026-12-07 10:00:00"), t("2026-12-07 10:03:00"))
    assert d.available
    assert r.calls == [(A.ASP_APP_SERIES, {"begin_time": "2026-12-07 10:00:00", "end_time": "2026-12-07 10:03:00",
                                           "datname": "", "limit": A.ROW_LIMIT})]


def test_bad_database_name_is_refused_before_running():
    r = _Runner(STORM)
    d = A.series_dim(r, t("2026-12-07 10:00:00"), t("2026-12-07 10:03:00"), datname="x' OR '1'='1")
    assert not d.available and "不是合法标识符" in d.note and r.calls == []


def test_query_error_degrades_only_this_dimension():
    d = A.series_dim(_Runner(exc=access.QueryError("脚本 diag.asp_app_series 不存在")),
                     t("2026-12-07 10:00:00"), t("2026-12-07 10:03:00"))
    assert not d.available and d.headline == "不可用"
    assert "脚本 diag.asp_app_series 不存在" in d.note and "时段负载" in d.note


def test_old_whitelist_without_the_script_is_named_through_the_guard():
    guard = stale.Guard(_Runner(registered=False))
    d = A.series_dim(guard, t("2026-12-07 10:00:00"), t("2026-12-07 10:03:00"))
    assert not d.available and "没有登记" in d.note
    assert [(f.script, f.kind) for f in guard.found] == [(A.ASP_APP_SERIES, stale.MISSING)]


def test_connections_instant_note_points_to_the_new_dimension():
    conn = next(d for d in W.dims_unavailable_instant() if d.dimension == "Connections")
    assert "空闲连接内核不留历史" in conn.note and DIM_WIN_ASP in conn.note


# ---------------------------------------------------------------- 5. 整条时段体检

BASE = dict(db_time_us=9_000_000_000, cpu_time_us=2_000_000_000, xact_commit=5_000_000, xact_rollback=100,
            deadlocks=3, temp_bytes=1 << 30, blks_read=10_000_000, blks_hit=900_000_000, ckpt_timed=500, ckpt_req=20)
END = dict(BASE, db_time_us=BASE["db_time_us"] + 600_000_000, cpu_time_us=BASE["cpu_time_us"] + 300_000_000,
           xact_commit=BASE["xact_commit"] + 10_000)
SNAPS = {10: "2026-12-07 09:59:00", 11: "2026-12-07 10:04:00"}


class _HealthRunner:
    """时段体检要用的几条脚本;asp=None 时 diag.asp_app_series 报「不存在」(旧白名单)。"""

    def __init__(self, asp):
        self.asp = asp

    def run(self, script, params):
        kv = lambda c: [{"item": k, "value": str(v)} for k, v in c.items()]  # noqa: E731
        if script == "health.live_counters":
            return kv(dict(END, now="2026-12-07 12:00:00", postmaster_start="2026-12-01 00:00:00",
                           stats_reset="2026-12-01 00:00:00"))
        if script == "wdr.snapshots":
            return [{"snapshot_id": str(i), "start_ts": s, "end_ts": s} for i, s in SNAPS.items()]
        if script == "health.snap_counters":
            return kv(BASE if params.get("snap") == 10 else END)
        if script == "health.snap_waits":
            return []
        if script == A.ASP_APP_SERIES and self.asp is not None:
            return self.asp
        raise access.QueryError("脚本 %s 不存在" % script)


@pytest.fixture()
def rdir(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path))
    monkeypatch.setattr(health.common.config, "resolved_name", lambda c: "og")
    monkeypatch.setattr(W, "topsql_dim", lambda *a, **k: DimResult(dimension=W.DIM_WIN_TOPSQL, available=True))
    monkeypatch.setattr(W, "lock_dim", lambda *a, **k: DimResult(dimension=W.DIM_LOCKS, available=True,
                                                                  headline="桩"))
    return tmp_path


def test_past_window_report_carries_the_active_session_trend(rdir, monkeypatch, capsys):
    monkeypatch.setattr(health.access, "for_conn", lambda *a, **k: _HealthRunner(STORM))
    assert health.main(["-c", "og", "--from", "2026-12-07 10:00:00", "--to", "2026-12-07 10:03:00"]) == 0
    out = capsys.readouterr().out
    assert "## Window Active Sessions by App" in out
    assert "峰值 10.50（10:02，主要是 order-api 10.00、batch 0.50）" in out
    assert "| 12-07 10:02 | 6 | 10.50 | order-api 10.00、batch 0.50 |" in out


def test_old_whitelist_keeps_the_rest_of_the_window_report(rdir, monkeypatch, capsys):
    monkeypatch.setattr(health.access, "for_conn", lambda *a, **k: _HealthRunner(None))
    assert health.main(["-c", "og", "--from", "2026-12-07 10:00:00", "--to", "2026-12-07 10:03:00"]) == 0
    out = capsys.readouterr().out
    assert "## Window Active Sessions by App\n\n> 不可用" in out
    assert "## Window Load" in out and "按应用的活跃会话走势取不到" in out
