"""已知缺陷结论的输出预算(v1.7.3):最紧的等待方世界(n=160,render 原本只剩约 190 字节)里归因一条已知缺陷,
首诊与 render 的标准输出、回执行仍在 STDOUT_BUDGET_BYTES 以内;缺陷结论只在归因时出现,没有归因的输出不变长。"""
import io
import json
import pathlib
import sys

import pytest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))
sys.path.insert(0, str(_HERE))

import test_waiter_digest_units as W  # noqa: E402
from common.evidence import lock_scope  # noqa: E402
from common.triage import pack as tpack, waiter_digest  # noqa: E402

KD = "KD-0011"
# 首诊包里最长的一条缺陷:8 条鉴别条件各截到上限、规避措施 200 字、名称也长
ITEMS = [("trade.t_order 上等锁的会话数随加字段 DDL 排队同步增长，等待方语句等锁时长持续增长并超过六百秒，"
          "这一现象需要在故障时段的锁等待记录里看到，第 %d 条" % i) * 2 for i in range(1, 9)]
RECORD = {"id": KD, "title": "加字段 DDL 排在空闲事务之后放大锁等待的已知缺陷", "verdict": "本环境 505.2.1.SPC0800 受影响",
          "applicability": "confirmed", "label": "确认适用", "fixed_in": "505.2.1.SPC0900(推定,待核实)",
          "rootcause": "加字段 DDL 在空闲事务后排队", "criteria": [x[:160] + "…" for x in ITEMS],
          "workarounds": [("应用侧在业务低峰执行加字段 DDL，并给 DDL 会话设置锁等待超时，避免长时间排在空闲事务后面"
                           "阻塞后续业务请求；" * 4)[:200]], "conclusion": [], "source": "graph"}


def _size(text):
    return len(text.encode("utf-8"))


def _run(tmp_path, monkeypatch, capsys, n, verdict):
    monkeypatch.setattr(tpack, "_enrich_kb", lambda *_a, **_kw: {
        "precedents": [], "rules": [], "runbooks": [], "docs": [], "defects": [dict(RECORD)]})
    cli = W._diagnose(tmp_path, monkeypatch, n)
    monkeypatch.setenv("GSDB_RENDER_CALL", "c1")
    assert cli.main(["triage", "--query", W.QUESTION]) == 0
    text = capsys.readouterr().out
    assert cli.main(["triage", "--query", W.QUESTION, "--format", "json"]) == 0
    raw = capsys.readouterr().out
    out = json.loads("\n".join(line for line in raw.split("\n") if not line.startswith("GSDB_TRIAGE_CLOCK ")))
    template = out["judgment_template"]
    ids = template["root_causes"][0]["evidence_ids"]
    if verdict:
        template["kb_adoption"] = {**template.get("kb_adoption", {}), "defect_verdict": verdict,
                                   "defect_evidence": {str(i): ids[:1] for i in range(1, len(ITEMS) + 1)}}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(template, ensure_ascii=False)))
    assert cli.main(["render", "--ledger", out["ledger_file"], "--judgment", "-", "--peer-reviewed"]) == 0
    return text, raw, capsys.readouterr().out


@pytest.mark.parametrize("n", [160, 999])
def test_longest_material_with_one_defect_stays_within_budget(tmp_path, monkeypatch, capsys, n):
    text, raw, rendered = _run(tmp_path, monkeypatch, capsys, n, "确认是已知缺陷 " + KD)
    budget = waiter_digest.STDOUT_BUDGET_BYTES
    assert "版本适用不等于命中，鉴别条件逐条有实测读数前不得归为该缺陷" in text
    assert _size(text) <= budget and _size(raw) <= budget and raw.count("\n") < 2000
    assert "证据门校验通过" in rendered and "确认是已知缺陷 %s（" % KD in rendered
    assert _size(rendered) <= budget and rendered.count("\n") < 2000
    receipt_line = next(line for line in rendered.splitlines() if line.startswith("GSDB_RENDER_WRITING "))
    receipt = json.loads(receipt_line[len("GSDB_RENDER_WRITING "):])
    assert _size(receipt_line) <= budget
    body = "\n".join(line for line in rendered.split("\n") if line != receipt_line)
    assert W._sections_verified(body, receipt["sections"])
    assert "修复版本需向厂商核实，升级需厂商评估、走变更审批" in receipt["fallback"]
    assert "这条阻塞链共 %d 个等待方" % (n + 1) in receipt["sections"][1]


def test_defect_hit_without_attribution_adds_no_defect_wording(tmp_path, monkeypatch, capsys):
    _text, _raw, rendered = _run(tmp_path, monkeypatch, capsys, 160, "")
    assert "证据门校验通过" in rendered and _size(rendered) <= waiter_digest.STDOUT_BUDGET_BYTES
    assert KD not in rendered and "缺陷" not in rendered and "升级需厂商评估" not in rendered


def test_lock_material_is_unchanged_without_room_and_shrinks_with_it(tmp_path):
    _pack, case = W._triage(tmp_path, 160)
    row = W._chain(case)
    base = lock_scope.lock_sample_material(row)
    assert lock_scope.lock_sample_material(row, room=0) == base
    shrunk = lock_scope.lock_sample_material(row, room=1500)
    assert waiter_digest.text_bytes(shrunk) <= waiter_digest.text_bytes(base) - 1500
    assert any("这条阻塞链共 161 个等待方" in line for line in shrunk)       # 总数照实写
