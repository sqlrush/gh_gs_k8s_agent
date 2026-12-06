"""时段锁回看的覆盖信息经首诊和提交保留到写作素材。"""
import json

from pathlib import Path


def test_historical_lock_gap_survives_render_when_other_history_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    from test_wp5_memory_diagnose_cli_units import _FakeRunner, _load_diagnose_module

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    cli = _load_diagnose_module()
    runner = _FakeRunner({"env.obs_coverage": [
        {"src": "gs_asp", "row_cnt": 0},
        {"src": "statement_history", "row_cnt": 8, "earliest": "2026-12-06 12:20", "latest": "2026-12-06 12:36"},
    ]})
    monkeypatch.setattr(cli, "_resolve_runner_and_key", lambda *a, **k: (runner, "demo", None))
    assert cli.main(["triage", "--begin-time", "2026-12-06 12:20", "--end-time", "2026-12-06 12:36",
                     "--query", "几分钟前有一阵业务卡了半分钟，现在已经恢复，查查当时谁挡了谁",
                     "--kb", str(tmp_path / "kb")]) == 0
    out = capsys.readouterr().out
    judgment = json.loads(out.splitlines()[-1])
    assert judgment["status"] == "inconclusive" and "gs_asp" in judgment["inconclusive"]["confirmed_so_far"]
    path = tmp_path / "judgment.json"
    path.write_text(json.dumps(judgment))
    ledger = next((tmp_path / "evidence" / "demo").glob("*.json"))
    assert cli.main(["render", "--ledger", str(ledger), "--judgment", str(path)]) == 0
    material = capsys.readouterr().out
    assert "gs_asp 落表样本未覆盖所问时段" in material and "生产环境禁止查询 ASP 内存视图" in material
    assert "请提供故障时段的数据库运行日志" in material
    path.write_text(json.dumps({"status": "inconclusive"}))
    assert cli.main(["render", "--ledger", str(ledger), "--judgment", str(path)]) == 0
    assert "gs_asp 落表样本未覆盖所问时段" in capsys.readouterr().out
