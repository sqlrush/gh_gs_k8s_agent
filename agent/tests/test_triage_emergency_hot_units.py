"""应急止血快报的此刻热点与累计榜背景(common/triage/emergency_hot.py,1.6.1-r2)。

机制:快报原先的「头号热点 SQL」是累计榜第一(自统计重置以来),常常是 COMMIT,不是此刻的热点;此刻在 CPU 上
集中的语句、拼常量的一拨会话都不在正文里。现在此刻热点从同一份会话采样里算(与首诊同一口径),
累计榜去掉事务控制与运维语句后取第一条,写明只作背景。
"""
from common.triage import emergency_hot
from test_triage_running_sql_units import _row  # noqa: E402
from test_triage_session_mix_units import _literal  # noqa: E402

TOP = [{"unique_sql_id": "11", "query": "COMMIT", "calls": "9000000", "total_sec": "5000000", "avg_ms": "0.5"},
       {"unique_sql_id": "12", "query": "VACUUM s6.t_a", "calls": "3", "total_sec": "90000", "avg_ms": "3000"},
       {"unique_sql_id": "13", "query": "SELECT * FROM s6.t_rep r JOIN s6.t_b b ON b.id = r.id", "calls": "40",
        "total_sec": "80000", "avg_ms": "2000000"}]


def _hot(n):
    return _row(600 + n, secs=0, status="none", event="none", sql_id="77", query="SELECT q FROM s6.t_q WHERE k = $1",
                app="app-q")


def test_hot_statement_and_literal_cohort_come_from_the_sample():
    rows = [*(_hot(n) for n in range(8)), *(_literal(n) for n in range(20))]
    lines = emergency_hot.hot_lines(rows, TOP)
    assert lines[0].startswith("- **此刻 CPU 热点语句**：此刻 1 次会话采样里") and "语句 77" in lines[0]
    assert "另有 20 个次是拼常量的那一拨" in lines[0]
    assert lines[1].startswith("- **此刻拼常量的一拨会话**：") and "应用 app-c" in lines[1]


def test_cumulative_top_skips_transaction_control_and_maintenance_and_is_background():
    (line,) = emergency_hot.hot_lines([], TOP)
    assert line.startswith("- **累计耗时第一（自统计重置以来的累计值，不对应此刻，只作背景）**：sql_id=13（累计总耗时 80000 秒）")
    assert "COMMIT" not in line


def test_nothing_to_say_without_sample_or_ranking():
    assert emergency_hot.hot_lines([], []) == []
    assert emergency_hot.cumulative_top(TOP[:2]) is None
