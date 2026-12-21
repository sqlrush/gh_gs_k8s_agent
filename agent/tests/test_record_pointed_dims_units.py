"""record 没点名维度时,按明细截断说明「全量分布见「<维>」」一并记下那一维的逐行读数(common/evidence/skillrec.py,v1.7.3 rc5)。

体检的长事务明细只列最老的 10 个,截断说明指去「Idle-in-Transaction by Statement」。原先不带 --dims 的 record 只记那一维的
概况,回执里没有按语句的逐行计数;模型再点名记一次时又常带着 --include 把那一维筛掉,最后只能从台账明细里转述。钉住:
  1. 不带 --dims、截断说明指到的维度这次也采到时:逐行读数记进台账、回执先列它们并说明一句,可选维度里不再列它;
  2. 指到的维度被技能参数筛掉(这次没采到)时照原样,不报错;
  3. 点名了 --dims 时照点名的来,不额外加维度。
语句、应用名都是合成输入。
"""
from common import skillrecord
from common.evidence import skillrec
from test_record_dims_echo_units import RECEIPT_ROW, STMT_A, STMT_B, _health_payload, _ledger  # noqa: E402

IIT = "Idle-in-Transaction by Statement"


def _cmd():
    return skillrec.parse_command(["gaussdb-health"], skillrecord.supported())


def test_cut_note_names_the_dimension_it_points_to():
    rows = skillrecord.convert("gaussdb-health", _health_payload())
    assert skillrec.pointed_dims(rows) == (IIT,)
    assert skillrec.pointed_dims([r for r in rows if r["metric"] != skillrec.CUT_METRIC]) == ()


def test_without_dims_the_pointed_dimension_rows_are_recorded_and_listed_first():
    rec = skillrec.record(_ledger(), _cmd(), _health_payload(), skillrecord.convert)
    assert rec.pointed == (IIT,)
    text = "\n".join(skillrec.summary_lines(rec, _cmd()))
    assert skillrec.POINTED_ECHO % IIT in text
    assert RECEIPT_ROW.findall(text) == [(STMT_A, "79"), (STMT_B, "12")]
    first_rows = text.splitlines()[2:5]                  # 首行「已记入…」、次行说明;随后是这一维的概况与逐行读数
    assert all(IIT in line for line in first_rows), first_rows


def test_dimension_filtered_out_by_skill_args_falls_back_quietly():
    payload = _health_payload()
    payload = dict(payload, dims=[d for d in payload["dims"] if d["dimension"] != IIT])
    rec = skillrec.record(_ledger(), _cmd(), payload, skillrecord.convert)
    assert rec.pointed == () and rec.added
    text = "\n".join(skillrec.summary_lines(rec, _cmd()))
    assert skillrec.POINTED_ECHO % IIT not in text and not RECEIPT_ROW.findall(text)


def test_named_dims_are_taken_as_given():
    names = ["Connections by App"]
    rec = skillrec.record(_ledger(), _cmd(), _health_payload(), skillrecord.convert, dims=names)
    assert rec.pointed == ()
    text = "\n".join(skillrec.summary_lines(rec, _cmd(), named=names))
    assert skillrec.POINTED_ECHO % IIT not in text and "Connections by App：app-a 的 连接数 = 171" in text


def test_pointed_dimension_is_not_offered_again(monkeypatch):
    import pathlib
    import json
    from common.evidence.ledger import EvidenceLedger
    monkeypatch.setattr(skillrecord, "supported", lambda: ["gaussdb-health"])
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="会话挂着不动",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    out, err = [], []
    stdout = json.dumps(_health_payload(), ensure_ascii=False)
    rc = skillrec.cli(["--", "gaussdb-health"], ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0,
                      update=lambda fn: fn(ledger), skills_dir=pathlib.Path("/skills"), session="s1",
                      run=lambda a, **kw: type("P", (), {"returncode": 0, "stderr": "", "stdout": stdout})(),
                      out=out.append, err=err.append)
    text = "\n".join(out)
    assert rc == 0, err
    assert RECEIPT_ROW.findall(text) == [(STMT_A, "79"), (STMT_B, "12")]
    offered = [line for line in text.splitlines() if line.startswith("要某一维度的逐行明细")]
    assert offered and IIT not in offered[0]
