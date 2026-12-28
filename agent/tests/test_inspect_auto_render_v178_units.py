"""取证截止后由插件替模型提交预填判断:inspect.py submit --render(v1.7.8)。

现场(1.7.7):日检核对某张表索引占用的那次,白名单补查被延到截止线(时限 85%)之后才返回(第 258.7 秒),插件附上
预填提交块;模型读块、抄 JSON、等 render 又用了 15–17 秒(第 275.5 秒才交),正文写到第 296.6 秒被到点交付插件切掉,
改交兜底(status.json 记 fallback=true)。同一处在 1.7.6 是模型自己写完(第 298.5 秒),余量本来就只有一两秒。
钉住:取证截止后插件直接跑 `inspect.py submit --session <句柄> --work <目录> --render`:按台账现算的预填判断
(与 inspect.py submit 给的同一份、已在本地过了证据门)走同一条 render(同一证据门,带 --session、--peer-reviewed),
通过后自动 finish,标准输出是写作素材与巡检状态;status.json 记 fallback=false(这是真的过门结论,不是兜底)。
已有结论(status.json 在)、没建账、预填过不了本地核对时不提交(退出码 2),插件照旧附提交块交给模型。
夹具 fixtures/v177/inspect_autorender/v17418_Ab4KG9B:台账与触发(render 之前,修正次数 0)。"""
import contextlib
import importlib.util
import io
import json
import pathlib
import shutil
import sys
import time

import pytest

from common.inspect import status as st, submit_block, workdir

ROOT = pathlib.Path(__file__).resolve().parents[1]
INSPECT = ROOT / "skills/gaussdb-inspect/scripts/inspect.py"
DIAGNOSE = ROOT / "skills/gaussdb-diagnose/scripts/diagnose.py"
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_autorender" / "v17418_Ab4KG9B"
INSTANCE = "10.0.0.9__coredb"
FINISH_KEYS = ("status", "finish_status", "graded", "needs_human", "findings", "body")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION", workdir.ENV_SESSION_ID):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cli(home, monkeypatch):
    """inspect.py 本体;转交诊断脚本的那一步改成在本进程里跑 diagnose.main(连库的两处换成桩)。"""
    mod = _load(INSPECT, "inspect_auto_render_cli")
    diag = _load(DIAGNOSE, "inspect_auto_render_diag")
    monkeypatch.setattr(diag.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(diag.ep_store, "instance_key_for", lambda _conn: INSTANCE)
    seen = []

    def forward(sub, argv, stdin_text=None):
        seen.append((sub, list(argv), stdin_text))
        out, err = io.StringIO(), io.StringIO()
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin_text or ""))
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = diag.main([sub, *argv])
        return code, out.getvalue(), err.getvalue()

    monkeypatch.setattr(mod, "_forward", forward)
    mod.seen = seen
    return mod


def _work(home, elapsed_s=260.0):
    """夹具 → 工作目录:会话与台账都从 elapsed_s 秒前开始(时限 300 秒,截止线 255 秒),去掉 finish 写的字段。"""
    state = json.loads((FIXTURE / "state.json").read_text(encoding="utf-8"))
    work = home / "work" / state["session"]["id"]
    work.mkdir(parents=True)
    started = time.time() - elapsed_s
    data = json.loads((FIXTURE / "ledger.json").read_text(encoding="utf-8"))
    data = {**data, "retry_count": 0, "started_at": started, "inspect": {**data["inspect"], "work": str(work)}}
    path = home / "evidence" / "ledger.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    state = {k: v for k, v in state.items() if k not in FINISH_KEYS}
    state = {**state, "phase": "started", "ledger": str(path),
             "session": {**state["session"], "created_ms": int(started * 1000)}}
    (work / workdir.STATE_FILE).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    shutil.copyfile(FIXTURE / "trigger.json", work / workdir.TRIGGER_FILE)
    return work, path, state


def test_render_after_cutoff_submits_the_prefilled_judgment(cli, home, capsys):
    """命令原样:submit --session <句柄> --work <目录> --render;过门、自动 finish,素材与状态注释在标准输出。"""
    work, path, state = _work(home)
    code = cli.main(["submit", "--session", state["handle"], "--work", str(work), "--render"])
    out = capsys.readouterr().out
    assert code == 0, out[-1500:]
    sub, argv, judgment = cli.seen[0]
    assert sub == "render" and argv[:4] == ["--session", state["handle"], "--ledger", str(path)]
    assert "--peer-reviewed" in argv and json.loads(judgment)["status"] == "issues_found"
    saved = st.read(work)
    assert saved is not None and saved.fallback is False and saved.status == "issues"
    assert "<!-- inspect-status " in out


def test_no_second_render_once_concluded(cli, home):
    """已有结论(status.json 在):不再替模型提交。"""
    work, _path, state = _work(home)
    assert cli.main(["submit", "--session", state["handle"], "--work", str(work), "--render"]) == 0
    cli.seen.clear()
    assert cli.main(["submit", "--session", state["handle"], "--work", str(work), "--render"]) == 2
    assert cli.seen == []


def test_prefill_that_fails_the_local_check_is_not_submitted(cli, home, monkeypatch):
    """照旧拦:预填判断过不了本地核对(证据门会退回)的不提交,留给模型按提交块改。"""
    work, _path, state = _work(home)
    monkeypatch.setattr(submit_block, "_gate_ok", lambda *_a, **_k: False)
    assert cli.main(["submit", "--session", state["handle"], "--work", str(work), "--render"]) == 2
    assert cli.seen == [] and st.read(work) is None


def test_plain_submit_still_only_prints_the_block(cli, home, capsys):
    work, _path, state = _work(home)
    assert cli.main(["submit", "--session", state["handle"], "--work", str(work)]) == 0
    assert "inspect.py render" in capsys.readouterr().out and cli.seen == [] and st.read(work) is None


def test_not_submitted_before_the_cutoff(cli, home):
    """照旧拦:截止线之前不替模型提交(模型还能取证,第一次提交照常返回同行复核清单)。"""
    work, _path, state = _work(home, elapsed_s=100.0)
    assert cli.main(["submit", "--session", state["handle"], "--work", str(work), "--render"]) == 2
    assert cli.seen == [] and st.read(work) is None
