"""写作素材 · 排除内存泄漏的依据(common/inspect/leak_basis.py + common/evidence/inspect_writing.py,v1.7.0)。

内存打满、根因是一条仍在执行的大查询时,正文要写明「不是内存泄漏」并给依据;结论交成潜在根因时证据门不要求对
「泄漏与缓存」表态,素材里原来没有一处说这件事。钉住:结论涉及内存、台账里有「内存是仍在执行的语句占着」的实测时,
素材单列「排除内存泄漏的依据」并在写作要求里点明;这些条目不进正文禁提;结论不涉及内存、或没有这类实测
(内存一直在涨、找不到占着它的活跃语句)时不出这一段;诊断台账不受影响。样例是通用假名字。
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
from common.inspect import leak_basis  # noqa: E402

AT = "2030-01-03 09:55:00"
HOLD = ("会话 pid=7001（report-app，rpt_x）的语句 99001 已执行 1195 秒仍未结束（长语句门槛 300 秒），所在会话此刻占用内存 "
        "14.3 GB，占动态内存已用 29.5 GB 的 48.5%")
PCT = ("动态内存使用率 92.4%（dynamic_used_memory 30244 MB / max_dynamic_memory 32742 MB），已过告警档 80%："
       "此刻仍在执行的长语句按所在会话占用的内存认，不按等待事件认")
BARE = "动态内存使用率 91.0%，已过告警档 80%"
PLAN = "会话 pid=7001 此刻的运行态计划：Hash Join"
GROW = "内存分析：动态内存过去 6 小时一直在涨，没有回落"
LOCK = "阻塞根会话 4321 挡住 160 个等待会话"


def _item(eid, source, summary, category="memory", objects=()):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": "m", "value": 1, "objects": list(objects), "summary": summary,
                                   "confirmed": True, "ts": AT})


def _ledger(inspect=True, *extra):
    items = (_item("E5", "triage.running_mem", HOLD, "sql", ("7001", "99001")),
             _item("E6", "triage.running_mem", PCT),
             _item("E7", "triage.running_plan", PLAN, "sql", ("7001", "99001")),
             _item("E8", "triage.lock_chain", LOCK, "lock", ("4321",)),
             _item("E9", "sql:health.memory", BARE), *extra)
    return EvidenceLedger(ledger_id="L-m", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="",
                          inspect={"session_id": "s", "window": {}, "alert_verdict": "n/a"} if inspect else {})


def _judgment(title, ids):
    return StructuredJudgment.from_dict({"status": "potential", "actions": [], "root_causes": [
        {"id": "RC1", "title": title, "primary_object": ids and "7001", "evidence_ids": list(ids), "missing": "x"}]})


def _render(ledger, judgment):
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def test_memory_conclusions_list_the_basis_for_not_a_leak():
    text = _render(_ledger(), _judgment("长时间执行的语句占着大量动态内存", ["E5"]))
    head, _, rest = text.partition("### 正文禁提")
    assert inspect_writing.LEAK_HEAD in head and inspect_writing.LEAK_LINE in text
    section = head.split(inspect_writing.LEAK_HEAD, 1)[1]
    assert section.index("[E5]") < section.index("[E6]") and "[E7]" in section and "[E8]" not in section
    excluded = rest.split("\n\n")[0]
    assert PCT not in excluded and BARE in excluded                                  # 依据条目不进禁提,别的照旧


def test_no_section_without_memory_or_without_held_memory():
    assert inspect_writing.LEAK_HEAD not in _render(_ledger(), _judgment("阻塞根会话 4321 挡住等待会话", ["E8"]))
    grow = EvidenceLedger(ledger_id="L-g", instance_key="k", env_summary="e", inspect={"window": {}},
                          items=(_item("E1", "record:gaussdb-memanalyze trend", GROW),))
    assert leak_basis.basis(grow.items, ["E1"], _judgment("动态内存一直在涨", ["E1"])) == []
    calm = _item("E2", "record:gaussdb-memanalyze trend", "内存尖峰后已回落，指向单次大查询而非泄漏")
    assert [it.id for it in leak_basis.basis((calm,), ["E2"], _judgment("动态内存冲高", ["E2"]))] == ["E2"]


def test_diagnosis_ledgers_are_unchanged():
    assert inspect_writing.LEAK_HEAD not in _render(_ledger(False), _judgment("长时间执行的语句占着大量动态内存", ["E5"]))
    assert inspect_writing.leak_items(_ledger(False)) == []


def test_the_memory_context_comes_first():
    # 哪个内存上下文占了多少排最前(执行器内存还是缓存、是不是泄漏一眼可见),其次是仍在执行的语句占了多少
    ctx = _item("E20", "record:gaussdb-memanalyze snapshot", "L2 内存上下文：HashBatchContext 占比 = 82.7%（该 context 已用 "
                "14.28 GB，它是执行器内存（哈希连接），说明有查询正在用大内存干活）", category="L2 内存上下文")
    ses = _item("E21", "record:gaussdb-memanalyze snapshot", "L3 会话：单会话峰值内存 = 14.62 GB（rpt_x@report-app，active）",
                category="L3 会话")
    got = leak_basis.basis(_ledger(True, ctx, ses).items, ["E5"], _judgment("长时间执行的语句占着大量动态内存", ["E5"]))
    assert [it.id for it in got] == ["E20", "E5", "E21", "E6", "E7"]
