"""record 的 --dims 写错位置的容错(common/evidence/skillrec.parse_command / cli)。

--dims 是 record 自己的参数,要写在 -- 之前;模型常把它写进技能参数(`-- gaussdb-health --include … --dims X`),
技能不认这个参数就报 unrecognized arguments、白花一步。钉住:
  1. `-- <技能>` 之后的 --dims X / --dims=X 挪回 record 自己的参数,技能子进程不再收到它;回执开头提示一行;
  2. 写在 -- 之前的照旧,不多出提示;前后都写了就合并(先 record 自己的,去重);
  3. 技能自己也有同名参数(SkillSpec.own_flags 登记)时原样转给技能,不挪;登记与技能脚本里的参数定义对得上;
  4. --dims 后面没写维度名时报用法错,台账不变;挪过之后技能或转换失败,错误输出里也说明 --dims 已按 record 的参数处理。
"""
import dataclasses
import json
import pathlib
import re

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceLedger

ROOT = pathlib.Path(__file__).resolve().parents[1]
SUPPORTED = ["gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql"]
DIMS = "Connections by App,Long & Idle Transactions"


def _parse(*words, supported=SUPPORTED):
    return skillrec.parse_command(list(words), supported)


# ---------------------------------------------------------------- 解析:挪回与不挪
@pytest.mark.parametrize("words", [
    ("gaussdb-health", "--include", "overview,conn", "--dims", DIMS),
    ("gaussdb-health", "--include", "overview,conn", "--dims=%s" % DIMS),
    ("gaussdb-health", "--dims", DIMS, "--include", "overview,conn"),
])
def test_dims_after_the_skill_are_moved_back_to_record(words):
    cmd = _parse(*words)
    assert cmd.args == ("--include", "overview,conn")
    assert cmd.moved_dims == ("Connections by App", "Long & Idle Transactions")
    assert cmd.notes == (skillrec.MOVED_DIMS_NOTE % DIMS,) and "写在 -- 之前" in cmd.notes[0]
    argv = skillrec.build_argv(cmd, pathlib.Path("/skills"), "s1")
    assert not [w for w in argv if w.startswith("--dims")], "技能子进程不再收到 --dims"


def test_subcommand_skills_and_short_names_keep_their_checks_after_the_move():
    cmd = _parse("memanalyze", "--dims", "Top Contexts", "snapshot")
    assert (cmd.skill, cmd.args, cmd.moved_dims) == ("gaussdb-memanalyze", ("snapshot",), ("Top Contexts",))
    assert cmd.notes == (skillrec.SHORT_NAME_NOTE % ("memanalyze", "gaussdb-memanalyze"),
                         skillrec.MOVED_DIMS_NOTE % "Top Contexts")
    with pytest.raises(skillrec.RecordUsageError, match="只放行子命令"):
        _parse("gaussdb-memanalyze", "--dims", "x", "watch")


def test_dims_written_before_the_separator_are_untouched():
    cmd = _parse("gaussdb-health", "--include", "overview,conn")
    assert (cmd.moved_dims, cmd.notes) == ((), ())
    assert cmd == skillrec.Command("gaussdb-health", ("--include", "overview,conn"))


@pytest.mark.parametrize("words", [
    ("gaussdb-health", "--dims"), ("gaussdb-health", "--dims", "--include", "conn"), ("gaussdb-health", "--dims="),
])
def test_dims_without_a_name_is_a_usage_error(words):
    with pytest.raises(skillrec.RecordUsageError) as exc:
        _parse(*words)
    assert str(exc.value) == skillrec.DIMS_VALUE_MISSING


def test_a_skill_with_its_own_dims_flag_keeps_it(monkeypatch):
    own = dataclasses.replace(skillrec.SKILLS["gaussdb-health"], own_flags=(skillrec.RECORD_DIMS,))
    monkeypatch.setitem(skillrec.SKILLS, "gaussdb-health", own)
    cmd = _parse("gaussdb-health", "--dims", "a,b", "--include", "conn")
    assert cmd.args == ("--dims", "a,b", "--include", "conn") and (cmd.moved_dims, cmd.notes) == ((), ())
    assert "--dims" in skillrec.build_argv(cmd, pathlib.Path("/skills"), "s1"), "原样转给技能"


_OWN_DIMS = re.compile(r"""add_argument\(\s*["']--dims""")


