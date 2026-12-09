"""从主诊入口验证退回计数和采集截止线，不连接数据库。"""
import importlib.util
import io
import json
import pathlib
import stat
import time

import pytest

from common.evidence import EvidenceLedger, load_latest, load_ledger, save_ledger

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"


@pytest.fixture
def diagnose(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    spec = importlib.util.spec_from_file_location("diagnose_limits", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("custom", [False, True])
def test_three_submissions_to_same_ledger(tmp_path, monkeypatch, capsys, diagnose, custom):
    ledger = EvidenceLedger("retry", "test", "测试主库", started_at=time.time())
    if custom:
        directory = tmp_path / "shared"
        directory.mkdir(mode=0o755)
        path = directory / "alternate.json"
        path.write_text(json.dumps(ledger.to_dict()))
    else:
        path = save_ledger(ledger)
    for attempt, expected_code in enumerate((2, 2, 0), 1):
        monkeypatch.setattr("sys.stdin", io.StringIO('{"status":"confirmed"}'))
        assert diagnose.main(["render", "--ledger", str(path), "--judgment", "-"]) == expected_code
        output = capsys.readouterr()
        if attempt < 3:
            assert f"第 {attempt} 次退回" in output.err and f"还剩 {3-attempt} 次" in output.err
            assert load_ledger(str(path)).retry_count == attempt
        else:
            assert "还不能确定根因" in output.out and "root_cause" not in output.out
    if custom:
        assert stat.S_IMODE(directory.stat().st_mode) == 0o755


@pytest.mark.parametrize("args", [
    ["confirm", "--pid", "731"],
    ["compare", "--cur-begin", "3", "--cur-end", "4", "--base-begin", "1", "--base-end", "2", "--format", "json"],
])
def test_at_deadline_no_runner_or_query(diagnose, tmp_path, monkeypatch, capsys, args):
    path = tmp_path / "expired.json"
    path.write_text(json.dumps(EvidenceLedger("late", "test", "测试主库", started_at=1000).to_dict()))
    monkeypatch.setattr(time, "time", lambda: 1150.0)   # 分析类问题 150 秒截止(v1.6.1)
    monkeypatch.setattr(diagnose, "_resolve_runner_and_key", lambda *a, **kw: pytest.fail("到点还在建立连接"))
    assert diagnose.main(args + ["--ledger", str(path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["past_deadline"] and not data.get("added_evidence")


def test_last_correction_and_exhausted_ledger(diagnose, tmp_path, monkeypatch, capsys):
    good = {"status": "inconclusive", "inconclusive": {"confirmed_so_far": "已查看时段",
            "missing_evidence": "缺少当时的日志", "next_step": "请提供日志"},
            "kb_adoption": {"precedent_note": "无匹配先例"}}
    path = tmp_path / "last.json"
    path.write_text(json.dumps(EvidenceLedger("last", "test", "测试主库", retry_count=2).to_dict()))
    for raw in (json.dumps(good), "{", json.dumps(good)):
        monkeypatch.setattr("sys.stdin", io.StringIO(raw))
        assert diagnose.main(["render", "--ledger", str(path)]) == 0
        output = capsys.readouterr().out
        if raw == "{":
            assert "还不能确定根因" in output
        elif load_ledger(str(path)).retry_count >= 3:
            assert "写作素材" not in output
        else:
            assert "写作素材" in output


def test_confirm_limits_remaining_budget_and_reports_missing_values(diagnose, tmp_path, monkeypatch, capsys):
    class Runner:
        def run(self, name, params=None):
            if name == "lockwait.root_clues":
                return [{"row_kind": "session", "app_name": "worker"}]
            return []

    path = tmp_path / "active.json"
    path.write_text(json.dumps(EvidenceLedger("active", "test", "测试主库", started_at=1000).to_dict()))
    monkeypatch.setattr(time, "time", lambda: 1149.75)   # 距分析类 150 秒截止线还剩 0.25 秒
    budgets = []
    def runner(conn, *, timeout):
        budgets.append(timeout)
        return Runner(), "test", None
    monkeypatch.setattr(diagnose, "_resolve_runner_and_key", runner)
    assert diagnose.main(["confirm", "--pid", "731", "--ledger", str(path)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(budgets) == 1 and 0 < budgets[0] <= 0.25
    assert data["added_evidence"] and "dur=0" not in data["added_evidence"][0]["summary"]
    assert len(load_ledger(str(path)).items) == 1


def test_concurrent_invalid_submissions_share_one_counter(tmp_path, diagnose):
    import concurrent.futures
    import os
    import subprocess
    import sys

    path = tmp_path / "concurrent.json"
    path.write_text(json.dumps(EvidenceLedger("race", "test", "测试主库").to_dict()))
    args = [sys.executable, str(SCRIPT), "render", "--ledger", str(path), "--judgment", "-",
            "--kb", str(tmp_path / "kb")]
    def submit(_):
        return subprocess.run(args, input='{"status":"confirmed"}', capture_output=True, text=True, env=os.environ)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, range(3)))
    assert sorted(r.returncode for r in results) == [0, 2, 2]
    assert load_ledger(str(path)).retry_count == 3
    assert sum("还不能确定根因" in r.stdout for r in results) == 1


def test_queued_collection_never_starts_after_small_remaining_budget(diagnose, monkeypatch):
    from common import io_util
    from itertools import chain, repeat
    from threading import current_thread, main_thread

    # 主线程确定剩余预算，工作线程取得任务时已过去 20 毫秒。
    main_times = chain((0, 0.02), repeat(1))
    monkeypatch.setattr(io_util.time, "monotonic", lambda: next(main_times) if current_thread() is main_thread() else 0.02)
    ran = []
    results, late = io_util.run_daemon_tasks({"采集": lambda: ran.append(True)}, max_workers=1, timeout_s=0.01,
        on_error=lambda key, exc: str(exc), on_timeout=lambda key, budget: "截止")
    assert not ran and late == ("采集",) and results == {"采集": "截止"}


def test_bound_retry_retains_a_checked_fallback_without_publishing_until_selected(diagnose, tmp_path, monkeypatch, capsys):
    from common.evidence.deferred import publish
    from test_wp5_memory_diagnose_cli_units import _make_ledger, _valid_confirmed_dict

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_RENDER_CALL", "test-call")
    stamp = time.time() - 3
    ledger = _make_ledger(started_at=stamp)
    path = save_ledger(ledger)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_valid_confirmed_dict(actions=[]))))
    assert diagnose.main(["render", "--ledger", str(path), "--judgment=-"]) == 0
    assert load_latest(ledger.instance_key).status == "confirmed"
    capsys.readouterr()
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "retry"))
    path = save_ledger(ledger)
    forged = _valid_confirmed_dict(actions=[{"candidate_id": "A-E999-FAKE"}])
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(forged)))
    assert diagnose.main(["render", "--ledger", str(path), "--judgment=-"]) == 2
    raw = capsys.readouterr()
    assert raw.out.startswith("GSDB_RENDER_RETRY ") and not load_latest(ledger.instance_key)
    receipt = json.loads(raw.out.split(" ", 1)[1])
    assert receipt['call'] == 'test-call' and receipt['repair'] in raw.err
    assert abs(receipt['deadline_ms'] - (stamp + 150) * 1000) < 2   # 分析类问题 150 秒截止(v1.6.1)
    assert receipt['pack']['ledger_id'] == receipt['ledger_id'] == ledger.ledger_id
    publish(receipt['pack'])
    final = load_latest(ledger.instance_key)
    assert final.degraded and final.pack_id == receipt['pack_id']
    assert '当前还不能确定根因' in final.rendered_markdown and final.rendered_markdown == receipt['pack']['rendered_markdown']
