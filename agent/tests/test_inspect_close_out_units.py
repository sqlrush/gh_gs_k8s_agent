"""巡检档的最后收口(common/inspect/close_out.py + 诊断脚本 _close_out 的 fallback 回调)。

钉住:巡检台账上证据门连退到修正机会用完时,先按台账预填的提交块(与 inspect.py submit 同一份)过同一个证据门,
过了就按它收尾(回执写明「已用完修正机会，已按台账预填的提交块收尾」,定级照 severity 规则);预填块也过不了,
照旧降级成「根因还不能确定」;诊断台账(没有巡检标记)行为不变。样例是通用假名字,不连库。
"""
import importlib.util
import io
import json
import pathlib
import time
from dataclasses import replace

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.pack import load_latest
from common.evidence.schema import StructuredJudgment
from common.inspect import close_out, severity, workdir

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
ARCHIVE = ("此刻（检查于 2030-01-03 09:55:00），Checkpoint / WAL / Archiving：实例 的 归档落后量 = 173.8G（发现 ARCHIVE_LAG，"
           "阈值 >10.0G；分片 dn_1(归档节点 dn_1):归档位置 450/C0000000,当前日志位置 47C/309599B8。"
           "处置[需人工执行]:查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上;归档追上之…）")
OVERVIEW = "此刻（检查于 2030-01-03 09:55:00），Overview 概况：命中率 99.1%、连接 410/1000、未在恢复、最老事务 无"
BAD = {"status": "issues_found", "health_issues": [{"severity": "P0", "title": "数据库很慢", "impact": "很慢",
                                                    "action": "重启数据库", "evidence_ids": ["E99"]}]}


@pytest.fixture
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    spec = importlib.util.spec_from_file_location("diagnose_close_out", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _items():
    return (EvidenceItem(id="E1", source="record:gaussdb-health", category="Checkpoint / WAL / Archiving",
                         metric="归档落后量", value="173.8G", ts="2030-01-03 09:55:00", objects=("实例",), summary=ARCHIVE),
            EvidenceItem(id="E2", source="record:gaussdb-health", category="Overview", metric="概况",
                         value="命中率 99.1%", ts="2030-01-03 09:55:00", objects=("实例",), summary=OVERVIEW))


def _ledger(tmp_path, inspect=True, retries=2, items=None):
    work = workdir.ensure(tmp_path / "work" / "ses_close0001")
    workdir.save_state(work, {"level": "L0", "handle": "h1", "alert_verdict": "n/a",
                              "trigger": {"instance": "10.0.0.9"}, "phase": "started"})
    mark = {"session_id": "ses_close0001", "work": str(work), "window": {}} if inspect else {}
    ledger = EvidenceLedger("close", "test", "测试主库", started_at=time.time(), inspect=mark,
                            items=_items() if items is None else items)
    path = save_ledger(replace(ledger, retry_count=retries))
    workdir.save_state(work, {**workdir.load_state(work), "ledger": str(path)})
    return path


def _render(diagnose, monkeypatch, capsys, path, judgment):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment)))
    code = diagnose.main(["render", "--ledger", str(path), "--judgment=-"])
    return code, capsys.readouterr()


def test_last_bad_submission_closes_out_with_the_prefilled_block(diagnose, tmp_path, monkeypatch, capsys):
    path = _ledger(tmp_path)
    code, out = _render(diagnose, monkeypatch, capsys, path, BAD)
    assert code == 0 and "已用完修正机会，已按台账预填的提交块收尾。" in out.err
    assert "写作素材" in out.out and "确证四条件未齐" not in out.err
    pack = load_latest("test")
    judgment = pack.judgment if isinstance(pack.judgment, StructuredJudgment) else StructuredJudgment.from_dict(pack.judgment)
    assert judgment.status == "issues_found" and judgment.health_issues[0].exemption_code == "ARCHIVE_LAG"
    from common.evidence.ledger import load_ledger
    assert severity.overall(judgment, load_ledger(str(path))) == ("issues", "P1")     # 定级照 severity 规则


def test_three_bad_submissions_in_a_row_end_with_the_prefilled_block(diagnose, tmp_path, monkeypatch, capsys):
    path = _ledger(tmp_path, retries=0)
    first, second = (_render(diagnose, monkeypatch, capsys, path, BAD) for _ in range(2))
    assert first[0] == 2 and "第 1 次退回" in first[1].err and second[0] == 2 and "第 2 次退回" in second[1].err
    code, out = _render(diagnose, monkeypatch, capsys, path, BAD)
    assert code == 0 and "已按台账预填的提交块收尾" in out.err


def test_a_prefilled_block_that_fails_the_gate_keeps_the_old_degrade(diagnose, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(close_out, "prefilled_judgment", lambda ledger: dict(BAD))
    path = _ledger(tmp_path)
    code, out = _render(diagnose, monkeypatch, capsys, path, BAD)
    assert code == 0 and "已按台账预填的提交块收尾" not in out.err and "不必再提交；用户补充了下一步所需信息后再开新一轮" in out.err
    assert load_latest("test").degraded


def test_diagnosis_ledgers_are_untouched(diagnose, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(close_out, "prefilled_judgment", lambda ledger: pytest.fail("诊断台账不该走预填收口"))
    path = _ledger(tmp_path, inspect=False)
    code, out = _render(diagnose, monkeypatch, capsys, path, BAD)
    assert code == 0 and "已按台账预填的提交块收尾" not in out.err and load_latest("test").degraded
    fallback = object()
    assert close_out.chained(EvidenceLedger("x", "k", "e"), fallback) is fallback


def test_an_inconclusive_prefill_lets_the_old_fallback_go_first(tmp_path):
    ledger = EvidenceLedger("c2", "k", "e", inspect={"work": "", "window": {}}, items=())   # 没有体检:预填是查不全
    marker = object()
    chained = close_out.chained(ledger, lambda: marker)
    assert close_out.prefilled_judgment(ledger)["status"] == "inconclusive"
    assert chained() is marker and chained.close_note == ""
    alone = close_out.chained(ledger, lambda: None)
    got = alone()
    assert got is not None and got.judgment.status == "inconclusive" and alone.close_note == close_out.NOTE
