"""v1.7.8:收口说明打在写作素材之后,措辞不带内部流程词。

原来 _close_out 先往 stderr 打「确证四条件未齐，已按潜在根因（最多 3 个）收口：<原因>。」再打素材,bash 回包里这行排在
「【证据门校验通过｜写作素材】」前面:外部核对按固定前缀去掉它才认得出素材,原因写成「剩下的时间不够再修正一次」时认不出,
整份素材的读数都不算出处;模型还把「按潜在根因收口」「已用完修正机会」照抄进正文。现在素材在前、说明在后,说明只告诉
写作者不必再提交、要讲清还差哪些证据。
"""
import importlib.util
import io
import json
import pathlib
import time

import pytest

from common.evidence import EvidenceItem, EvidenceLedger, save_ledger

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "agent/skills/gaussdb-diagnose/scripts/diagnose.py"
_ANALYSIS = "交易昨天 9 点后变慢，帮我看看原因"
_CONFIRMED = {"status": "confirmed", "root_causes": [
    {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "app_view": "写入排队",
     "db_mechanism": "根会话持锁阻塞更新", "evidence_ids": ["E1"], "confirm_check": {"exists_ids": ["E1"]}}]}
_INTERNAL = ("收口", "修正机会", "证据门", "四条件")
_HEAD = "【证据门校验通过｜写作素材】"


def _ledger(started_at):
    return EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                          started_at=started_at, query_text=_ANALYSIS, items=(
        EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
        EvidenceItem("E3", "confirm.xact_rollback_risk", "根会话采样 pid=139871，持有 2 个锁",
                     objects=("pid=139871",), category="risk"),
    ))


@pytest.fixture()
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    monkeypatch.delenv("GSDB_RENDER_UNTIL_MS", raising=False)
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    spec = importlib.util.spec_from_file_location("diagnose_close_note_order", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _combined(mod, monkeypatch, ledger, judgment):
    """stdout 与 stderr 写进同一个缓冲区:与 bash 回包里两路按先后合在一起的样子相同。"""
    path = save_ledger(ledger)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment)))
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    monkeypatch.setattr("sys.stderr", buf)
    code = mod.main(["render", "--ledger", str(path), "--judgment", "-"])
    return code, buf.getvalue()


def _material_brief(text):
    spec = importlib.util.spec_from_file_location("number_sources_for_close_note", _ROOT / "eval/harbor/lib/gsdb_number_sources.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._brief(text)


def test_potential_close_out_prints_the_material_first_and_the_note_after(diagnose, monkeypatch):
    code, text = _combined(diagnose, monkeypatch, _ledger(time.time() - 125), _CONFIRMED)   # 只剩约 25 秒
    assert code == 0
    assert text.startswith(_HEAD), text[:200]
    assert diagnose.POTENTIAL_CLOSE_NOTE in text
    assert text.index(diagnose.POTENTIAL_CLOSE_NOTE) > text.index("潜在根因（共 1 个，尚未确证）")
    assert _material_brief(text), "外部核对认不出素材"


def test_close_notes_carry_no_internal_process_words(diagnose):
    for note in (diagnose.POTENTIAL_CLOSE_NOTE, diagnose.DEGRADED_FOOTER):
        assert not [w for w in _INTERNAL if w in note], note


def test_degraded_close_out_footer_has_no_internal_words(diagnose, monkeypatch):
    bare = {"status": "confirmed", "root_causes": [{"primary_object": "app.nowhere", "title": "app.nowhere 慢",
                                                    "evidence_ids": ["E404"]}]}
    code, text = _combined(diagnose, monkeypatch, _ledger(time.time() - 125), bare)
    assert code == 0 and diagnose.DEGRADED_FOOTER in text and "本次采证已收口" not in text
