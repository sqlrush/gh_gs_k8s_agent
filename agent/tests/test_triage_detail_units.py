"""在临时状态目录验证首诊明细的原会话和台账归属。"""
import importlib.util
import json
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))


class Runner:
    def run(self, name, params=None):
        return []


def diagnose_cli():
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("triage_detail_cli", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


def test_detail_reads_only_the_registered_pack_of_the_same_session(tmp_path, monkeypatch, capsys):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    monkeypatch.delenv(session.ENV_HANDLE, raising=False)
    monkeypatch.setattr(session, "_selected", None)
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="demo", user="demo")
    first, second = session.save(conn), session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_args, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    assert cli.main(["triage", "--session", first, "--format", "json"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    path = receipt["ledger_file"]
    records = [pathlib.Path(path), pathlib.Path(receipt["pack"]["detail_file"])]
    before = [p.stat().st_mtime_ns for p in records]
    args = ["detail", "--ledger", path]
    assert cli.main([*args, "--session", first]) == 0
    assert json.loads(capsys.readouterr().out) == {"evidence": receipt["pack"]["evidence"]}
    assert cli.main([*args, "--section", "action_candidates"]) == 0
    assert json.loads(capsys.readouterr().out) == {"action_candidates": receipt["pack"]["action_candidates"]}
    assert [p.stat().st_mtime_ns for p in records] == before
    assert cli.main([*args, "--session", second]) == 2
    denied = capsys.readouterr()
    assert not denied.out and "会话" in denied.err
    assert cli.main(["detail", "--session", first, "--ledger", str(tmp_path / "other.json")]) == 2
    assert not capsys.readouterr().out
    session.use(None)
    monkeypatch.delenv(session.ENV_HANDLE)
    assert cli.main(args) == 2
    assert not capsys.readouterr().out
