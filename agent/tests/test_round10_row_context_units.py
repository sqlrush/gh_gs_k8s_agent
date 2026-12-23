from dataclasses import replace

from common.skillrecord import whitelist
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive

COLS = ["datname", "application_name", "usename", "state", "query", "xact_start"]
AT = "2031-01-03 10:20:30"


def row(sql, start, app="billing"):
    return dict(zip(COLS, ["db", app, "reader", "idle in transaction", sql, start]))


def test_group_readings_from_same_sample():
    from common.skillrecord.row_context import group_readings
    update = "UPDATE app.bill SET paid = 1, balance = 30 WHERE id=100"
    rows = [row(update, "2031-01-03 09:10:00"), row(update, "2031-01-03 10:18:30"),
            row("SELECT * FROM app.bill WHERE key='test-secret' FOR UPDATE", None),
            row(update, AT, "another"), dict(row(update, AT), state="active")]
    groups = group_readings(COLS, rows, sampled_at=AT, truncated=True)
    assert [g.count for g in groups] == [2, 1, 1]
    assert groups[0].recent == 1 and groups[0].refs == (1, 2)
    assert "paid" in groups[0].text and "balance" in groups[0].text and "样本" in groups[0].text
    assert "FOR UPDATE" in groups[1].text and "test-secret" not in str(groups) and groups[1].recent is None
    assert not group_readings(COLS[:3], rows, sampled_at=AT, truncated=False)
    assert group_readings(COLS, rows, sampled_at="", truncated=False)[0].recent is None


def test_grouped_local_sql_keeps_statement_and_range_in_echo():
    data = {"entry": {"id": "123", "name": "example"}, "fetched_at": AT,
            "columns": ["datname", "application_name", "usename", "query", "sessions", "oldest", "newest"],
            "rows": [["demo", "orders", "reader", "UPDATE t SET total=42, result='private'", "7",
                      "2031-01-03 08:00:00", "2031-01-03 09:15:00"]],
            "local_sql": "select ... count(*) as sessions from t where state='idle in transaction' group by query"}
    entry = next(e for e in whitelist.convert(data) if e["metric"] == "sessions")
    assert all(word in entry["summary"][:160] for word in ("08:00", "09:15", "UPDATE", "total", "result", "7"))
    assert "private" not in entry["summary"] and entry["value"] == 7


def test_raw_activity_is_summarized_before_display_limit():
    from common.wl import runflow
    from types import SimpleNamespace
    e = SimpleNamespace(id="800", name="activity", origin="site", exec_db="postgres",
                        parsed=SimpleNamespace(sources=["pg_stat_activity"], clause=lambda _: ""))
    plan = runflow.RunPlan(e, {}, now_text=AT)
    data = runflow.shape(plan, [row("select * from foo for update", AT)], AT)
    found = whitelist.convert(data)
    assert any("FOR UPDATE" in f["summary"] and "近10分钟" in f["summary"] for f in found)


def test_trigger_requires_positive_confirmation_before_recovery():
    a = EvidenceItem("E1", "triage.top_sql", "一条活动", metric="calls", value=2)
    ledger = EvidenceLedger("L", "node", "", query_text="升级后流水没增加，触发器有问题吗", items=(a,))
    text = render_degraded_inconclusive(ledger)
    assert "确认禁用" in text and "DBA" in text and "人工执行" in text and "ENABLE TRIGGER" in text
    other = render_degraded_inconclusive(replace(ledger, query_text="中间表是空的"))
    assert "ENABLE TRIGGER" not in other and "relpersistence" in other and "异常恢复" in other
