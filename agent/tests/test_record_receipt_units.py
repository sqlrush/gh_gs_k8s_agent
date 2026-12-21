"""diagnose.py record 的回执(common/evidence/skillrec.summary_lines,1.7.2 rc7)。

  · 带 --dims 时,点名维度的条目(逐行明细与它的概况)先列,再列其余发现;回显条数上限照旧;
  · 回显没列出的条目给一条真正能用的查看命令:diagnose.py detail --section ledger --ids <没列出的编号范围>,
    台账路径与会话按本次 record 的填好(原先写的 detail --section evidence 只读首诊快照,看不到 record 追加的条目);
  · 说明类条目(明细截断、不可用、合计行说明)只作背景、证据门不收,回显里注明「说明，不作证据引用」。
"""
import pathlib

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceLedger
from common.skillrecord import base as rb

SUPPORTED = ["gaussdb-health"]
NAMED = "Connections by App"


def _ledger():
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="连接被占满",
                          eval_window={"begin": "now", "end": "now", "mode": "now"})


def _row(category, metric, value, severity=0, objects=("实例",), **extra):
    return {"source": "gaussdb-health", "category": category, "metric": metric, "value": value,
            "objects": list(objects), "summary": "此刻，%s：%s = %s" % (category, metric, value), "severity": severity,
            **extra}


def _rows():
    findings = [_row("Long & Idle Transactions", "事务中空闲", "%ds" % (9000 + i), severity=2, objects=(str(100 + i),))
                for i in range(skillrec.MAX_ECHO + 2)]
    named = [_row(NAMED, "概况", "app-a 共 170 条")] + [
        _row(NAMED, "连接数", 170 - i * 10, objects=("app-%s" % c,)) for i, c in enumerate("abc")]
    cut = _row("Long & Idle Transactions", rb.CUT_METRIC, "事务中空闲会话：明细只列前 10 条（共 91 条）", confirmed=False)
    return findings + named + [cut]


def _record(dims=()):
    cmd = skillrec.parse_command(["gaussdb-health"], SUPPORTED)
    return skillrec.record(_ledger(), cmd, {}, lambda skill, payload, **kw: _rows(), dims=dims), cmd


def _echoed(lines):
    return [line for line in lines if line.startswith("- [E")]


def test_named_dimension_rows_and_headline_come_first():
    rec, cmd = _record(dims=[NAMED])
    lines = skillrec.summary_lines(rec, cmd, named=[NAMED])
    echoed = _echoed(lines)
    assert [NAMED in line for line in echoed[:4]] == [True] * 4, "点名维度的概况与逐行明细排在最前"
    assert "app-a 共 170 条" in echoed[0]
    assert len(echoed) == skillrec.MAX_ECHO + 1, "回显上限照旧(截断说明总是列出)"
    assert sum("Long & Idle Transactions" in line and rb.CUT_METRIC not in line for line in echoed) == \
        skillrec.MAX_ECHO - 4


def test_naming_is_case_and_qualifier_insensitive_and_star_keeps_the_order():
    rec, cmd = _record(dims=[NAMED])
    lower = skillrec.summary_lines(rec, cmd, named=["connections by app"])
    assert NAMED in _echoed(lower)[0]
    starred = _echoed(skillrec.summary_lines(rec, cmd, named=["*"]))
    assert "Long & Idle Transactions" in starred[0], "「*」不算点名某一维:发现照旧在前"
    assert skillrecord.names_dim("Window Waits", ["window waits（时段）"]) is False
    assert skillrecord.names_dim("Connections (当前值)", ["connections"]) is True


def test_without_dims_the_order_is_unchanged():
    rec, cmd = _record()
    echoed = _echoed(skillrec.summary_lines(rec, cmd))
    assert all("Long & Idle Transactions" in line for line in echoed)


def test_hidden_items_point_to_the_ledger_section_of_detail():
    rec, cmd = _record()
    lines = skillrec.summary_lines(rec, cmd)
    more = next(line for line in lines if line.startswith("（其余"))
    shown = {line.split("]")[0][3:] for line in _echoed(lines)}
    hidden = [it.id for it in rec.added if it.id not in shown]
    assert "detail --section evidence" not in more
    assert ("diagnose.py detail --ledger %s --section ledger --ids %s-%s"
            % (skillrec.LEDGER_VIEW_PLACEHOLDER, hidden[0], hidden[-1])) in more
    assert "其余 %d 条" % len(hidden) in more
    filled = skillrec.ledger_view(rec.added[2:4], script_path="/s/diagnose.py", session="h1", ledger_ref="/st/L1.json")
    assert filled == "python3 /s/diagnose.py detail --session h1 --ledger /st/L1.json --section ledger --ids E3-E4"


def test_note_items_are_marked_as_not_citable():
    rec, cmd = _record()
    echoed = _echoed(skillrec.summary_lines(rec, cmd))
    cut = [line for line in echoed if rb.CUT_METRIC in line]
    assert len(cut) == 1 and cut[0].endswith(skillrec.NOTE_TAG)
    assert not any(line.endswith(skillrec.NOTE_TAG) for line in echoed if rb.CUT_METRIC not in line)


class _Proc:
    returncode, stdout, stderr = 0, '{"ok": 1}', ""


def test_cli_fills_the_view_command_with_this_ledger_and_session(monkeypatch):
    monkeypatch.setattr(skillrecord, "supported", lambda: SUPPORTED)
    monkeypatch.setattr(skillrecord, "convert", lambda skill, payload, **kw: _rows())
    state, out = {"ledger": _ledger()}, []

    def update(fn):
        state["ledger"] = fn(state["ledger"])
    rc = skillrec.cli(["--", "gaussdb-health"], ledger=state["ledger"], ledger_ref="/st/evidence/k/L1.json",
                      budget_s=120.0, update=update, skills_dir=pathlib.Path("/skills"), session="h1",
                      dims=[NAMED], script_path="/skills/gaussdb-diagnose/scripts/diagnose.py",
                      run=lambda argv, **kw: _Proc(), out=out.append, err=out.append)
    assert rc == 0
    text = "\n".join(out)
    assert ("python3 /skills/gaussdb-diagnose/scripts/diagnose.py detail --session h1 "
            "--ledger /st/evidence/k/L1.json --section ledger --ids ") in text
    assert NAMED in _echoed(text.splitlines())[0]
