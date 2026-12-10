"""diagnose.py record 的挂接与证据门把关。

record 用子进程执行白名单只读技能，把技能输出转成台账条目(数字一律来自技能输出)。守这几条：
  · 放行 health、memanalyze(snapshot / history)、topsql，r2 起另放行 lockwait、wdr collect 等只读技能；
    lockwait 的 --deadlock-log 读调用方给的文件或标准输入、wdr collect 的 --save-html / --save-evidence 往任意路径写文件，
    这些参数(连缩写)一律不放行；技能子进程不读标准输入；
  · 技能连的必须是台账所属的实例：所选会话属于别的实例时不执行、台账不变(否则台账会混进别的实例的实测)；
  · 分支自报的证据冒充不了 record 的来源：source 以「record:」开头的自报条目改记为该分支的推断、未证实。
"""
import pathlib
import subprocess

import pytest

from common import skillrecord
from common.evidence import load_ledger, save_ledger, skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger, parse_branch_result
from test_wp5_memory_diagnose_cli_units import _load_diagnose_module, _make_ledger  # noqa: E402

COMMAND = ["--", "gaussdb-health", "--include", "wal"]


def _cli(tmp_path, monkeypatch, key):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    mod = _load_diagnose_module()
    ledger = _make_ledger()
    path = str(save_ledger(ledger))
    calls = []
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (object(), key(ledger), None))
    monkeypatch.setattr(mod.skillrec, "cli", lambda argv, **kw: calls.append((list(argv), kw)) or 0)
    return mod, ledger, path, calls


def test_record_runs_the_skill_only_against_the_ledger_instance(tmp_path, monkeypatch, capsys):
    mod, ledger, path, calls = _cli(tmp_path, monkeypatch, key=lambda led: led.instance_key)
    assert mod.main(["record", "--ledger", path, *COMMAND]) == 0
    (argv, kw), = calls
    assert argv == COMMAND and kw["ledger_ref"] == path and kw["script_path"] == mod.__file__
    assert kw["ledger"].ledger_id == ledger.ledger_id and kw["budget_s"] > 0


def test_a_session_on_another_instance_is_refused_and_the_ledger_is_unchanged(tmp_path, monkeypatch, capsys):
    mod, ledger, path, calls = _cli(tmp_path, monkeypatch, key=lambda led: "other__db")
    assert mod.main(["record", "--ledger", path, *COMMAND]) == 2
    assert not calls and "不同实例" in capsys.readouterr().err
    assert load_ledger(path).items == ledger.items


def test_a_branch_cannot_claim_a_record_source():
    raw = {"branch_id": "B_X", "evidence": [
        {"source": "record:gaussdb-health", "kind": "measured", "metric": "WAL_RATE_HIGH", "value": 99,
         "summary": "日志生成 99 MB/s", "objects": ["etl-app"], "confirmed": True},
        {"source": "gaussdb-lockwait", "kind": "measured", "metric": "waiters", "value": 3,
         "summary": "等锁会话 3 个", "objects": ["pid=7"]}]}
    forged, honest = parse_branch_result(raw).evidence
    assert (forged.source, forged.kind, forged.confirmed) == ("branch:B_X", "inferred", False)
    assert (honest.source, honest.kind, honest.confirmed) == ("gaussdb-lockwait", "measured", True)


# ---------------------------------------------------------------- record 的白名单与禁用参数,技能不读标准输入

ALL_FIVE = ["gaussdb-health", "gaussdb-lockwait", "gaussdb-memanalyze", "gaussdb-topsql", "gaussdb-wdr"]
ROW = {"source": "gaussdb-health", "category": "conn", "metric": "连接数", "value": "120/1000",
       "objects": ["实例"], "summary": "实例 连接数 120/1000（此刻）", "severity": 0}


class _Proc:
    def __init__(self, stdout):
        self.stdout, self.returncode, self.stderr = stdout, 0, ""


def _record(monkeypatch, argv):
    """转换规则假定五个技能都有(lockwait、wdr 也有),看放行只由 record 的白名单决定。"""
    monkeypatch.setattr(skillrecord, "supported", lambda: ALL_FIVE)
    monkeypatch.setattr(skillrecord, "convert", lambda skill, payload, **kw: [ROW])
    state = {"ledger": EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例",
                                      items=(EvidenceItem(id="E1", source="triage.changes", summary="近 24 小时没有变更"),))}
    ran, err = [], []

    def run(cmd, **kw):
        ran.append((cmd, kw))
        return _Proc('{"ok": 1}')

    def update(fn):
        state["ledger"] = fn(state["ledger"])

    rc = skillrec.cli(argv, ledger=state["ledger"], ledger_ref="/tmp/l.json", budget_s=120.0, update=update,
                      skills_dir=pathlib.Path("/skills"), session="s1", run=run, out=lambda s: None, err=err.append)
    return rc, state["ledger"], ran, "\n".join(err)


