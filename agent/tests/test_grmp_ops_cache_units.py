"""GrmpClient 跨进程白名单磁盘缓存与并发安全单测(WP2)。"""
from __future__ import annotations

import concurrent.futures
import json
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp import ops_cache  # noqa: E402
from common.grmp.client import GrmpClient, GrmpError  # noqa: E402

DATA_IP = "192.0.2.10"
BASE_URL = "http://grmp-cache-test.local:8769"


class _MockClient(GrmpClient):
    """不走真实网络,统计每次接口一与接口二调用次数的 GrmpClient 子类。"""

    def __init__(self, ops_provider, invoke_handler=None, *, data_ip=DATA_IP, target_db=""):
        super().__init__(
            base_url=BASE_URL, token="t", data_ip=data_ip, path_prefix="/p", target_db=target_db,
        )
        self._ops_provider = ops_provider
        self._invoke_handler = invoke_handler
        self.list_calls = 0
        self.invoke_calls = []

    def _post(self, path, payload):
        if not path.endswith("/invoke"):
            self.list_calls += 1
            return {"code": "0", "result": {"hasNextPage": False, "list": self._ops_provider()}}
        self.invoke_calls.append(payload)
        if self._invoke_handler is not None:
            return self._invoke_handler(payload)
        return {"status": "finished", "result": {"type": "array", "data": [{"ok": "1"}]}}


def test_cross_process_ops_cache_avoids_redundant_list_operations(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ops = [{"id": "101", "cmd_name": "health.overview", "param": []}]

    c1 = _MockClient(lambda: ops)
    assert c1.list_operations() == ops
    assert c1.list_calls == 1
    p = ops_cache.cache_path(BASE_URL, "", "/p/common-operations", DATA_IP)
    assert p.exists() and oct(p.stat().st_mode & 0o777) == "0o600"

    c2 = _MockClient(lambda: ops)
    assert c2.invoke("health.overview") == [{"ok": "1"}]
    assert c2.list_calls == 0, "新客户端命中跨进程磁盘缓存,省掉一次接口一往返"
    assert c2.invoke_calls[0]["id"] == "101"


def test_expired_ops_cache_refreshes_from_network(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ops = [{"id": "101", "cmd_name": "health.overview", "param": []}]
    c1 = _MockClient(lambda: ops)
    c1.list_operations()
    p = ops_cache.cache_path(BASE_URL, "", "/p/common-operations", DATA_IP)
    payload = json.loads(p.read_text(encoding="utf-8"))
    payload["ts"] = time.time() - (ops_cache.OPS_CACHE_TTL_SECONDS + 10)
    p.write_text(json.dumps(payload), encoding="utf-8")

    c2 = _MockClient(lambda: [{"id": "202", "cmd_name": "health.overview", "param": []}])
    c2.invoke("health.overview")
    assert c2.list_calls == 1 and c2.invoke_calls[0]["id"] == "202"


def test_missing_script_in_disk_cache_triggers_single_refresh(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    state = {"ops": [{"id": "101", "cmd_name": "health.overview", "param": []}]}
    _MockClient(lambda: state["ops"]).list_operations()

    state["ops"] = [
        {"id": "101", "cmd_name": "health.overview", "param": []},
        {"id": "102", "cmd_name": "env.fingerprint", "param": []},
    ]
    c2 = _MockClient(lambda: state["ops"])
    assert c2.invoke("env.fingerprint") == [{"ok": "1"}]
    assert c2.list_calls == 1 and c2.invoke_calls[0]["id"] == "102"


def test_stale_script_id_404_invalidates_disk_cache_and_retries_once(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    _MockClient(lambda: [{"id": "OLD-ID", "cmd_name": "health.overview", "param": []}]).list_operations()

    def handler(payload):
        if payload["id"] == "OLD-ID":
            raise GrmpError("调用中间件失败：HTTP 404 Not Found；中间件返回：脚本不存在")
        return {"status": "finished", "result": {"type": "array", "data": [{"id_used": payload["id"]}]}}

    c2 = _MockClient(lambda: [{"id": "NEW-ID", "cmd_name": "health.overview", "param": []}], handler)
    rows = c2.invoke("health.overview")
    assert rows == [{"id_used": "NEW-ID"}]
    assert c2.list_calls == 1
    assert [p["id"] for p in c2.invoke_calls] == ["OLD-ID", "NEW-ID"]


def test_invalidate_cache_clears_disk_file(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    c = _MockClient(lambda: [{"id": "1", "cmd_name": "health.overview", "param": []}])
    c.list_operations()
    p = ops_cache.cache_path(BASE_URL, "", "/p/common-operations", DATA_IP)
    assert p.exists()
    c.invalidate_cache()
    assert not p.exists()


def test_concurrent_id_map_fetches_operations_only_once(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))

    def slow_ops():
        time.sleep(0.05)
        return [{"id": "1", "cmd_name": "health.overview", "param": []}]

    c = _MockClient(slow_ops)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = [ex.submit(c.resolve_id, "health.overview") for _ in range(4)]
        assert [f.result() for f in futs] == ["1", "1", "1", "1"]
    assert c.list_calls == 1


def test_ops_cache_writes_nothing_when_state_dir_absent(tmp_path, monkeypatch):
    from common import config
    monkeypatch.delenv("GSDB_HOME", raising=False)
    monkeypatch.delenv("GDAA_HOME", raising=False)
    monkeypatch.setattr(config, "_DEFAULT_STATE_DIR", tmp_path / "absent")
    c = _MockClient(lambda: [{"id": "1", "cmd_name": "health.overview", "param": []}])
    c.list_operations()
    assert not (tmp_path / "absent").exists()
