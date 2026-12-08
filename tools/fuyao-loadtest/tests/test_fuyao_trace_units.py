"""tools/fuyao-loadtest/fuyao_trace.py:逐台分步计时的单测(不连集群)。

分步与汇总是纯函数;沙箱里跑的只读脚本在本机按临时目录跑一遍;envd / opencode / 平台取地址各对一个本机替身。
"""
import base64
import importlib.util
import json
import os
import pathlib
import struct
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, str(HERE / file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tr = _load("fuyao_trace", "fuyao_trace.py")

FULL = {"req": 0.0, "seen": 1.0, "running": 1.5, "envd": 3.0, "token": 33.0, "loaded": 34.0, "kb": 36.0,
        "agent": 36.5, "oc": 40.0, "ready": 40.5}


# -- 分步 ---------------------------------------------------------------------------------------------

def test_full_points_give_the_nine_steps_in_order():
    steps = tr.chain(FULL)
    assert [k for k, _ in steps] == [k for k, _, _, _ in tr.STEPS]
    assert dict(steps)["launch"] == 30.0 and dict(steps)["kb"] == 2.0
    assert sum(v for _, v in steps) == pytest.approx(40.5)


def test_missing_points_are_bridged_and_named_together():
    pts = dict(FULL, token=None, loaded=None, kb=None)          # 没能进沙箱取时间
    steps = dict(tr.chain(pts))
    assert steps["launch+state+kb+units"] == 33.5
    assert tr.step_label("launch+state+kb+units") == "网关发起启动 + 申请独占 + 载入本人状态 + 拉取知识库 + 拉起服务"


def test_a_point_sampled_earlier_than_its_predecessor_counts_as_zero_not_negative():
    pts = dict(FULL, running=3.2, envd=3.0)                     # 平台每秒采一次,Running 记晚了
    steps = dict(tr.chain(pts))
    assert steps["boot"] == 0.0 and steps["launch"] == pytest.approx(29.8)
    assert sum(steps.values()) == pytest.approx(40.5)


def test_the_request_that_created_the_sandbox_is_the_last_one_before_it_appeared():
    rec = {"starts": [0.0, 110.0, 150.0], "enter_at_s": 0.0}  # 第一次连接被重置,第二次才到网关
    assert tr.request_at(rec, seen=111.2, poll_s=1.0) == 110.0
    assert tr.request_at(rec, seen=0.4, poll_s=1.0) == 0.0
    assert tr.request_at({"enter_at_s": 2.0}, seen=5.0, poll_s=1.0) == 2.0


# -- 沙箱里的时间戳换算 ----------------------------------------------------------------------------------

def test_vm_times_are_mapped_to_the_loadtest_clock():
    go_wall, mid = 1000.0, 1100.0
    vm = {"wall": 1102.0, "mono": 500.0, "agent_mono": 450.0,      # 沙箱墙上时钟快 2 秒
          "token": 1042.0, "loaded": 1043.0, "kb": 1046.0, "agent_env": 1051.5}
    pts, note = tr.vm_points(vm, mid, go_wall)
    assert note == ""
    assert pts["agent"] == pytest.approx(50.0)                   # 1100 - (500 - 450) - 1000
    assert (pts["token"], pts["loaded"], pts["kb"]) == (40.0, 41.0, 44.0)
    assert "agent_env" not in pts


def test_a_clock_step_inside_the_sandbox_drops_the_file_times():
    vm = {"wall": 1100.0, "mono": 500.0, "agent_mono": 450.0, "token": 1010.0, "loaded": 1011.0, "kb": 1012.0,
          "agent_env": 1013.0}                                   # 文件时间比单调时钟推出的早 37 秒:校过时
    pts, note = tr.vm_points(vm, 1100.0, 1000.0)
    assert set(pts) == {"agent"} and "校正" in note


def test_the_in_sandbox_script_reads_only_timestamps(tmp_path):
    for rel in ("run/gsdb/sandbox-token", "data/me/.state-loaded", "var/lib/gsdb/kb-state.json"):
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("secret-content")
    env = dict(os.environ, GSDB_TRACE_ROOT=str(tmp_path), PATH="/nonexistent")   # 没有 systemctl
    out = subprocess.run([sys.executable, "-c", tr.VM_SCRIPT], stdout=subprocess.PIPE, env=env,
                         universal_newlines=True, check=True).stdout
    doc = json.loads(out)
    assert doc["token"] > 0 and doc["loaded"] > 0 and doc["kb"] > 0
    assert doc["agent_env"] is None and doc["agent_mono"] is None
    assert "secret-content" not in out


# -- 汇总 ---------------------------------------------------------------------------------------------

def _rows(n, launch):
    rows = []
    for i in range(n):
        pts = dict(FULL, seen=1.0 + i * 0.01, token=FULL["envd"] + launch(i))
        shift = pts["token"] - FULL["token"]
        pts.update({k: FULL[k] + shift for k in ("loaded", "kb", "agent", "oc", "ready")})
        rows.append({"points": pts, "steps": tr.chain(pts)})
    return rows


def test_summary_names_the_slowest_step_and_explains_the_relaunch_gap():
    s = tr.summarize_steps(_rows(10, lambda i: 30.0))
    assert s["slowest"] == "launch" and s["sandboxes"] == 10
    launch = next(x for x in s["steps"] if x["key"] == "launch")
    assert launch["p50"] == 30.0 and launch["share"] == 74
    assert any("RELAUNCH_GAP_S=30" in n and "10 台" in n for n in s["notes"])


def test_summary_spots_a_queue_when_later_sandboxes_wait_longer():
    s = tr.summarize_steps(_rows(20, lambda i: 1.0 + i * 3.0))
    assert s["slowest"] == "launch"
    assert any("共享的资源在排队" in n for n in s["notes"])


def test_print_steps_marks_the_slowest(capsys):
    tr.print_steps(tr.summarize_steps(_rows(5, lambda i: 30.0)))
    out = capsys.readouterr().out
    assert "4. 网关发起启动" in out and "← 最慢" in out and "最慢的一步:网关发起启动" in out


# -- envd / opencode / 平台取地址:本机替身 -----------------------------------------------------------------

def _envelope(flags, doc):
    data = json.dumps(doc).encode()
    return struct.pack(">BI", flags, len(data)) + data


@pytest.fixture()
def vm():
    seen = {}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reply(self, code, body=b""):
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/v1/sandboxes/sbx-1/endpoints/49983"):
                seen["key"] = self.headers.get(tr.DEFAULT_KEY_HEADER)
                return self._reply(200, json.dumps({"endpoint": "10.244.3.7:49983"}).encode())
            self._reply({"/health": 200, "/": 401}.get(self.path, 404))

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            flags, size = struct.unpack(">BI", self.rfile.read(5))
            seen["proc"] = json.loads(self.rfile.read(size))["process"]
            seen["auth"] = self.headers.get("Authorization")
            assert n == 5 + size
            out = base64.b64encode(b'{"ok": 1}\n').decode()
            self._reply(200, _envelope(0, {"event": {"data": {"stdout": out}}}) +
                        _envelope(0, {"event": {"end": {"exitCode": 0}}}) + _envelope(2, {}))

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], seen
    srv.shutdown()
    srv.server_close()


