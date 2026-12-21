"""SQL 优化:语句用到的表最近一次 ANALYZE 的时刻记进台账,并与计划变化的小时对照(v1.7.3 rc8)。

起因(通用机制):统计收集后缓存计划失效、重新生成,倾斜列上的估算处在刀锋时连接方式会翻面。sqltune 的
Statistics Freshness 一节有 LAST_AUTOANALYZE,但 JSON 不带它,record 记不进台账;模型想点 --dims 记,
也点不到(表统计里没有这两列)。plan-branch 只写一条计划证据,计划变化与通用计划估算也只在报告正文里。钉住:
  · JSON 的 evidence 带 freshness;
  · 每张表最近一次自动 / 手工 ANALYZE 各记一条(从未收集过的不记),对象是表与语句号,口径是收集那一刻;
  · 收集时刻落在计划变化的那一小时内,或在变化前后两份计划之间时,摘要写明是哪一次变化;都不是时不写关系;
  · plan-branch 的计划证据接上计划变化、统计收集时刻、通用计划估算三句;首诊按计划变化给候选起标题,
    不按此刻现做的估算计划里的扫描方式起;
  · 此刻在跑的这一次与变化之后的计划相同时,写明那份是变化之后的计划、变化前是什么,不说「慢不在计划形状上」。
  · (rc9)对得上某次变化的收集时刻写成这次换计划的触发,与换计划同一句(分开写时回答漏了触发的时刻);
    收集时刻按变化前的计划(同一指纹)最后记下的小时比;计划变化那句写明别的时段没有换计划的读数,问到时只能写成推测。
名字与时刻都是合成的。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("sqltune", "evidence", "placeholder", "ledgerfacts", "sqlinflight", "sqltrend", "genericskew"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import evidence as E  # noqa: E402
import ledgerfacts as LF  # noqa: E402
import placeholder  # noqa: E402
import sqltrend as T  # noqa: E402
import sqltune as S  # noqa: E402
from common import skillrecord  # noqa: E402
from common.skillrecord import analyze_moment as AM  # noqa: E402
from common.skillrecord import sqltune as rec  # noqa: E402

SQL = "select d.k, count(1) from s.t_def d join s.t_run r on r.k = d.k where d.g = $1 group by d.k"
PLAN = "HashAggregate  (cost=1.00..2.00 rows=10 width=8)\n  ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=10 width=8)"
CHANGE = {"hour": "2026-03-02 01:00", "before_hour": "2026-02-24 02:00", "before_plan": "", "after_plan": ""}


def _fresh(auto, manual="never"):
    return [E.StatsFreshness("s", "t_run", 3_000_000, 10, manual, auto, 0, 5),
            E.StatsFreshness("s", "t_def", 500_000, 0, "never", "never", 0, 0)]


def _payload(auto, manual="never", changes=(), history=()):
    ev = E.Evidence(sql=SQL, version="og", plan=PLAN, analyzed=False, freshness=_fresh(auto, manual))
    tr = S.TuneResult(original_sql=SQL, substitution=placeholder.substitute(SQL, [], []), evidence=ev)
    payload = dict(S._to_jsonable(tr), sql_id="4242")
    trend = dict(payload["trend"] or {}, changes=[dict(c) for c in changes])
    return dict(payload, trend=dict(trend, history=[dict(h) for h in history]) if history else trend)


def _analyze(items):
    return [i for i in items if i["category"] == rec.CATEGORY_ANALYZE]


def test_json_carries_freshness_and_each_analyze_moment_becomes_a_reading():
    payload = _payload("2026-03-02 01:46:22", manual="2026-02-01 03:00:00")
    assert payload["evidence"]["freshness"][0]["last_autoanalyze"] == "2026-03-02 01:46:22"
    got = _analyze(skillrecord.convert("gaussdb-sqltune", payload))
    assert [(i["metric"], i["value"]) for i in got] == [("最近一次自动 ANALYZE", "2026-03-02 01:46:22"),
                                                        ("最近一次手工 ANALYZE", "2026-02-01 03:00:00")]
    assert all(i["objects"] == ["s.t_run", "4242"] for i in got), "对象是表与语句号;从未收集过的表不记"
    assert got[0]["ts"] == "2026-03-02 01:46:22" and got[0]["scope"].startswith("2026-03-02 01:46:22")
    assert "s.t_run、4242 的 最近一次自动 ANALYZE = 2026-03-02 01:46:22" in got[0]["summary"]


def test_moment_inside_the_change_hour_names_that_change():
    got = _analyze(skillrecord.convert("gaussdb-sqltune", _payload("2026-03-02 01:46:22", changes=[CHANGE])))
    assert got[0]["summary"].endswith(AM.IN_CHANGE_HOUR % ("2026-03-02 01:00", "2026-02-24 02:00"))
    assert "计划变化的那一小时 2026-03-02 01:00 内" in got[0]["summary"] and "先后取不到" in got[0]["summary"]


def test_moment_between_the_two_plans_and_unrelated_moments():
    between = _analyze(skillrecord.convert("gaussdb-sqltune", _payload("2026-03-01 23:10:00", changes=[CHANGE])))
    assert between[0]["summary"].endswith(AM.BETWEEN_PLANS % ("2026-02-24 02:00", "2026-03-02 01:00"))
    for later in ("2026-03-02 02:00:00", "2026-02-24 02:30:00"):     # 变化那一小时之后 / 旧计划那一小时之内
        got = _analyze(skillrecord.convert("gaussdb-sqltune", _payload(later, changes=[CHANGE])))
        assert got[0]["summary"].endswith("= %s" % later), "对不上任何一次变化时不写关系"


# 旧计划的正文只在 02-24 记了一次,同一指纹此后每晚照记(不带正文),03-02 01:00 换了计划(合成)
KEPT_OLD = [{"hour": h, "runs": 3, "avg_ms": 5000.0, "max_ms": 5100.0, "plan_sig": sig, "plan": ""}
            for h, sig in (("2026-02-24 02:00", "h"), ("2026-02-28 02:00", "h"), ("2026-03-01 02:00", "h"),
                           ("2026-03-02 01:00", "n"))]


def test_record_compares_moments_with_the_last_hour_the_old_plan_was_still_recorded():
    early = _analyze(skillrecord.convert("gaussdb-sqltune", _payload("2026-03-01 00:30:00", changes=[CHANGE],
                                                                     history=KEPT_OLD)))
    assert early[0]["summary"].endswith("= 2026-03-01 00:30:00"), "旧计划还在跑的那几天里的收集不说成在两份计划之间"
    late = _analyze(skillrecord.convert("gaussdb-sqltune", _payload("2026-03-01 05:00:00", changes=[CHANGE],
                                                                    history=KEPT_OLD)))
    assert late[0]["summary"].endswith(AM.BETWEEN_PLANS % ("2026-03-01 02:00", "2026-03-02 01:00"))
    inside = _analyze(skillrecord.convert("gaussdb-sqltune", _payload("2026-03-02 01:46:22", changes=[CHANGE],
                                                                      history=KEPT_OLD)))
    assert inside[0]["summary"].endswith(AM.IN_CHANGE_HOUR % ("2026-03-02 01:00", "2026-03-01 02:00"))


def test_old_until_reads_json_rows_and_history_objects_alike():
    assert AM.old_until(KEPT_OLD, "2026-03-02 01:00", "2026-02-24 02:00") == "2026-03-01 02:00"
    objs = T.parse_history([dict(r, query_plan="") for r in KEPT_OLD])
    assert AM.old_until(objs, "2026-03-02 01:00", "2026-02-24 02:00") == "2026-03-01 02:00"
    assert AM.old_until((), "2026-03-02 01:00", "2026-02-24 02:00") == "2026-02-24 02:00", "没有语句历史时照旧"
    other = [dict(r, plan_sig="x") if r["hour"] == "2026-03-01 02:00" else r for r in KEPT_OLD]
    assert AM.old_until(other, "2026-03-02 01:00", "2026-02-24 02:00") == "2026-02-28 02:00", "只认同一指纹"
    assert AM.spans([CHANGE]) == [("2026-03-02 01:00", "2026-02-24 02:00")]


def test_payload_without_freshness_still_converts():
    payload = _payload("2026-03-02 01:46:22")
    old = dict(payload, evidence={k: v for k, v in payload["evidence"].items() if k != "freshness"})
    assert _analyze(skillrecord.convert("gaussdb-sqltune", old)) == []


# ---------------------------------------------------------------- plan-branch 写台账那一路(ledgerfacts)

_HASH = ("HashAggregate  (cost=1.00..2.00 rows=10 width=8)\n"
         "  ->  Hash Join  (cost=1.00..2.00 rows=10 width=8)\n"
         "        ->  Seq Scan on t_run r  (cost=0.00..1.00 rows=10 width=8)\n"
         "        ->  Hash  (cost=1.00..1.00 rows=10 width=8)\n"
         "              ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=10 width=8)\n")
_NEST = ("HashAggregate  (cost=1.00..2.00 rows=1 width=8)\n"
         "  ->  Nested Loop  (cost=0.00..2.00 rows=1 width=8)\n"
         "        ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=1 width=8)\n"
         "              Filter: (g = $1)\n"
         "        ->  Index Scan using idx_run_k on t_run r  (cost=0.00..1.00 rows=1 width=8)\n")


def _flipped_trend():
    """语句历史里两份计划:旧的哈希连接、新的嵌套循环(合成)。"""
    rows = [{"hour": "2026-02-24 02:00", "runs": "3", "avg_ms": "5000", "max_ms": "5100", "plan_sig": "h", "query_plan": _HASH},
            {"hour": "2026-03-02 01:00", "runs": "2", "avg_ms": "300000", "max_ms": "300100", "plan_sig": "n",
             "query_plan": _NEST}]
    hist = T.parse_history(rows)
    stats = T.Stats(calls=9, avg_ms=5000.0, max_ms=300100.0, min_ms=4000.0, total_ms=45000.0, cpu_ms=0, io_ms=0)
    return T.TrendReport(stats=stats, history=hist, changes=T.plan_changes(hist))


def _flipped_tr(auto):
    skew = E.Finding("generic_plan_skew", "warn", "t_def.g = $1：通用计划（不看绑定值）只估约 100 行", "advice")
    ev = E.Evidence(sql=SQL, version="og", plan=PLAN, analyzed=False, freshness=_fresh(auto), findings=[skew])
    return S.TuneResult(original_sql=SQL, substitution=placeholder.substitute(SQL, [], []), evidence=ev,
                        trend=_flipped_trend())


def _sentence(text, head):
    """计划证据里以 head 开头的那一句(到下一个句号为止)。"""
    return text[text.index(head):].split("。")[0]


def test_plan_evidence_carries_the_change_the_analyze_moment_and_the_generic_estimate():
    base = "本次语句 x。估算执行计划：y。已核对索引目录：z"
    text = LF.with_facts(base, _flipped_tr("2026-03-02 01:46:22"))
    change = _sentence(text, AM.CHANGE_HEAD)
    assert ("2026-03-02 01:46:22 s.t_run 最近一次自动 ANALYZE 更新统计信息的同一小时里(先后取不到),"
            "2026-03-02 01:00 那一小时起换了计划,变化前(2026-02-24 02:00)是 HashAggregate / Hash Join") in change, \
        "落在变化那一小时内的收集时刻写成这次换计划的触发,与换计划同一句,先后取不到照写"
    assert AM.ANALYZE_HEAD not in text, "已写成触发的不再另起一句"
    assert text.index(AM.SKEW_HEAD) > text.index(AM.CHANGE_HEAD)
    assert "s.t_def" not in change, "从未收集过的表不写"
    assert LF.with_facts(base, SimpleNamespace(trend=None, runtime_plan="", runtime_plan_pid=0)) == base


def test_a_moment_between_the_two_plans_is_the_trigger_and_unrelated_moments_keep_their_own_sentence():
    text = LF.with_facts("计划证据", _flipped_tr("2026-03-01 23:10:00"))
    change = _sentence(text, AM.CHANGE_HEAD)
    assert "2026-03-01 23:10:00 s.t_run 最近一次自动 ANALYZE 更新统计信息后,2026-03-02 01:00 那一小时起换了计划" in change
    assert "先后取不到" not in change and AM.ANALYZE_HEAD not in text
    for later in ("2026-03-02 02:00:00", "2026-02-24 02:30:00"):     # 变化那一小时之后 / 旧计划那一小时之内
        text = LF.with_facts("计划证据", _flipped_tr(later))
        assert "更新统计信息" not in _sentence(text, AM.CHANGE_HEAD), "对不上的时刻不算触发"
        assert _sentence(text, AM.ANALYZE_HEAD).endswith("s.t_run 最近一次自动 ANALYZE " + later), "照旧单列,不写关系"


def _row(hour, sig, plan=""):
    return {"hour": hour, "runs": "3", "avg_ms": "5000", "max_ms": "5100", "plan_sig": sig, "query_plan": plan}


def _kept_old_tr(auto):
    """旧计划的正文只在 02-24 记了一次,同一指纹此后每晚照记(不带正文),03-02 01:00 换成嵌套循环(合成)。"""
    rows = [_row("2026-02-24 02:00", "h", _HASH), _row("2026-02-28 02:00", "h"), _row("2026-03-01 02:00", "h"),
            _row("2026-03-02 01:00", "n", _NEST)]
    hist = T.parse_history(rows)
    tr = _flipped_tr(auto)
    return S.TuneResult(original_sql=tr.original_sql, substitution=tr.substitution, evidence=tr.evidence,
                        trend=T.TrendReport(history=hist, changes=T.plan_changes(hist)))


def test_moments_are_compared_with_the_last_hour_the_old_plan_was_still_recorded():
    early = LF.with_facts("计划证据", _kept_old_tr("2026-03-01 00:30:00"))     # 旧计划此后还记了一晚
    change = _sentence(early, AM.CHANGE_HEAD)
    assert "变化前(2026-02-24 02:00)是 HashAggregate / Hash Join" in change
    assert ",变化前的计划一直记到 2026-03-01 02:00 那一小时" in change
    assert "更新统计信息" not in change, "旧计划还在跑的那几天里的收集不算换计划的触发"
    assert _sentence(early, AM.ANALYZE_HEAD).endswith("s.t_run 最近一次自动 ANALYZE 2026-03-01 00:30:00"), \
        "也不说成在两份计划之间"
    late = _sentence(LF.with_facts("计划证据", _kept_old_tr("2026-03-01 05:00:00")), AM.CHANGE_HEAD)
    assert "2026-03-01 05:00:00 s.t_run 最近一次自动 ANALYZE 更新统计信息后,2026-03-02 01:00 那一小时起换了计划" in late
    assert LF.old_until(None, _change(_NEST)) == "2026-02-24 02:00", "没有语句历史时按变化前那份计划记下的小时"


def test_other_periods_without_a_plan_change_reading_are_worded_as_a_guess():
    text = LF.change_sentence(_flipped_trend())
    assert text.endswith(LF.COVERAGE) and "。" not in text
    assert "问到别的时段只能写" in LF.COVERAGE and "只能推测是同一机制" in LF.COVERAGE
    rows = [_row("2026-02-2%d 02:00" % d, sig, plan) for d, sig, plan in
            ((1, "h", _HASH), (2, "n", _NEST), (3, "h", _HASH), (4, "n", _NEST))]
    hist = T.parse_history(rows)
    many = T.TrendReport(history=hist, changes=T.plan_changes(hist))
    assert len(many.changes) > LF.CHANGES_SHOWN and LF.COVERAGE not in LF.change_sentence(many), \
        "换计划没写全时不说别的时段没有读数"


def _change(after):
    return T.PlanChange(hour="2026-03-02 01:00", before_hour="2026-02-24 02:00", before_plan=_HASH, after_plan=after)


def test_the_change_names_the_worst_underestimated_scan_of_the_new_plan_when_actual_rows_are_there():
    actual = ("Nested Loop  (cost=0.00..2.00 rows=1 width=8) (actual time=1.0..9.0 rows=80000 loops=1)\n"
              "  ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=300 width=8) (actual time=0.1..5.0 rows=24000 loops=1)\n"
              "  ->  Seq Scan on t_run r  (cost=0.00..1.00 rows=20000 width=8) (actual time=0.1..5.0 rows=30000 loops=1)\n")
    text = LF.change_sentence(SimpleNamespace(changes=(_change(actual),)))
    assert text.startswith(AM.CHANGE_HEAD) and "变化后是 Nested Loop / Seq Scan on t_def d" in text
    assert text.endswith(";变化后计划里少估最严重的扫描节点:t_def 估算 300 行、实际 24000 行,少估 80.0 倍" + LF.COVERAGE), text
    assert "。" not in text, "仍是计划证据里的一句"
    for plan in (_NEST, actual.replace("rows=300 ", "rows=20000 ")):     # 只有估算、或都没少估:不写
        assert "少估" not in LF.change_sentence(SimpleNamespace(changes=(_change(plan),)))


# ---------------------------------------------------------------- 首诊按计划证据给计划候选起标题

def test_triage_titles_a_changed_plan_by_the_change_not_by_the_fresh_scan():
    from common.triage import candidates as C
    base = "本次语句 x。估算执行计划：Seq Scan on t_def。已核对索引目录：z"
    assert C._plan_title(base) == "指定查询的计划使用全表扫描"
    changed = LF.with_facts(base, _flipped_tr("2026-03-02 01:46:22"))
    assert C._plan_title(changed) == C.PLAN_CHANGED_TITLE + C.GENERIC_SKEW_TITLE
    no_skew = LF.with_facts(base, S.TuneResult(original_sql=SQL, substitution=placeholder.substitute(SQL, [], []),
                                               evidence=E.Evidence(sql=SQL, version="og", plan=PLAN, analyzed=False),
                                               trend=_flipped_trend()))
    assert C._plan_title(no_skew) == C.PLAN_CHANGED_TITLE


# ---------------------------------------------------------------- 在途执行与计划变化之后的计划相同(sqlinflight)

import sqlinflight as I  # noqa: E402


def test_running_on_the_changed_plan_is_not_called_plan_independent():
    inf = I.build(_flipped_trend(), 77, "2026-03-02 01:56:36", "2026-03-02 02:03:10", _NEST)
    assert inf.same_plan is True and inf.changed_hour == "2026-03-02 01:00" and inf.prior_hour == "2026-02-24 02:00"
    line = I.plan_line(inf)
    assert "不在计划形状上,看数据量与等待" not in line and "这份就是 2026-03-02 01:00 计划变化之后的计划" in line
    assert "变化前(2026-02-24 02:00)记下的是 `HashAggregate / Hash Join" in line
    sentence = I.ledger_sentence(T.TrendReport(inflight=inf))
    assert "那份是 2026-03-02 01:00 计划变化之后的计划,变化前 2026-02-24 02:00 记下的是 HashAggregate / Hash Join" in sentence


def test_running_on_the_old_plan_after_a_change_keeps_the_old_wording():
    back = I.build(_flipped_trend(), 77, "2026-03-02 01:56:36", "2026-03-02 02:03:10", _HASH)
    assert back.same_plan is False and back.changed_hour == ""        # 与最近记下的(变化后的)不同:照旧列两边
    assert "节点结构不同**" in I.plan_line(back)