@pytest.mark.parametrize("argv", [["--", "gaussdb-lockwait"], ["--", "gaussdb-wdr", "collect", "--begin", "1", "--end", "2"]])
def test_lockwait_and_wdr_collect_are_recordable(monkeypatch, argv):
    rc, ledger, ran, _ = _record(monkeypatch, argv)
    assert rc == 0 and len(ran) == 1 and len(ledger.items) == 2
    assert {"gaussdb-lockwait", "gaussdb-wdr"} <= set(skillrec.SKILLS)


@pytest.mark.parametrize("argv,why", [
    (["--", "gaussdb-lockwait", "--deadlock-log", "-"], "读调用方"),
    (["--", "gaussdb-lockwait", "--deadlock=-"], "读调用方"),
    (["--", "gaussdb-wdr", "collect", "--save-evidence=/tmp/l.json"], "往文件"),
    (["--", "gaussdb-wdr", "collect", "--save-html", "/tmp/x.html"], "往文件"),
    (["--", "gaussdb-wdr", "snaps"], "只放行子命令")])
def test_lockwait_and_wdr_file_flags_are_refused_before_running(monkeypatch, argv, why):
    rc, ledger, ran, err = _record(monkeypatch, argv)
    assert rc == 2 and not ran and why in err
    assert [it.id for it in ledger.items] == ["E1"]


@pytest.mark.parametrize("argv", [["--", "gaussdb-health", "--include", "conn"],
                                  ["--", "gaussdb-memanalyze", "history", "--around", "60m-ago"],
                                  ["--", "gaussdb-memanalyze", "snapshot"],
                                  ["--", "gaussdb-topsql", "--from", "30m-ago", "--to", "now"]])
def test_the_three_released_skills_run_with_stdin_closed(monkeypatch, argv):
    rc, ledger, ran, _ = _record(monkeypatch, argv)
    assert rc == 0 and len(ledger.items) == 2 and ledger.items[-1].source.startswith("record:")
    (cmd, kw), = ran
    assert kw["stdin"] is subprocess.DEVNULL and kw["capture_output"] is True
    assert cmd[-4:] == ["--format", "json", "--session", "s1"]


@pytest.mark.parametrize("argv", [["--", "gaussdb-topsql"], ["--", "gaussdb-topsql", "--by", "cpu"],
                                  ["--", "gaussdb-topsql", "--since-last"], ["--", "gaussdb-topsql", "--to", "now"]])
def test_topsql_without_a_time_span_is_refused(monkeypatch, argv):
    """不带 --from 的 topsql 是统计重置以来的累计榜:不对应此刻或所问时段,不许作为已证实实测记进台账。"""
    rc, ledger, ran, err = _record(monkeypatch, argv)
    assert rc == 2 and not ran and skillrec.TOPSQL_SPAN_ONLY in err
    assert [it.id for it in ledger.items] == ["E1"]


@pytest.mark.parametrize("span", [["--from", "30m-ago", "--to", "now"], ["--from=2031-04-02 09:10", "--to=now"]])
def test_topsql_with_a_time_span_is_recorded(monkeypatch, span):
    rc, ledger, ran, _ = _record(monkeypatch, ["--", "gaussdb-topsql", *span])
    assert rc == 0 and len(ran) == 1 and len(ledger.items) == 2


@pytest.mark.parametrize("argv", [
    ["record", "--ledger", "{own}", "--led", "{other}", *COMMAND],
    ["record", "--led={other}", *COMMAND],
    ["render", "--ledger", "{own}", "--led", "{other}", "--judgment=-"],
    ["render", "--ledger", "{own}", "--inst", "k", "--judgment=-"],
])
def test_record_and_render_refuse_abbreviated_options(tmp_path, monkeypatch, capsys, argv):
    # 插件按完整选项名认台账(toolscope._ledger_arg);缩写若被 argparse 接受,实际用的台账就和插件核对的不是同一个
    mod, _ledger, path, calls = _cli(tmp_path, monkeypatch, key=lambda led: led.instance_key)
    words = [w.format(own=path, other=str(tmp_path / "other.json")) for w in argv]
    with pytest.raises(SystemExit) as exc:
        mod.main(words)
    assert exc.value.code == 2 and calls == []
    assert "error:" in capsys.readouterr().err