def test_own_flags_match_what_the_skill_scripts_define():
    """只有 diagnose 的 record 自己定义了 --dims;可记技能里谁也定义了(连 --dims-xxx 这种能被缩写成 --dims 的),
    就必须登记进 own_flags,否则 record 会把技能自己的参数挪走。"""
    prefix = re.compile(r"""["']--dims""")
    for name, spec in skillrec.SKILLS.items():
        scripts = ROOT / "skills" / name / "scripts"
        hits = [p.name for p in sorted(scripts.glob("*.py")) if prefix.search(p.read_text(encoding="utf-8"))]
        assert bool(hits) == (skillrec.RECORD_DIMS in spec.own_flags), (name, hits)
    shared = [str(p.relative_to(ROOT)) for p in sorted((ROOT / "common").rglob("*.py"))
              if _OWN_DIMS.search(p.read_text(encoding="utf-8"))]
    assert not shared, "公共参数里不该有 --dims:%s" % shared
    diagnose = (ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py").read_text(encoding="utf-8")
    assert _OWN_DIMS.search(diagnose), "record 自己的 --dims 还在"


# ---------------------------------------------------------------- 命令行:回执提示、合并、失败时的说明
ROWS = [
    {"source": "gaussdb-health", "category": "Connections by App", "metric": "连接数", "value": 9,
     "objects": ["app-a"], "summary": "此刻，Connections by App：app-a 的 连接数 = 9", "severity": 0},
    {"source": "gaussdb-health", "category": "Long & Idle Transactions", "metric": "时长(s)", "value": 30,
     "objects": ["101"], "summary": "此刻，Long & Idle Transactions：101 的 时长(s) = 30", "severity": 0},
]


class _Proc:
    returncode, stderr, stdout = 0, "", json.dumps({"ok": 1})


def _cli(monkeypatch, argv, dims=(), convert=None):
    seen = {}

    def fake_convert(skill, payload, **kw):
        seen["dims"] = kw.get("dims")
        if convert:
            return convert(skill, payload, **kw)
        return [dict(r) for r in ROWS]
    monkeypatch.setattr(skillrecord, "supported", lambda: SUPPORTED)
    monkeypatch.setattr(skillrecord, "convert", fake_convert)
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="连接越来越多",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    state, out, err, ran = {"ledger": ledger}, [], [], []

    def update(fn):
        state["ledger"] = fn(state["ledger"])
    rc = skillrec.cli(argv, ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0, update=update,
                      skills_dir=pathlib.Path("/skills"), session="s1", dims=list(dims),
                      run=lambda a, **kw: ran.append(a) or _Proc(), out=out.append, err=err.append)
    return rc, "\n".join(out), "\n".join(err), state["ledger"], ran, seen


def test_cli_moves_the_dims_records_the_named_rows_and_says_so(monkeypatch):
    rc, out, err, led, ran, seen = _cli(monkeypatch, ["--", "gaussdb-health", "--include", "overview,conn",
                                                      "--dims", DIMS])
    assert rc == 0 and not err
    assert seen["dims"] == ["Connections by App", "Long & Idle Transactions"]
    assert ran[0][2:] == ["--include", "overview,conn", "--format", "json", "--session", "s1"]
    first, second = out.splitlines()[:2]
    assert first == skillrec.MOVED_DIMS_NOTE % DIMS and second.startswith("已记入台账 2 条")
    assert "app-a 的 连接数 = 9" in out and "101 的 时长(s) = 30" in out
    assert "在 record 与 -- 之间加 --dims" not in out, "点了维度就不再提示可点的维度"


def test_cli_with_dims_before_the_separator_prints_no_note(monkeypatch):
    rc, out, err, _led, ran, seen = _cli(monkeypatch, ["--", "gaussdb-health", "--include", "conn"],
                                         dims=["Connections by App"])
    assert rc == 0 and not err and seen["dims"] == ["Connections by App"]
    assert out.startswith("已记入台账") and "--dims 写在了 -- 之后" not in out


def test_cli_merges_dims_from_both_places_in_order_without_repeats(monkeypatch):
    rc, _out, _err, _led, _ran, seen = _cli(
        monkeypatch, ["--", "gaussdb-health", "--dims=Long & Idle Transactions,Connections by App"],
        dims=["Connections by App"])
    assert rc == 0 and seen["dims"] == ["Connections by App", "Long & Idle Transactions"]


def test_cli_refuses_a_dims_without_names_before_running_the_skill(monkeypatch):
    rc, out, err, led, ran, _seen = _cli(monkeypatch, ["--", "gaussdb-health", "--dims"])
    assert rc == 2 and not ran and not out and skillrec.DIMS_VALUE_MISSING in err and not led.items


def test_a_failed_record_after_the_move_still_says_where_dims_went(monkeypatch):
    def unknown(skill, payload, **kw):
        raise skillrecord.RecordError("没有这些维度的逐行明细:X(能点的:Connections by App)")
    rc, out, err, led, _ran, _seen = _cli(monkeypatch, ["--", "gaussdb-health", "--dims", "X"], convert=unknown)
    assert rc == 3 and not out and not led.items
    assert "没有这些维度的逐行明细:X" in err and skillrec.MOVED_DIMS_NOTE % "X" in err
    rc, _out, err, _led, _ran, _seen = _cli(monkeypatch, ["--", "gaussdb-health"], dims=["X"], convert=unknown)
    assert rc == 3 and "--dims 写在了 -- 之后" not in err, "没挪过就不提"


# ---------------------------------------------------------------- 经 diagnose.py 的参数解析走一遍:两种实际写法
from common.evidence import load_ledger, save_ledger  # noqa: E402
from test_record_dims_echo_units import RECEIPT_ROW, STMT_A, STMT_B, _health_payload  # noqa: E402
from test_wp5_memory_diagnose_cli_units import _load_diagnose_module, _make_ledger  # noqa: E402

IIT, XACT, APPS = "Idle-in-Transaction by Statement", "Long & Idle Transactions", "Connections by App"
ONLY_CONN = ("Overview", "Connections", APPS)          # --include overview,conn 采到的维度


def _fake_health(ran):
    """模拟 health.py:它没有 --dims(写进技能参数就报 unrecognized arguments);带 --include 时只给采到的维度。"""
    def run_skill(argv, timeout, run=None, stdin_text=None):
        ran.append(list(argv))
        if any(w.split("=", 1)[0] == "--dims" for w in argv):
            raise skillrec.RecordRunError("技能退出码 2,输出不是 JSON:health.py: error: unrecognized arguments: --dims")
        payload = _health_payload()
        if "--include" in argv:
            payload = dict(payload, dims=[d for d in payload["dims"] if d["dimension"] in ONLY_CONN],
                           findings=[f for f in payload["findings"] if f["dimension"] in ONLY_CONN])
        return payload
    return run_skill


def _diagnose(tmp_path, monkeypatch, *argv):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    mod = _load_diagnose_module()
    ledger = _make_ledger()
    path = str(save_ledger(ledger))
    ran = []
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (object(), ledger.instance_key, None))
    monkeypatch.setattr(skillrec, "run_skill", _fake_health(ran))
    rc = mod.main(["record", "--ledger", path, *argv])
    return rc, ran, len(load_ledger(path).items) - len(ledger.items)


