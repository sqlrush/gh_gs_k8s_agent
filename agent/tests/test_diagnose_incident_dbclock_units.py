"""应急模式先留证(diagnose.py emergency → <state_dir>/incidents/)的时间按库钟点写(common/dbclock)。

机制:留证文件名与 captured_at 原先取容器本机钟,容器钟与库钟对不齐时,和库里会话、快照的时刻对不上。钉住:
  1. 这台实例的档案里有库钟偏移时,文件名时间戳 = 库钟点(dbclock.file_stamp),captured_at 写成
     「YYYY-MM-DD HH:MM:SS（数据库时间）」(dbclock.now_text);
  2. 按本次诊断的实例键取偏移,不借用别的实例的档案;档案里没有偏移时退回本机时间并标「本机时间」。
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import pathlib
import sys
from typing import Any, Dict, List, Optional

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import dbclock  # noqa: E402
from common.env_profile import schema, store  # noqa: E402

KEY = "inst1__appdb"
UTC = dt.datetime(2026, 3, 1, 15, 30, 0)          # 库钟偏移 +9h45m → 库钟点 03-02 01:15:00


class _FakeRunner:
    def __init__(self, responses: Dict[str, List[Dict[str, Any]]]):
        self._responses = responses
        self.conn = None

    def run(self, name: str, params: Optional[Dict[str, Any]] = None, **_kw: Any):
        return list(self._responses.get(name, []))


def _load_diagnose(tmp_path, monkeypatch, offset_min):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.setattr(dbclock, "utc_now", lambda: UTC)
    if offset_min is not None:
        clock = schema.DbClock(offset_min=offset_min, measured_utc="2026-03-01T15:00:00Z")
        assert store.save_profile(schema.EnvProfile(instance_key=KEY, db_clock=clock)) is not None
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_incident_dbclock", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    runner = _FakeRunner({"emergency.snapshot_capture": [{"pid": 71, "sessionid": 82, "state": "active"}]})
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (runner, KEY, None))
    return mod


def _incident(tmp_path):
    files = list((tmp_path / "incidents").glob("*.json"))
    assert len(files) == 1
    return files[0].name, json.loads(files[0].read_text(encoding="utf-8"))


def test_incident_stamp_and_captured_at_follow_db_clock(tmp_path, monkeypatch, capsys):
    cli = _load_diagnose(tmp_path, monkeypatch, offset_min=9 * 60 + 45)
    assert cli.main(["emergency"]) == 0
    capsys.readouterr()
    name, payload = _incident(tmp_path)
    assert name.startswith("20260302-011500-")
    assert payload["captured_at"] == "2026-03-02 01:15:00（数据库时间）"
    assert payload["instance_key"] == KEY


def test_incident_without_offset_says_local_time(tmp_path, monkeypatch, capsys):
    cli = _load_diagnose(tmp_path, monkeypatch, offset_min=None)
    assert cli.main(["emergency"]) == 0
    capsys.readouterr()
    name, payload = _incident(tmp_path)
    assert payload["captured_at"].endswith("（本机时间）")
    stamp = dt.datetime.strptime(name[:15], "%Y%m%d-%H%M%S")
    assert abs((stamp - dt.datetime.now()).total_seconds()) < 60


def test_incident_uses_the_diagnosed_instance_not_another_profile(tmp_path, monkeypatch, capsys):
    cli = _load_diagnose(tmp_path, monkeypatch, offset_min=None)
    other = schema.EnvProfile(instance_key="other__db", db_clock=schema.DbClock(585, "2026-03-01T15:00:00Z"))
    assert store.save_profile(other) is not None
    assert cli.main(["emergency"]) == 0
    capsys.readouterr()
    assert _incident(tmp_path)[1]["captured_at"].endswith("（本机时间）")
