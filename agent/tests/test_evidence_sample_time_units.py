"""写作素材 · 同次会话采样的读数写明取数时刻(common/evidence/asked.py symptom_lines,v1.7.0)。

「本次前台采样:活跃会话 41 个,等锁会话 0 个」这类读数是取数那一刻的会话构成。问题发作在此之前、已经回落时,
素材原来只说「写进现象描述」,正文就把它当成发作期的会话构成去解释根因(冲高期「几个在等锁」之类)。钉住:
这一段写明取数时刻,并说明它只代表那一刻、不能当发作期的读数;没有取数时刻时照旧。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.evidence import asked  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402


def _ledger(ts):
    item = EvidenceItem.from_dict({"id": "E1", "source": "triage.time_model", "kind": "measured", "category": "time_model",
                                   "metric": "active_sessions", "value": 41, "objects": [], "confirmed": True, "ts": ts,
                                   "summary": "本次前台采样：活跃会话 41 个，等锁会话 0 个"})
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="e", items=(item,), query_text="")


def test_sample_section_names_the_sample_time_and_its_limit():
    lines, used = asked.symptom_lines(_ledger("2030-01-03 10:48:12"), set())
    assert used == {"E1"} and lines[1].startswith("### 待解释的现象")
    assert "取数时刻 2030-01-03 10:48:12" in lines[1] and "不能当成发作期的读数" in lines[1]


def test_sample_without_time_keeps_the_old_wording():
    lines, _ = asked.symptom_lines(_ledger(""), set())
    assert "取数时刻" not in lines[1] and "写进现象描述" in lines[1]
