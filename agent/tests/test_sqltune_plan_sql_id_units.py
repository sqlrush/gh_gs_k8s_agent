"""计划证据写明本次语句的编号 · 旧索引写清是哪条语句的历史计划(sqltune ledgerfacts,1.6.2)。

起因:计划证据(sqltune.plan)原先只写 SQL 正文。首诊的会话采样用编号点名同一条语句(objects 里是编号),
根因只引计划证据时,写作素材把这个编号当成未采用的对象列进「正文禁提」,正文就讲不出用户要找的语句号。
钉住:
  - 按编号调优时,摘要在「已核对索引目录」之后写「本次语句的编号(unique_sql_id):N」,按计划段识别算子与 SQL 正文的解析不受影响;
  - 编号写进所引原文后,别的证据里的同一编号不进「正文禁提」,其余未采用对象照旧;
  - 「历史计划用过、现在索引目录里没有的索引」写清是这条语句还是同表另一条语句,变更归因照旧解析出索引与表。
样例是通用假名字。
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
from common.evidence import asked, renderer  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402

SQL_ID, OTHER_ID = "4100200300", "4100200399"
_PLAN = ("Index Scan using idx_demo_new on t_demo  (cost=0.00..9.00 rows=1 width=5)\n"
         "  Index Cond: ((c_range >= x) AND (c_eq = y))")


def _ev():
    return SimpleNamespace(
        sql="SELECT count(*) FROM s.t_demo WHERE c_eq = 'y' AND c_range >= 'x'", plan=_PLAN, analyzed=False,
        indexes=[SimpleNamespace(definition="CREATE INDEX idx_demo_new ON s.t_demo USING btree (c_range, c_eq)")],
        tables=[SimpleNamespace(schema="s", name="t_demo", cur_pages=900, tuples=1000, size_mb=7.0)])


def _lost(sql_id):
    return SimpleNamespace(lost=(SimpleNamespace(name="idx_demo_old", table="t_demo", sql_id=sql_id,
                                                 hour="2026-11-01 08:00"),),
                           jump=None, shift=None)


def _tr(sql_id=SQL_ID, trend=None):
    return SimpleNamespace(evidence=_ev(), sql_id=sql_id, trend=trend, runtime_plan="", runtime_plan_pid=0)


def test_the_plan_summary_names_the_statement_id_after_the_index_catalog():
    summary = LF.with_facts(LE.plan_summary(_ev()), _tr())
    head, _, tail = summary.partition("已核对索引目录")
    assert "本次语句的编号(unique_sql_id):%s" % SQL_ID in tail and SQL_ID not in head
    assert summary.partition("。")[0] == "本次语句 " + _ev().sql      # SQL 正文的解析照旧


def test_an_id_matched_only_by_the_text_prefix_is_marked_unchecked():
    loose = SimpleNamespace(candidates=(SimpleNamespace(sql_id=SQL_ID, checked=False),))
    exact = SimpleNamespace(candidates=(SimpleNamespace(sql_id=SQL_ID, checked=True),))
    tr = _tr()
    assert LF.id_sentence(SimpleNamespace(**{**vars(tr), "id_lookup": loose})).endswith(SQL_ID + LF.UNCHECKED_NOTE)
    assert LF.id_sentence(SimpleNamespace(**{**vars(tr), "id_lookup": exact})).endswith(SQL_ID)


def test_no_or_non_numeric_id_adds_nothing():
    base = LE.plan_summary(_ev())
    assert LF.with_facts(base, _tr(sql_id="")) == base
    assert LF.with_facts(base, _tr(sql_id="abc")) == base
    assert LF.with_facts(base, SimpleNamespace(trend=None, runtime_plan="", runtime_plan_pid=0)) == base


def test_the_lost_index_says_whose_historical_plan_it_was():
    other = LF.lost_sentence(_lost(OTHER_ID), SQL_ID)
    same = LF.lost_sentence(_lost(SQL_ID), SQL_ID)
    unknown = LF.lost_sentence(_lost(OTHER_ID))
    assert "idx_demo_old(表 t_demo,同表另一条语句 %s 在 2026-11-01 08:00 用过)" % OTHER_ID in other
    assert "idx_demo_old(表 t_demo,这条语句 %s 在 2026-11-01 08:00 用过)" % SQL_ID in same
    assert "idx_demo_old(表 t_demo,语句 %s 在 2026-11-01 08:00 用过)" % OTHER_ID in unknown
    summary = LF.with_facts(LE.plan_summary(_ev()), _tr(trend=_lost(OTHER_ID)))
    assert summary.index("本次语句的编号") < summary.index("同表另一条语句")


def test_the_change_attribution_still_parses_the_lost_index():
    summary = LF.with_facts(LE.plan_summary(_ev()), _tr(trend=_lost(OTHER_ID)))
    plan = EvidenceItem.from_dict({"id": "E2", "source": "sqltune.plan", "kind": "measured", "category": "sql",
                                   "summary": summary, "objects": ["s.t_demo"]})
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=(plan,), query_text="")
    names, ids = asked._lost_on_root(ledger, ["s.t_demo"])
    assert names == ["idx_demo_old（表 t_demo）"] and ids == {"E2"}


def _excluded(plan_summary):
    plan = EvidenceItem.from_dict({"id": "E7", "source": "sqltune.plan", "kind": "measured", "category": "sql",
                                   "summary": plan_summary, "objects": ["s.t_demo"]})
    sample = EvidenceItem.from_dict({"id": "E5", "source": "triage.cpu_sessions", "kind": "measured",
                                     "category": "sql", "summary": "会话采样集中在语句 %s" % SQL_ID,
                                     "objects": [SQL_ID, "demo_user", "s.t_demo", "t_demo"]})
    ledger = EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", items=(sample, plan), query_text="")
    root = SimpleNamespace(primary_object="s.t_demo")
    judgment = SimpleNamespace(confirmed_root_causes=lambda: [root], actions=(),
                               investigation_trace=SimpleNamespace(excluded=()))
    return "\n".join(renderer._excluded_brief(ledger, judgment, {"E7"}, ()))


def test_the_statement_id_in_the_cited_plan_is_not_listed_as_unrelated():
    before = _excluded(LE.plan_summary(_ev()))
    after = _excluded(LF.with_facts(LE.plan_summary(_ev()), _tr()))
    assert SQL_ID in before                         # 修复前:同一条语句的编号被列进禁提
    assert SQL_ID not in after and "demo_user" in after   # 修复后:编号可写,其余未采用对象照旧
