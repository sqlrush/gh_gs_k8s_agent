"""v1.6.1 A1:截止收尾时按本轮首诊台账现场渲染缺证结论(common/evidence/deferred.py --ledger)。

插件(docker/opencode-plugins/turn-closing.js)在截止线到了、本轮还没通过证据门时调用它:缺证结论照常存档,
输出的 markdown 就是收尾写作失败或来不及时直接交给用户的兜底文本。
"""
import json
import os
import pathlib
import subprocess
import sys
import time

from common.evidence import load_latest, save_ledger
from test_wp5_memory_diagnose_cli_units import _make_ledger

_SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"


def _run(args, home, stdin=""):
    env = dict(os.environ, GSDB_HOME=str(home))
    return subprocess.run([sys.executable, "-I", str(_SCRIPT), *args], input=stdin, env=env,
                          text=True, capture_output=True, timeout=30)


def test_ledger_closeout_publishes_a_degraded_conclusion_and_prints_its_markdown(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger = _make_ledger(started_at=time.time() - 151)
    path = save_ledger(ledger)
    result = _run(["--ledger", str(path), "--reason", "采集时间已到"], tmp_path)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    assert out["ledger_id"] == ledger.ledger_id and out["pack_id"]
    assert "当前还不能确定根因" in out["markdown"]
    latest = load_latest(ledger.instance_key)
    assert latest.degraded and latest.status == "inconclusive" and latest.pack_id == out["pack_id"]
    assert latest.rendered_markdown == out["markdown"] and latest.ledger_id == ledger.ledger_id


def test_ledger_closeout_refuses_missing_or_malformed_ledgers_without_publishing(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    bogus = tmp_path / "not-a-ledger.json"
    bogus.write_text("[]", encoding="utf-8")
    for args in (["--ledger", str(tmp_path / "missing.json")], ["--ledger", str(bogus)], ["--ledger", "relative.json"],
                 ["--ledger", str(tmp_path / "x.txt")]):
        result = _run(args, tmp_path)
        assert result.returncode == 2 and result.stdout == "" and result.stderr.startswith("error: "), args
    assert not list(tmp_path.rglob("latest.json"))


def test_stdin_mode_still_publishes_only_a_verified_degraded_pack(tmp_path):
    result = _run([], tmp_path, stdin=json.dumps({"status": "confirmed", "degraded": False}))
    assert result.returncode == 2 and "error: " in result.stderr
