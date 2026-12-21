"""record --dims 点的维度没有逐行明细、技能参数里又带了 --include / --exclude 时补一句提示(v1.7.3,common/evidence/skillrec.py)。

rc9:`-- gaussdb-health --include overview,conn --dims "Idle-in-Transaction by Statement"` 只报「没有这些维度的逐行明细」,
模型照着改维度名又试了几次 —— 其实是 --include 没采这一维。钉住:
  1. 维度没有明细(skillrecord.UnknownDimsError)且技能参数带 --include / --exclude(两种写法)时,错误输出补一句:
     这一维没采到,去掉该参数或把它所在的维度加进去(从排除里拿掉);台账不变;
  2. 没带这两个参数、或是别的转换错误(形状不对等)时不补。
"""
import pathlib

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceLedger
from test_record_dims_placement_units import IIT, XACT, _diagnose  # noqa: E402

INCLUDE, EXCLUDE = skillrec.NARROWED_DIMS_NOTE["--include"], skillrec.NARROWED_DIMS_NOTE["--exclude"]


def _cli(monkeypatch, argv, error):
    def convert(skill, payload, **kw):
        raise error
    monkeypatch.setattr(skillrecord, "supported", lambda: ["gaussdb-health"])
    monkeypatch.setattr(skillrecord, "convert", convert)
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="会话挂着不动",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    out, err = [], []
    rc = skillrec.cli(argv, ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0, update=lambda fn: fn(ledger),
                      skills_dir=pathlib.Path("/skills"), session="s1", dims=[IIT],
                      run=lambda a, **kw: type("P", (), {"returncode": 0, "stderr": "", "stdout": "{}"})(),
                      out=out.append, err=err.append)
    return rc, "\n".join(out), "\n".join(err)


def _unknown():
    return skillrecord.UnknownDimsError("没有这些维度的逐行明细:%s(能点的:Connections)" % IIT, [IIT])


def test_include_that_left_the_dimension_out_is_named_through_diagnose(tmp_path, monkeypatch, capsys):
    rc, _ran, added = _diagnose(tmp_path, monkeypatch, "--", "gaussdb-health", "--include", "overview,conn",
                                "--dims", "%s,%s" % (IIT, XACT))
    err = capsys.readouterr().err
    assert rc == 3 and added == 0 and "没有这些维度的逐行明细" in err
    assert INCLUDE % ("overview,conn", "%s、%s" % (IIT, XACT)) in err
    assert "去掉 --include，或把它所在的维度加进 --include" in err


def test_both_spellings_of_include_and_exclude_get_the_note(monkeypatch):
    for argv, note in ((["--", "gaussdb-health", "--include=overview,conn"], INCLUDE % ("overview,conn", IIT)),
                       (["--", "gaussdb-health", "--include", "overview"], INCLUDE % ("overview", IIT)),
                       (["--", "gaussdb-health", "--exclude", "xact"], EXCLUDE % ("xact", IIT)),
                       (["--", "gaussdb-health", "--exclude=xact,logs"], EXCLUDE % ("xact,logs", IIT))):
        rc, out, err = _cli(monkeypatch, argv, _unknown())
        assert rc == 3 and not out and note in err, argv


def test_no_note_without_narrowing_flags_or_for_other_conversion_errors(monkeypatch):
    rc, _out, err = _cli(monkeypatch, ["--", "gaussdb-health"], _unknown())
    assert rc == 3 and "没有这些维度的逐行明细" in err and "这一维这次没采到" not in err
    shape = skillrecord.RecordError("gaussdb-health 的输出不是 --format json 的形状")
    rc, _out, err = _cli(monkeypatch, ["--", "gaussdb-health", "--include", "conn"], shape)
    assert rc == 3 and "这一维这次没采到" not in err


def test_unknown_dims_error_is_still_a_record_error_naming_what_is_missing():
    payload = {"checked_at": "2026-12-17 10:00:00", "findings": [], "dims": [
        {"dimension": "Connections by App", "headers": ["应用", "连接数"], "rows": [["app-a", "9"]], "headline": "x"}]}
    try:
        skillrecord.convert("gaussdb-health", payload, dims=[IIT])
    except skillrecord.RecordError as exc:
        assert isinstance(exc, skillrecord.UnknownDimsError) and exc.unknown == (IIT,)
    else:
        raise AssertionError("点了没有明细的维度应当报错")