def test_dims_written_after_the_skill_with_include_reach_record_and_name_what_is_missing(tmp_path, monkeypatch, capsys):
    """`-- gaussdb-health --include overview,conn --dims "…"`:不再是技能报 unrecognized arguments;但 --include 没采
    长事务一维,点名的两维这次没有,record 报出能点的维度,并说明 --dims 已按 record 的参数处理。台账不变。"""
    rc, ran, added = _diagnose(tmp_path, monkeypatch, "--", "gaussdb-health", "--include", "overview,conn",
                               "--dims", "%s,%s" % (IIT, XACT))
    err = capsys.readouterr().err
    assert rc == 3 and added == 0 and "--dims" not in ran[0] and "unrecognized" not in err
    assert "没有这些维度的逐行明细" in err and APPS in err and skillrec.MOVED_DIMS_NOTE % ("%s,%s" % (IIT, XACT)) in err


def test_dims_written_after_the_skill_record_the_named_rows(tmp_path, monkeypatch, capsys):
    rc, ran, added = _diagnose(tmp_path, monkeypatch, "--", "gaussdb-health", "--dims", "%s,%s" % (IIT, XACT))
    out = capsys.readouterr().out
    assert rc == 0 and added > 0 and "--dims" not in ran[0]
    assert out.splitlines()[0] == skillrec.MOVED_DIMS_NOTE % ("%s,%s" % (IIT, XACT))
    assert RECEIPT_ROW.findall(out) == [(STMT_A, "79"), (STMT_B, "12")]


def test_three_dims_before_the_separator_show_every_named_dimension(tmp_path, monkeypatch, capsys):
    rc, ran, added = _diagnose(tmp_path, monkeypatch, "--dims", "%s,%s,%s" % (IIT, XACT, APPS), "--", "gaussdb-health")
    out = capsys.readouterr().out
    assert rc == 0 and added == skillrec.MAX_ITEMS and "--dims 写在了 -- 之后" not in out
    assert RECEIPT_ROW.findall(out) == [(STMT_A, "79"), (STMT_B, "12")]
    assert "%s：7000 的 时长(s) = 9000" % XACT in out and "%s：app-a 的 连接数 = 171" % APPS in out
