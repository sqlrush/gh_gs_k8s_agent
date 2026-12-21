"""禁提名单不收被引用会话正在执行的那条语句的号(v1.7.3)。

曾经:按会话取计划时,记账对象只有「会话 N」;这个会话正在执行的语句号记在会话清单等别的记录里,那条记录没被引用,
语句号就被列进「正文禁提」,写作时不能提根因会话在跑哪条语句。
现在:同一条记录里点了被引用的会话、又带语句号的,这个语句号算在用,不进禁提;别的会话的语句号照旧可以禁提。
名称、数字都是合成输入。
"""
import time

from common.evidence import renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger


class _Trace:
    excluded = ()


class _Judgment:
    actions = ()
    investigation_trace = _Trace()

    @staticmethod
    def confirmed_root_causes():
        return ()


def _ledger(listing_objects):
    items = (
        EvidenceItem("E1", "record:gaussdb-explain", "此刻（EXPLAIN）：会话 140001 当前语句的计划为 Seq Scan", category="plan",
                     metric="observed_plan", value="Seq Scan", objects=("会话 140001",)),
        EvidenceItem("E2", "triage.sessions", "活跃会话：pid=140001 正在执行语句", category="session",
                     metric="running_seconds", value=30, objects=listing_objects),
        EvidenceItem("E3", "triage.sessions", "活跃会话：pid=140002 正在执行语句", category="session",
                     metric="running_seconds", value=3, objects=("pid=140002", "sql_id=5550001234")),
    )
    return EvidenceLedger("20300102-100000-abcdefabcdef", "inst__db", "GaussDB 集中式", items=items,
                          started_at=time.time(), query_text="查询变慢",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _excluded(listing_objects):
    return "\n".join(renderer._excluded_brief(_ledger(listing_objects), _Judgment(), {"E1"}, ()))


def test_the_statement_run_by_a_cited_session_is_not_excluded():
    text = _excluded(("pid=140001", "sql_id=9870001234"))
    assert "9870001234" not in text
    assert "5550001234" in text          # 别的会话的语句号照旧可以禁提


def test_bare_statement_ids_next_to_the_cited_session_are_kept_too():
    assert "9870001234" not in _excluded(("pid=140001", "9870001234"))
