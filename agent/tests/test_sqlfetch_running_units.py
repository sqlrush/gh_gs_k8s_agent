"""gaussdb-sqlfetch 按 sql_id 查一条还在执行的语句(v1.6.1 r2,评测试跑发现)。

语句级统计在执行结束时才计入 statement_history / statement,执行中的语句按 id 一定查不到。原来只列「重启 / 老化 /
统计没开」,模型据此以为实例没开语句跟踪。现在先在活动会话里按 unique_sql_id 找:找到就直说正在执行(pid、开始时间),
给出 explain --pid 与 memanalyze,附活动会话里的文本,退出码 0、打到标准输出;找不到才列原因,「语句跟踪没开」只作有条件的原因。
数据都是自造的通用例子。
"""
import importlib.util
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import sqlnotfound  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402

_PATH = _ROOT / "skills" / "gaussdb-sqlfetch" / "scripts" / "sqlfetch.py"


def _load():
    sys.path.insert(0, str(_PATH.parent))
    spec = importlib.util.spec_from_file_location("sqlfetch_skill_running", _PATH)
    if spec.name in sys.modules:
        return sys.modules[spec.name]
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _Runner:
    def __init__(self, active=None, active_error=False):
        self.active, self.active_error, self.calls = active, active_error, []

    def run(self, script, values=None):
        self.calls.append(script)
        if script in ("sqlfetch.from_history", "sqlfetch.from_statement"):
            return []
        if script == "explain.active_pid":
            if self.active_error:
                raise QueryError("script explain.active_pid not registered")
            return self.active or []
        raise QueryError("script %s not registered" % script)


_ACTIVE = [{"pid": "5150", "query": "SELECT a.k, count(*) FROM s.big a JOIN s.other b ON a.k = b.k GROUP BY a.k",
            "query_start": "2026-01-02 03:04:05"}]


def test_a_running_statement_names_its_pid_next_steps_and_text(monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    mod = _load()
    with pytest.raises(sqlnotfound.StatementRunning) as ei:
        mod.sql_fetch(_Runner(_ACTIVE), "123")
    msg = str(ei.value)
    assert str(ei.value.pid) == "5150" and isinstance(ei.value, ValueError)
    assert "正在执行(pid=5150,开始于 2026-01-02 03:04:05)" in msg and "不是统计没开" in msg
    assert "explain.py --pid 5150" in msg and "gaussdb-memanalyze" in msg
    assert "JOIN s.other b ON a.k = b.k" in msg and "enable_stmt_track" not in msg


def test_a_truncated_activity_text_is_flagged():
    mod = _load()
    sess = type("S", (), {"pid": 7, "query": "SELECT a FROM s.t WHERE a IN (", "query_start": ""})()
    msg = mod._running_message("9", sess)
    assert "不完整" in msg and "track_activity_query_size" in msg and "pid=7)" in msg


def test_main_exits_zero_on_stdout_when_running(monkeypatch, capsys):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    mod = _load()
    monkeypatch.setattr(mod.access, "for_conn", lambda *a, **k: _Runner(_ACTIVE))
    assert mod.main(["123"]) == 0
    cap = capsys.readouterr()
    assert "正在执行(pid=5150" in cap.out and cap.err == ""
    monkeypatch.setattr(mod.access, "for_conn", lambda *a, **k: _Runner(_ACTIVE))
    assert mod.main(["123", "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["status"] == "running" and str(d["pid"]) == "5150"


def test_not_running_lists_causes_and_tracking_is_conditional(monkeypatch, capsys):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    mod = _load()
    with pytest.raises(sqlnotfound.SqlNotFound) as ei:
        mod.sql_fetch(_Runner([]), "123")                          # 查过了,确实不在执行
    msg = str(ei.value)
    assert not isinstance(ei.value, sqlnotfound.StatementRunning)
    assert "按可能性排序" in msg and "语句还在执行" not in msg
    assert "只有别的语句也都查不到时才是这个原因" in msg
    monkeypatch.setattr(mod.access, "for_conn", lambda *a, **k: _Runner([]))
    assert mod.main(["123"]) == 1 and "都查不到" in capsys.readouterr().err


def test_when_the_activity_lookup_fails_still_running_is_a_listed_cause(monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    mod = _load()
    with pytest.raises(sqlnotfound.SqlNotFound) as ei:
        mod.sql_fetch(_Runner(active_error=True), "123")
    assert "语句还在执行" in str(ei.value) and "explain.py --pid" in str(ei.value)
