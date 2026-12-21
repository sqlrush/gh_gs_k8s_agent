"""SQL 优化:带绑定参数占位的计划与现做 EXPLAIN 连接方式不同时,写明是通用计划与按取值规划之差(v1.7.3 rc8)。

起因(通用机制):带 $n 的语句,sqltune 现做 EXPLAIN 前把占位符换成取值,优化器按值规划;应用预编译执行时在跑的那一次
可能是缓存的通用计划(条件里留着 $1)。两份连接方式不同时,只看估算计划会得出「计划没问题」。钉住:
  · 对照的那份(运行态计划,取不到时语句历史里最近记下的那份)条件里有 $n、现做的 EXPLAIN 代入过取值、连接方式不同,
    报告在 Runtime Plan 后面、台账计划证据后面各写一段,首诊按它给计划候选起标题;
  · 运行态计划条件里没有 $n、连接方式相同、没代入取值、运行态计划不是这条语句的,都不写。
表名、计划都是合成的。
"""
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("sqltune", "evidence", "placeholder", "ledgerfacts", "sqlinflight", "sqltrend", "genericskew", "bindcontrast",
           "tunemd"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import bindcontrast as B  # noqa: E402
import ledgerfacts as LF  # noqa: E402
import sqltrend as T  # noqa: E402
import tunemd  # noqa: E402
from common.skillrecord import analyze_moment as AM  # noqa: E402
from common.triage import candidates as C  # noqa: E402

FRESH = ("HashAggregate  (cost=1.00..2.00 rows=1 width=24)\n"
         "  ->  Hash Join  (cost=1.00..2.00 rows=1 width=42)\n"
         "        ->  Seq Scan on t_run r  (cost=0.00..1.00 rows=10 width=22)\n"
         "              Filter: ((g)::text = 'A'::text)\n"
         "        ->  Hash  (cost=1.00..1.00 rows=10 width=20)\n"
         "              ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=10 width=20)\n")
GENERIC = ("HashAggregate  (cost=1.00..2.00 rows=1 width=24)\n"
           "  ->  Nested Loop  (cost=0.00..2.00 rows=1 width=42)\n"
           "        ->  Seq Scan on t_def d  (cost=0.00..1.00 rows=2 width=20)\n"
           "              Filter: ((g)::text = ($1)::text)\n"
           "        ->  Index Scan using idx_run_g on t_run r  (cost=0.00..1.00 rows=7 width=22)\n"
           "              Index Cond: ((g)::text = ($1)::text)\n")
VALUED = GENERIC.replace("($1)::text", "'A'::text")


def _tr(runtime=GENERIC, placeholders=1, fresh=FRESH, trend=None, pid=77):
    return SimpleNamespace(substitution=SimpleNamespace(placeholders=placeholders),
                           evidence=SimpleNamespace(plan=fresh, findings=(), freshness=()),
                           runtime_plan=runtime, runtime_plan_pid=pid if runtime else 0, runtime_note="",
                           trend=trend)


def _recorded(plan):
    hist = T.parse_history([{"hour": "2026-03-02 01:00", "runs": "2", "avg_ms": "1000", "max_ms": "1100", "plan_sig": "n",
                             "query_plan": plan}])
    return T.TrendReport(history=hist, changes=T.plan_changes(hist))


def test_runtime_generic_plan_against_the_valued_explain_is_explained_in_report_and_ledger():
    c = B.contrast(_tr())
    assert c is not None and c.binds == ("$1",) and c.other == ("Nested Loop",) and c.fresh == ("Hash Join",)
    md = tunemd.runtime_section(_tr())
    assert md.index("## Runtime Plan") < md.index("此刻的运行态计划(pid=77)与上面的估算计划连接方式不同")
    assert "它的条件里是绑定参数占位 $1(规划时没代入取值,即缓存的通用计划),连接方式 Nested Loop" in md
    assert "连接方式 Hash Join" in md and "不能拿它说计划没问题" in md
    sentence = B.ledger_sentence(_tr())
    assert sentence.startswith(AM.CONTRAST_HEAD + "此刻的运行态计划(pid=77)的条件里是绑定参数占位 $1")
    assert sentence in LF.with_facts("本次语句 x。估算执行计划：y。已核对索引目录：z", _tr())


def test_recorded_plan_is_used_when_no_runtime_plan():
    sentence = B.ledger_sentence(_tr(runtime="", trend=_recorded(GENERIC)))
    assert "2026-03-02 01:00 记下的计划(语句历史)的条件里是绑定参数占位 $1" in sentence


def test_nothing_is_written_without_every_reading():
    assert B.contrast(_tr(runtime=VALUED)) is None, "运行态计划按取值规划(没有 $n):不归这里"
    assert B.contrast(_tr(fresh=GENERIC.replace("($1)::text", "'A'::text"))) is None, "连接方式相同"
    assert B.contrast(_tr(placeholders=0)) is None, "现做的 EXPLAIN 没代入取值"
    assert B.contrast(_tr(runtime="", trend=None)) is None
    foreign = _tr(trend=SimpleNamespace(inflight=SimpleNamespace(foreign=True), history=()))
    assert B.contrast(foreign) is None and B.markdown(foreign) == "", "运行态计划不是这条语句的:不比"
    assert B.joins("Nested Loop Semi Join  (cost=1 rows=1)\n  ->  Hash Left Join  (cost=1 rows=1)\n") == (
        "Nested Loop", "Hash Join")


def test_triage_titles_the_plan_by_the_contrast_not_by_the_fresh_scan():
    base = "本次语句 x。估算执行计划：Seq Scan on t_def。已核对索引目录：z"
    assert C._plan_title(LF.with_facts(base, _tr())) == C.BIND_CONTRAST_TITLE
    skewed = base + "。" + AM.SKEW_HEAD + "t_def.g = $1：通用计划只估约 10 行"
    assert C._plan_title(LF.with_facts(skewed, _tr())) == C.BIND_CONTRAST_TITLE + C.GENERIC_SKEW_TITLE
