"""写作素材 · 巡检档从「正文禁提」移出的条目要与素材里列出的一致(v1.7.0)。

告警核实依据、关键健康数字、排除内存泄漏的依据这几段是正文要写的数,所以不进禁提;但「排除内存泄漏的依据」
只在结论涉及内存时才列出。结论与内存无关(如锁阻塞)时,那些内存读数没在素材里列出,也不是本次采用的原因,
仍按未采用项禁提 —— 不能出现「既不列、也不禁」。样例是通用假名字。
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

PCT = "动态内存使用率 92.4%（dynamic_used_memory 30244 MB / max_dynamic_memory 32742 MB），此刻仍在执行的长语句按所在会话占用的内存认"
LOCK = "阻塞根会话 4321 挡住 160 个等待会话"


def _item(eid, source, summary, category, objects=()):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category, "metric": "m",
                                   "value": 1, "objects": list(objects), "summary": summary, "confirmed": True,
                                   "ts": "2030-01-03 09:55:00"})


def _ledger():
    items = (_item("E1", "triage.lock_chain", LOCK, "lock", ("4321",)), _item("E2", "triage.running_mem", PCT, "memory"))
    return EvidenceLedger(ledger_id="L-x", instance_key="k", env_summary="示例实例｜主库", items=items, query_text="",
                          inspect={"session_id": "s", "window": {}, "alert_verdict": "n/a"})


def _render(title, ids):
    judgment = StructuredJudgment.from_dict({"status": "potential", "actions": [], "root_causes": [
        {"id": "RC1", "title": title, "primary_object": "4321", "evidence_ids": list(ids), "missing": "x"}]})
    ledger = _ledger()
    return renderer.render_writing_brief(ledger, Submission(judgment, GateResult(True), (), ledger, None))


def test_memory_readings_stay_banned_when_the_conclusion_is_not_about_memory():
    text = _render("阻塞根会话 4321 挡住等待会话", ["E1"])
    head, _, rest = text.partition("### 正文禁提")
    assert inspect_writing.LEAK_HEAD not in head
    assert PCT in rest.split("\n\n")[0], "内存读数既没在素材里列出,也没禁提"


def test_memory_conclusions_still_move_them_out_of_the_ban():
    text = _render("长时间执行的语句占着大量动态内存", ["E2"])
    head, _, rest = text.partition("### 正文禁提")
    assert inspect_writing.LEAK_HEAD in head and PCT not in rest.split("\n\n")[0]
