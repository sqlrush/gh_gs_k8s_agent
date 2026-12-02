"""v1.5.6(2026-12-01)Harbor E04 —— 执行计划上方写明计划性质。

E04(事后内存分析):memanalyze 标的是「推断」,模型另跑 gaussdb-explain 拿到一棵计划,输出头只写
「来源:EXPLAIN 模板(explain.plan_text)」,模型把这棵现在做的估算计划写成「实际执行计划是 Hash Join」。
现在 explain 的输出在计划上方直接写一句人话(common/plankind.py),JSON 追加 plan_kind / plan_kind_text:
  EXPLAIN 模板          → 这是现在对这条 SQL 做的估算计划……不是当时实际执行的计划
  SQL 执行历史里的计划  → 这是当时实际执行的计划
sqltune / proctune / sqltune 按历史调优的同一句写法分别在 test_sqltune_units.py、test_proctune_units.py。
"""
import importlib.util
import json
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-explain" / "scripts"
# 同名模块(render / sqlfetch 等)在多个 skill 下都有,先清掉别的测试留下的那份(见 test_explain_entry_units.py)
for _m in ("render", "audit", "baseline", "model", "rules", "thresholds", "util", "report", "sqlfetch"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

from common import plankind  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("explain_plankind_for_test", _SCRIPTS / "explain.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


explain_mod = _load()

ESTIMATE = "Seq Scan on t  (cost=0.00..1.00 rows=1 width=4)"
ACTUAL = "Seq Scan on t  (cost=0.00..1.00 rows=1 width=4) (actual time=0.010..0.012 rows=1 loops=1)"
ESTIMATE_LINE = "> 计划性质：这是现在对这条 SQL 做的估算计划（EXPLAIN，没有执行），不是当时实际执行的计划。"
HISTORY_LINE = "> 计划性质：这是当时实际执行的计划（取自 SQL 执行历史）。"


def _args(**kw):
    base = {"analyze": False, "format": "markdown", "sql_id": "2903901246"}
    return SimpleNamespace(**dict(base, **kw))


# ---- common/plankind.py --------------------------------------------------------------------------------

def test_plankind_wording():
    assert plankind.line(plankind.ESTIMATE_NOW) == ESTIMATE_LINE + "\n"
    assert plankind.line(plankind.ACTUAL_HISTORY) == HISTORY_LINE + "\n"
    assert "不是当时那次执行的计划" in plankind.line(plankind.ACTUAL_NOW)
    assert "此刻正在执行的计划" in plankind.line(plankind.RUNTIME_NOW)
    assert plankind.line("") == "" and plankind.line("nope") == ""


def test_of_explain_and_json_fields():
    assert plankind.of_explain(False) == plankind.ESTIMATE_NOW
    assert plankind.of_explain(True) == plankind.ACTUAL_NOW
    assert plankind.fields(plankind.ACTUAL_HISTORY) == {
        "plan_kind": "actual_history", "plan_kind_text": "这是当时实际执行的计划（取自 SQL 执行历史）"}


# ---- explain.py ----------------------------------------------------------------------------------------

def test_template_plan_says_it_is_an_estimate_made_now(capsys):
    rc = explain_mod._emit(_args(), "select 1", ESTIMATE, "EXPLAIN 模板(explain.plan_text)", ())
    out = capsys.readouterr().out
    assert rc == 0
    head = out[out.index("## Execution Plan"):]
    # 计划性质在最前,其次是来源,再是计划本身
    assert head.index(ESTIMATE_LINE) < head.index("> 来源:EXPLAIN 模板") < head.index("Seq Scan")


def test_history_plan_says_it_is_what_actually_ran(capsys):
    fr = SimpleNamespace(sql="select a.customer_id from app.orders a", truncated=False, truncated_reason="",
                         placeholders=2)
    hist = SimpleNamespace(plan=ACTUAL, start_time="2026-12-01 00:52:10", db_time_ms="2380", rows="10")
    assert explain_mod._emit_history(_args(), fr, hist) == 0
    out = capsys.readouterr().out
    assert HISTORY_LINE in out and "不是当时实际执行的计划" not in out


def test_analyze_that_really_ran_is_actual_now_and_not_the_past_run(capsys):
    explain_mod._emit(_args(analyze=True), "select 1", ACTUAL, "EXPLAIN 模板(explain.plan_text_analyze)", ())
    out = capsys.readouterr().out
    assert "> 计划性质：这是现在把这条 SQL 实际执行一次得到的计划（EXPLAIN ANALYZE），不是当时那次执行的计划。" in out


def test_analyze_requested_but_switched_off_is_still_an_estimate(capsys):
    explain_mod._emit(_args(analyze=True), "select 1", ESTIMATE, "EXPLAIN 模板(explain.plan_text_analyze)", ())
    assert ESTIMATE_LINE in capsys.readouterr().out


def test_runtime_plan_is_labelled_as_running_now(capsys):
    explain_mod._emit(_args(), "select 1", ESTIMATE, "gs_get_explain 运行态计划(pid=42):内核里该会话此刻实际执行的计划", ())
    assert "> 计划性质：这是该会话此刻正在执行的计划（内核运行态计划）" in capsys.readouterr().out


def test_json_adds_plan_kind_and_keeps_old_fields(capsys):
    explain_mod._emit(_args(format="json"), "select 1", ESTIMATE, "EXPLAIN 模板(explain.plan_text)", ())
    doc = json.loads(capsys.readouterr().out)
    assert {"sql", "plan", "source", "analyzed", "notes", "findings"} <= set(doc)      # 只增不减
    assert doc["plan_kind"] == "estimate_now" and "不是当时实际执行的计划" in doc["plan_kind_text"]


def test_explain_report_without_kind_is_unchanged():
    out = explain_mod.explain_report("select 1", ESTIMATE, [], source="x")
    assert "计划性质" not in out and "> 来源:x\n\n" in out
