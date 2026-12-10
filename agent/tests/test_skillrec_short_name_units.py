"""record 的技能名:省掉 gaussdb- 前缀的短名按全名记,认不出的报错讲清是名字不对还是不支持(1.6.1-r2)。

模型常写 `record -- topsql …`、`record -- memanalyze history`,原先直接报「技能 topsql 不能用 record」,读起来像
「这个技能不让 record」,白花一步重试。钉住:
  1. 短名补上前缀后可记的,按全名执行与入账,回显第一行提示「已按 gaussdb-xxx 记录」;
  2. 写全名的照旧,不多出提示;
  3. 只补前缀、不放宽:没有转换规则的技能、禁用参数、子命令与必带参数,短名照样被拒;
  4. 补前缀后仍认不出的,报「名字可能写错了,或这个技能不支持 record」,并列出可记技能的全名。
"""
import pathlib

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger

SUPPORTED = ["gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql"]
SPAN = ("--from", "2026-01-02 03:00", "--to", "2026-01-02 03:30")


def _parse(*words):
    return skillrec.parse_command(list(words), SUPPORTED)


# ---------------------------------------------------------------- 短名补全
@pytest.mark.parametrize("words, full, label", [
    (("topsql", *SPAN), "gaussdb-topsql", "gaussdb-topsql"),
    (("memanalyze", "history", "--around", "60m-ago"), "gaussdb-memanalyze", "gaussdb-memanalyze history"),
    (("health", "--include", "conn"), "gaussdb-health", "gaussdb-health"),
])
def test_a_short_name_is_recorded_under_the_full_name(tmp_path, words, full, label):
    cmd = _parse(*words)
    assert (cmd.skill, cmd.label, cmd.args) == (full, label, tuple(words[1:]))
    assert cmd.note == skillrec.SHORT_NAME_NOTE % (words[0], full) and "已按 %s 记录" % full in cmd.note
    argv = skillrec.build_argv(cmd, tmp_path, "s1")
    assert argv[1] == str(tmp_path / full / "scripts" / skillrec.SKILLS[full].entry)


def test_a_full_name_is_unchanged_and_has_no_note():
    cmd = _parse("gaussdb-topsql", *SPAN)
    assert (cmd.skill, cmd.typed, cmd.note) == ("gaussdb-topsql", "", "")
    assert cmd == skillrec.Command("gaussdb-topsql", SPAN)


# ---------------------------------------------------------------- 只补前缀,不放宽
@pytest.mark.parametrize("words, why", [
    (("sqltune", "x"), "技能 gaussdb-sqltune 暂不支持 record"),          # 白名单里有、但这次没有转换规则
    (("wdr", "collect"), "技能 gaussdb-wdr 暂不支持 record"),
    (("topsql", "--live-sample", "60s", *SPAN), "gaussdb-topsql 的 --live-sample 要现场持续采样,record 不放行"),
    (("topsql", "--win", "60", *SPAN), "record 不放行"),                  # 缩写也拦
    (("memanalyze", "watch"), "gaussdb-memanalyze 只放行子命令"),
    (("topsql",), skillrec.TOPSQL_SPAN_ONLY),
    (("health", "-c", "other"), "自己补"),
])
def test_a_short_name_gets_no_more_than_the_full_name(words, why):
    with pytest.raises(skillrec.RecordUsageError) as short:
        _parse(*words)
    with pytest.raises(skillrec.RecordUsageError) as full:
        _parse(skillrec.SKILL_PREFIX + words[0], *words[1:])
    assert why in str(short.value) and str(short.value) == str(full.value)


# ---------------------------------------------------------------- 认不出的名字
@pytest.mark.parametrize("name", ["topsq", "gaussdb-emergency", "emergency", "gaussdb-gaussdb-topsql", "TOPSQL"])
def test_an_unknown_name_says_it_is_the_name_or_not_supported(name):
    with pytest.raises(skillrec.RecordUsageError) as exc:
        _parse(name)
    msg = str(exc.value)
    assert msg == skillrec.UNKNOWN_SKILL % (name, "、".join(SUPPORTED))
    assert "名字可能写错了" in msg and "不支持 record" in msg and "写全名" in msg and "不能用" not in msg


# ---------------------------------------------------------------- 命令行回显
class _Proc:
    returncode, stderr, stdout = 0, "", '{"ok": 1}'


def _cli(monkeypatch, argv):
    row = {"source": "gaussdb-topsql", "category": "sql", "metric": "总耗时", "value": "12s", "objects": ["实例"],
           "summary": "时段内 Top SQL 总耗时 12s", "severity": 0}
    monkeypatch.setattr(skillrecord, "supported", lambda: SUPPORTED)
    monkeypatch.setattr(skillrecord, "convert", lambda skill, payload, **kw: [dict(row)])
    monkeypatch.setattr(skillrecord, "detail_dims", lambda skill, payload: [], raising=False)
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="慢",
                            eval_window={"begin": "now", "end": "now", "mode": "now"},
                            items=(EvidenceItem(id="E1", source="triage.changes", summary="近 24 小时没有变更"),))
    state, out, err, ran = {"ledger": ledger}, [], [], []

    def update(fn):
        state["ledger"] = fn(state["ledger"])
    rc = skillrec.cli(argv, ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0, update=update,
                      skills_dir=pathlib.Path("/skills"), session="s1",
                      run=lambda a, **kw: ran.append(a) or _Proc(), out=out.append, err=err.append)
    return rc, out, err, state["ledger"], ran


def test_cli_runs_a_short_name_and_says_which_skill_was_recorded(monkeypatch):
    rc, out, err, led, ran = _cli(monkeypatch, ["--", "topsql", *SPAN])
    assert rc == 0 and not err and len(led.items) == 2
    first, rest = out[0].splitlines()[0], out[0].splitlines()[1:]
    assert first == skillrec.SHORT_NAME_NOTE % ("topsql", "gaussdb-topsql")
    assert rest[0].startswith("已记入台账 1 条（E2–E2），来源 gaussdb-topsql")
    assert led.items[-1].source == "record:gaussdb-topsql"
    assert ran[0][1] == "/skills/gaussdb-topsql/scripts/topsql.py"


def test_cli_with_a_full_name_prints_no_note_and_unknown_names_change_nothing(monkeypatch):
    rc, out, _, _, _ = _cli(monkeypatch, ["--", "gaussdb-topsql", *SPAN])
    assert rc == 0 and out[0].startswith("已记入台账") and "已按" not in out[0]
    rc, out, err, led, ran = _cli(monkeypatch, ["--", "topsq", *SPAN])
    assert rc == 2 and "认不出技能名 topsq" in err[0] and len(led.items) == 1 and not ran and not out
