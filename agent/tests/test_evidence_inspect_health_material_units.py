"""写作素材 · 关键健康数字(common/evidence/inspect_writing.py,v1.7.0)。

日检的写作要求是「报出关键健康数字(连接、最长事务、命中率、主备延迟、空间)」,可原来的健康素材只列台账前几条实测
(日检时都是首诊条目),体检的概况排在后面进不了素材,判断没引用它们时还会被列进「正文禁提」。
钉住:巡检台账里有体检概况时,素材单列「关键健康数字」(固定顺序、带编号,排在告警核实依据之后、库外实测之前),
这些条目不论判断有没有引用都不进禁提 —— 按摘要,也按对象名(带对象的条目列进禁提的是对象名);
别的没采用的条目照旧禁提;诊断台账不受影响。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import inspect_writing, renderer  # noqa: E402
from common.evidence.gate import GateResult  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.schema import StructuredJudgment  # noqa: E402
from common.evidence.submission import Submission  # noqa: E402

AT = "2030-01-03 09:55:00"
OVERVIEW = "此刻（检查于 2030-01-03 09:55:00），Overview 概况：命中率 96.8%、连接 410/1000、未在恢复、最老事务 无"
REPL = "此刻（检查于 2030-01-03 09:55:00），Replication / Standby 概况：1 个备库；sb_a 共落后 1.0M"
SPACE = "此刻（检查于 2030-01-03 09:55:00），Storage Usage 概况：2 个库、1 个表空间，最大 300.0G"
OTHER = "主备平衡：平衡"


def _item(eid, source, summary, value, category, metric="概况", objects=("实例",)):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "value": value, "objects": list(objects), "summary": summary,
                                   "confirmed": True, "ts": AT})


def _ledger(inspect=True):
    items = (
        _item("E1", "triage.sessions", "此刻活跃会话 50 个", 50, "session", metric="active", objects=("实例",)),
        _item("E2", "api:api.gaussdb.instance.ha_balance", OTHER, {"api": "x", "count": 1}, "inspect",
              metric="scope", objects=("ha-group-9",)),
        _item("E3", "record:gaussdb-health", SPACE, "2 个库、1 个表空间，最大 300.0G", "Storage Usage"),
        _item("E4", "record:gaussdb-health", REPL, "1 个备库；sb_a 共落后 1.0M", "Replication / Standby",
              objects=("sb_a",)),
        _item("E5", "record:gaussdb-health", OVERVIEW, "命中率 96.8%、连接 410/1000、未在恢复、最老事务 无", "Overview"),
    )
    mark = {"session_id": "s", "window": {}, "alert_verdict": "n/a"} if inspect else {}
    return EvidenceLedger(ledger_id="L-h", instance_key="k", env_summary="示例实例｜主库", items=items,
                          query_text="", inspect=mark)


def _render(ledger, judgment=None):
    judgment = judgment or StructuredJudgment.from_dict({"status": "healthy"})
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def _sections(text):
    head, _, rest = text.partition("### 正文禁提")
    return head, rest.split("\n\n")[0]


def test_key_health_numbers_are_listed_in_order_for_a_healthy_brief():
    head, _excluded = _sections(_render(_ledger()))
    assert inspect_writing.HEALTH_HEAD in head
    section = head.split(inspect_writing.HEALTH_HEAD, 1)[1]
    assert section.index("[E5]") < section.index("[E4]") < section.index("[E3]")        # 总览、主备延迟、空间
    assert "命中率 96.8%" in section and "总览（命中率、连接、最老事务）" in section


def test_key_health_numbers_are_never_banned_even_when_not_cited():
    judgment = StructuredJudgment.from_dict({"status": "confirmed", "root_causes": [{
        "id": "RC1", "title": "此刻活跃会话 50 个", "primary_object": "实例", "app_view": "请求排队",
        "db_mechanism": "会话堆积", "evidence_ids": ["E1"],
        "confirm_check": {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}}]})
    head, excluded = _sections(_render(_ledger(), judgment))
    assert inspect_writing.HEALTH_HEAD in head
    for name in ("sb_a", REPL, SPACE, OVERVIEW):
        assert name not in excluded, name
    assert "ha-group-9" in excluded                                                    # 别的没采用的照旧禁提


def test_banned_lines_naming_only_health_objects_are_dropped():
    ledger = _ledger()
    kept = inspect_writing.keep_excluded(ledger, ["- sb_a", "- sb_a、ha-group-9", "- " + SPACE, "- ha-group-9"])
    assert kept == ["- sb_a、ha-group-9", "- ha-group-9"]


def test_issues_brief_also_carries_the_key_numbers():
    judgment = StructuredJudgment.from_dict({"status": "issues_found", "health_issues": [
        {"severity": "P2", "title": "备库落后", "impact": "sb_a 落后 1.0M", "action": "复查备库落后", "evidence_ids": ["E4"]}]})
    head, _excluded = _sections(_render(_ledger(), judgment))
    assert inspect_writing.HEALTH_HEAD in head and "[E5]" in head.split(inspect_writing.HEALTH_HEAD, 1)[1]


def test_diagnosis_ledgers_are_unchanged():
    diag = _render(_ledger(inspect=False))
    assert inspect_writing.HEALTH_HEAD not in diag
    assert inspect_writing.health_items(_ledger(inspect=False)) == []
    assert inspect_writing.keep_excluded(_ledger(inspect=False), ["- sb_a"]) == ["- sb_a"]
