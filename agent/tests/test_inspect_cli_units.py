"""inspect.py 入口:与标准库 inspect 同名也能正常启动、子命令转交(--why 记账、render 强制同行复核、路径改写)、
工作目录按会话环境推算(start → fallback 全程不传 --work)。"""
import importlib.util
import json
import os
import pathlib
import subprocess
import sys

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, append_items, load_ledger, save_ledger
from common.inspect import status as st, workdir

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("gsdb_inspect_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(args, env, stdin=""):
    return subprocess.run([sys.executable, "-E", "-s", str(SCRIPT), *args], capture_output=True, text=True,
                          input=stdin, env=env, cwd=str(SCRIPT.parent), timeout=60)


def test_help_runs_from_its_own_directory():
    proc = _run(["--help"], {"PATH": os.environ.get("PATH", "")})
    assert proc.returncode == 0 and "start" in proc.stdout and "fallback" in proc.stdout


def test_start_and_fallback_derive_work_from_session_env(tmp_path):
    env = {"PATH": os.environ.get("PATH", ""), "GSDB_HOME": str(tmp_path / "home"),
           workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: "ses_cliunit0001",
           workdir.ENV_SESSION_CREATED_MS: "1765417512000", workdir.ENV_TRIGGER_TEXT: '{"db": "corebank"}'}
    proc = _run(["start"], env)
    work = tmp_path / "work" / "ses_cliunit0001"
    assert proc.returncode == 0, proc.stderr
    assert st.last_line(proc.stdout) == st.read(work).comment() and st.read(work).status == "rejected"
    again = _run(["fallback"], env)
    assert again.returncode == 0 and st.parse_comment(st.last_line(again.stdout)).fallback is True


def test_stdin_trigger_when_env_has_none(tmp_path):
    env = {"PATH": os.environ.get("PATH", ""), "GSDB_HOME": str(tmp_path / "home"),
           workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: "ses_cliunit0002"}
    proc = _run(["start", "--stdin"], env, stdin='{"instance": "a/b"}')
    assert proc.returncode == 0 and "instance" in proc.stdout
    saved = json.loads((tmp_path / "work" / "ses_cliunit0002" / workdir.TRIGGER_FILE).read_text(encoding="utf-8"))
    assert saved == {"instance": "a/b"}


def test_missing_work_without_session_is_an_error(tmp_path):
    proc = _run(["finish"], {"PATH": os.environ.get("PATH", ""), "GSDB_HOME": str(tmp_path)})
    assert proc.returncode != 0 and workdir.ENV_SESSION_ID in proc.stderr


def test_split_why(cli):
    assert cli._split_why(["--ledger", "x", "--why", "补对象槽", "--", "gaussdb-health", "--why", "y"]) == (
        ["--ledger", "x", "--", "gaussdb-health", "--why", "y"], "补对象槽")
    assert cli._split_why(["--why=补时间槽", "--", "s"]) == (["--", "s"], "补时间槽")
    assert cli._split_why(["--ledger", "x"]) == (["--ledger", "x"], "")


def test_rewrite_points_commands_back_to_inspect(cli):
    text = "python3 %s render --ledger x\nskills/gaussdb-diagnose/scripts/diagnose.py" % cli.DIAGNOSE
    out = cli._rewrite(text)
    assert str(cli.DIAGNOSE) not in out and "gaussdb-inspect/scripts/inspect.py" in out
    assert "GSDB_RENDER_CALL" not in cli._child_env() or "GSDB_RENDER_CALL" not in os.environ


def test_render_forces_peer_review(cli, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_forward", lambda sub, argv: (seen.append((sub, list(argv))), (3, "", "检查单\n"))[1])
    assert cli.cmd_forward("render", ["--ledger", "x"]) == 3
    assert cli.cmd_forward("render", ["--ledger", "x", "--peer-reviewed"]) == 3
    assert seen[0][1][-1] == "--peer-review" and "--peer-review" not in seen[1][1]


def test_record_notes_supplement_in_state(cli, monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    work = workdir.ensure(tmp_path / "work" / "ses_cliunit0003")
    workdir.save_state(work, {"phase": "started", "supplements": []})
    ledger = EvidenceLedger(ledger_id="L-cli", instance_key="k1", env_summary="e", inspect={"work": str(work)})
    path = str(save_ledger(ledger))

    def fake_forward(sub, argv):
        added = append_items(load_ledger(path), [EvidenceItem(id="", source="health.conn", summary="连接 80%")])
        save_ledger(added)
        return 0, "已记录\n", ""
    monkeypatch.setattr(cli, "_forward", fake_forward)
    code = cli.cmd_forward("record", ["--ledger", path, "--why", "补对象槽", "--", "gaussdb-health"])
    state = workdir.load_state(work)
    assert code == 0 and len(state["supplements"]) == 1
    entry = state["supplements"][0]
    assert entry["skill"] == "gaussdb-health" and entry["why"] == "补对象槽" and len(entry["evidence_ids"]) == 1
    assert (work / "ledger").is_dir()
