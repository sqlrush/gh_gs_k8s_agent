"""计划证据里的关键事实写进台账(1.6.1 r2):趋势、运行态计划、统计信息陈旧。

起因:台账里 sqltune 的条目只有估算计划和索引目录;Trend 的「突然变慢 / 持续变慢」、运行态计划、
限制说明里的「请 DBA ANALYZE」都停在报告正文里,首诊的处置候选与证据门核时没有实测可引。
钉住:趋势句接在计划证据摘要的索引目录之后(首诊按「突然变慢」定止血优先级认得出);
统计信息陈旧单列一条 metric=stale_stats,带统计行数、实时行数、计划里按几行估;record_plan 返回的仍是计划证据的编号。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("sqltrend", "ledgerfacts", "ledger_evidence"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import ledger_evidence as LE  # noqa: E402
import ledgerfacts as LF  # noqa: E402
import sqltrend as T  # noqa: E402
from common.evidence.ledger import EvidenceLedger  # noqa: E402
from common.triage import plan_actions  # noqa: E402


def _hour(i):
    day, hour = divmod(i, 24)
    return "2026-11-%02d %02d:00" % (1 + day, hour)


def _trend(levels):
    rows, calls, total = [], 0, 0.0
    for i, ms in enumerate([0.0] + list(levels)):
        if i:
            calls, total = calls + 100, total + 100 * ms
        rows.append({"snapshot_id": str(i), "snap_ts": _hour(i) + ":05", "calls": str(calls),
                     "total_us": str(int(total * 1000))})
    points, resets = T.hourly(rows)
    return T.TrendReport(points=points, resets=resets, jump=T.find_jump(points), shift=T.find_shift(points))


_PLAN = "Seq Scan on orders  (cost=0.00..1.01 rows=1 width=8)\n  Filter: (user_id = 7)"


def _tr(trend=None, limits=(), runtime="", tuples=0, live=50000):
    ev = SimpleNamespace(
        sql="select * from app.orders where user_id = 7", plan=_PLAN, analyzed=False, indexes=[],
        tables=[SimpleNamespace(schema="app", name="orders", cur_pages=900, tuples=tuples, size_mb=7.0)],
        freshness=[SimpleNamespace(table="orders", live_tuples=live, last_analyze="never")])
    return SimpleNamespace(evidence=ev, trend=trend, limits=limits, runtime_plan=runtime, runtime_plan_pid=4321,
                           verified_indexes=[], index_verify_note="")


def test_trend_sentences_follow_the_plan_summary_and_read_as_sudden():
    jump = _trend([20.0] * 30 + [400.0] * 4)
    text = LF.trend_sentence(jump)
    assert text.startswith("趋势(实测,WDR 快照相减):突然变慢:始于快照 %s 到快照 %s 之间,这一段平均" % (
        _hour(30), _hour(31)))
    assert "持续变慢:始于快照 %s 到快照 %s 之间" % (_hour(30), _hour(31)) in text and "到最近一小时仍未回落" in text
    assert "那一小时" not in text and "这一小时" not in text
    summary = LF.with_facts(LE.plan_summary(_tr().evidence), _tr(trend=jump))
    assert summary.index("已核对索引目录") < summary.index("趋势(实测")
    assert plan_actions.sudden(summary)                                   # 首诊据此定止血优先级
    assert LF.trend_sentence(_trend([20.0] * 40)) == "" and LF.trend_sentence(None) == ""


def test_runtime_plan_is_appended_and_capped():
    long_plan = "Nested Loop  (cost=0.00..1.00 rows=1 width=8)\n" + "x" * (LF.RUNTIME_MAX + 50)
    text = LF.runtime_sentence(_tr(runtime=long_plan))
    assert text.startswith("运行态计划(pid=4321,语句正在执行时取的):Nested Loop") and text.endswith("见 sqltune 输出)")
    assert LF.runtime_sentence(_tr()) == ""


def test_stale_statistics_become_their_own_ledger_item():
    stale = (("stale_stats", {"tables": "app.orders", "detail": "orders:从未 ANALYZE"}),)
    items = LF.stale_items(_tr(limits=stale), "2026-11-02T10:00:00+08:00")
    assert len(items) == 1
    item = items[0]
    assert (item.source, item.metric, item.objects) == ("sqltune.plan", "stale_stats", ("app.orders",))
    assert "app.orders 统计行数(reltuples)0,实时行数(n_live_tup)50000,上次 ANALYZE never" in item.summary
    assert "计划里这张表按 1 行估" in item.summary and "统计记成 0 行" in item.summary
    assert "DBA 在低峰人工执行" in item.summary
    assert LF.stale_items(_tr(), "t") == ()
    mild = LF.stale_items(_tr(limits=stale, tuples=40000, live=52000), "t")[0]
    assert "统计记成 0 行" not in mild.summary


def test_record_plan_appends_both_and_returns_the_plan_id(monkeypatch):
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="")
    saved = {}

    def _update(_path, current, fn):
        saved["ledger"] = fn(current)
        return saved["ledger"], None

    monkeypatch.setattr(LE, "load_ledger", lambda _p: ledger)
    monkeypatch.setattr(LE, "instance_key_for", lambda _c: "k")
    monkeypatch.setattr(LE, "update_ledger", _update)
    stale = (("stale_stats", {"tables": "app.orders"}),)
    tr = _tr(trend=_trend([20.0] * 30 + [400.0] * 4), limits=stale)
    eid = LE.record_plan("ledger.json", object(), tr.evidence, tr)
    items = saved["ledger"].items
    assert [i.metric for i in items] == ["observed_plan", "stale_stats"] and eid == items[0].id
    assert "突然变慢" in items[0].summary
    plain = LE.record_plan("ledger.json", object(), tr.evidence)              # 老的调用方式照旧只记一条
    assert saved["ledger"].items[-1].metric == "observed_plan" and plain == saved["ledger"].items[-1].id