def test_envd_and_opencode_probes(vm):
    port, _ = vm
    assert tr.envd_up("127.0.0.1", port) and tr.opencode_up("127.0.0.1", port)
    assert not tr.envd_up("127.0.0.1", 1) and not tr.opencode_up("127.0.0.1", 1)


def test_envd_exec_runs_as_root_and_returns_stdout(vm):
    port, seen = vm
    code, out = tr.envd_exec("127.0.0.1", ["python3", "-c", "print(1)"], port=port)
    assert (code, out) == (0, '{"ok": 1}\n')
    assert seen["proc"]["cmd"] == "python3" and seen["proc"]["args"] == ["-c", "print(1)"]
    assert base64.b64decode(seen["auth"].split()[1]) == b"root:"


def test_platform_address_uses_the_same_endpoint_api_as_the_gateway(vm):
    port, seen = vm
    p = tr.Platform.from_env({tr.ENV_API: "http://127.0.0.1:%d" % port, tr.ENV_KEY: "k-123"})
    assert p.address("sbx-1") == "10.244.3.7" and seen["key"] == "k-123"
    assert tr.Platform.from_env({}) is None
    with pytest.raises(ValueError):
        tr.Platform.from_env({tr.ENV_API: "opensandbox:80"})


def test_tracer_records_platform_states_and_probe_times(vm):
    port, _ = vm
    feed = [[{"sandbox": "sbx-1", "user_id": "lt-001", "state": "Pending"}],
            [{"sandbox": "sbx-1", "user_id": "lt-001", "state": "Running"}]]
    p = tr.Platform("http://127.0.0.1:%d" % port)
    t = tr.Tracer(lambda: feed.pop(0) if len(feed) > 1 else feed[0], p, poll_s=0.05, do_exec=False,
                  envd_port=port, oc_port=port)
    p.address = lambda sid: "127.0.0.1"
    import time
    t.start(time.monotonic())
    deadline = time.monotonic() + 5
    while t.live_counts()["opencode通"] < 1 and time.monotonic() < deadline:
        time.sleep(0.05)
    t.stop(grace_s=0.1)
    rows = t.rows([{"user": "lt-001", "starts": [0.0], "enter_at_s": 0.0, "ready_at_s": 1.0}])
    pts = rows[0]["points"]
    assert pts["seen"] is not None and pts["running"] >= pts["seen"]
    assert pts["envd"] is not None and pts["oc"] >= pts["envd"]
