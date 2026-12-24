"""一份完整报告、一个短结果。离线覆盖归档、取回、重试和事件过滤。"""
import io
import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
for base in ("agent", "docker"):
    sys.path.insert(0, str(ROOT / base))

import inspect_archiver as arc
import inspectgw as gw
from common.inspect import naming, status as schema
from inspectlib import assemble, brief, publish


SID, NOW = "ses_test_demo01", 1776625599000
FOLDER = naming.folder_path("demo", "", NOW, SID)


def value(**changes):
    opts = dict(folder=FOLDER, status="issues", top_severity="P2", unchecked=["api.tpops.monitor.metrics"])
    return schema.InspectStatus(**{**opts, **changes})


@pytest.mark.parametrize("change,expected", [
    ({"status": "healthy", "top_severity": "none", "unchecked": []}, "未发现"),
    ({"status": "healthy", "top_severity": "none"}, "已检查范围"),
    ({"status": "busy"}, "繁忙"), ({"status": "rejected"}, "实例标识"),
    ({"status": "failed", "fallback": True}, "超时"),
    ({"alert_verdict": "recovered"}, "已恢复"), ({"alert_verdict": "not_reproduced"}, "未复现"),
    ({"alert_verdict": "metric_mismatch"}, "口径不一致"),
    ({"top_severity": "P1"}, "P1｜"), ({}, "批量写入"),
])
def test_states(change, expected):
    st = value(**change)
    detail = "## 现状\n工具专用标志\nCPU 高频写入，缺少主机曲线。超时"
    raw = brief.render(detail + "\n" + brief.RULE + "\n" + st.comment(), st.to_dict(), {})
    before, after = raw.split("\n" + brief.RULE + "\n")
    assert before == detail + "\n" and expected in after and "工具专用标志" not in after
    assert brief.checked(after) == st.to_dict()
    assert raw.count(brief.MARK) == 1


def test_p0_highest_with_peers_and_long_status():
    st = value(top_severity="P0", alert_verdict="confirmed", unchecked=[str(i) for i in range(75)])
    detail = {"graded": [{"title": "低风险", "level": "P2"}, {"title": "次要", "level": "P0"},
                         {"title": "同步备故障导致 COMMIT 等待", "level": "P0", "basis": "正在发生"}]}
    text = brief.render("待核", st.to_dict(), detail).split(brief.RULE + "\n")[1]
    assert "P0｜" in text and "写入提交受阻" in text and "另有1项" in text
    assert len(brief.checked(text)["unchecked"]) == 75
    for bad in (text + "\n", "泄漏\n" + text, " \n" + st.comment(), text.replace('"fallback"', '"other"')):
        with pytest.raises(ValueError):
            brief.checked(bad)


def test_pending_then_publish_and_verify(tmp_path):
    a = arc.Archiver(arc.Settings("", "", tmp_path / "nas", tmp_path, tmp_path / "pending", tmp_path / "state",
                                  "", "agent-v1.7.6"), None)
    item = assemble.compose(session={"id": SID, "time": {"created": NOW}}, messages=[],
                            body="内部记录\n" + value().comment(), workdir=tmp_path, finished_ms=NOW + 9000,
                            image="test", model="", fallback=False)
    assert a.result(SID)[0] == 202 and a.result("../../")[0] == 404
    a._mark(SID, item.folder)
    assert a.result(SID)[0] == 503
    publish.publish(a.s.nas, item.folder, publish.archive_writer(item))
    code, result = a.result(SID)
    assert code == 200 and "内部记录" not in result["text"]
    assert item.files["report.md"].endswith(result["text"].encode())
    assert a.result(SID) == (code, result)
    a._mark("ses_other", item.folder)
    assert a.result("ses_other")[0] == 503
    (a.s.nas / item.folder / "report.md").write_text("被改写")
    assert a.result(SID)[0] == 503
    (tmp_path / "status.json").write_text("{}")
    fail = assemble.compose(session={"id": SID, "time": {"created": NOW}}, messages=[],
                            body="坏状态\n" + value().comment(), workdir=tmp_path, finished_ms=NOW + 9000,
                            image="test", model="", fallback=False)
    assert fail.report["fallback"] and fail.report["status"] == "failed"


def test_gateway_idle_waits_for_published_suffix(monkeypatch):
    gateway = gw.Gateway(gw.settings_from({}))
    gateway.remember(SID, True)
    text = brief.render("内部记录", value().to_dict(), {}).split(brief.RULE + "\n")[1]
    seq = iter([(202, {}), (200, dict(text=text, created=1, completed=2)), (200, {"text": "内部记录"})])
    monkeypatch.setattr(gateway.archiver, "request", lambda *a, **kw: next(seq))
    frames = [{"type": kind, "properties": {"sessionID": SID, "delta": "内部记录"}}
              for kind in ("message.part.delta", "session.error", "session.idle", "server.heartbeat")]
    data = "".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
    out = io.BytesIO()
    gw.relay_events(io.BytesIO(data.encode()), out, gateway)
    assert list(gw.ocapi.iter_sse(io.BytesIO(out.getvalue()))) == [
        {"type": "server.heartbeat", "properties": {}},
        {"type": "session.idle", "properties": {"sessionID": SID}}]
    assert gateway.result(SID)[0] == 503


def test_http_contract_without_listener(monkeypatch, tmp_path):
    gateway = gw.Gateway(gw.settings_from({"OPENCODE_SERVER_PASSWORD": "test-only"}))
    server = gw.make_handler(gateway)
    recorder = arc.Archiver(arc.Settings("", "", tmp_path / "nas", tmp_path, tmp_path / "pending", tmp_path / "state",
                                         "", "agent-v1.7.6"), None)
    calls = []

    def upstream(method, path, payload=None, timeout=None, **kw):
        calls.append((method, path))
        if path.endswith("/prompt_async"):
            return 204, None
        if method == "DELETE":
            return 200, True
        if path.endswith("/message"):
            return 200, []
        return 200, {"id": SID, "agent": "inspector", "time": {"created": NOW},
                     "summary": "内部记录", "title": "内部记录", "permission": ["内部记录"]}

    def result(method, path, payload=None, **kw):
        if method == "POST":
            return 200, {"ok": True}
        return recorder.result(SID)

    monkeypatch.setattr(gateway.client, "request", upstream)
    monkeypatch.setattr(gateway.archiver, "request", result)

    class MemoryRequest:
        def __init__(self, raw):
            self.data = io.BytesIO(raw)
            self.out = io.BytesIO()

        def makefile(self, *args):
            return self.data

        def sendall(self, chunk):
            self.out.write(chunk)

    def request(method, path, payload=None):
        data = json.dumps(payload).encode() if payload else b""
        auth = gw.ocapi.basic_auth(gateway.s.password)
        raw = (f"{method} {path} HTTP/1.1\r\nHost: demo\r\nAuthorization: {auth}\r\n"
               f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n").encode() + data
        mem = MemoryRequest(raw)
        server(mem, ("local", 0), None)
        header, body = mem.out.getvalue().split(b"\r\n\r\n", 1)
        assert "内部记录" not in body.decode()
        return int(header.split()[1]), json.loads(body) if body else None

    path = "/session/" + SID
    text = {"parts": [{"type": "text", "text": "内部记录"}]}
    assert request("POST", "/session", {"title": "内部记录"})[1]["id"] == SID
    assert request("GET", path)[1]["agent"] == "inspector"
    assert request("POST", path + "/prompt_async", text) == (204, None)
    assert request("GET", path + "/message") == (200, [])
    monkeypatch.setattr(gw, "SYNC_PROMPT_TIMEOUT_S", 0)
    assert request("POST", path + "/message", text)[0] == 503
    recorder._mark(SID, FOLDER)
    assert request("GET", path + "/message")[0] == 503
    item = assemble.compose(session={"id": SID, "time": {"created": NOW}}, messages=[],
                            body="内部记录\n" + value().comment(), workdir=tmp_path, finished_ms=NOW + 9000,
                            image="test", model="", fallback=False)
    publish.publish(recorder.s.nas, item.folder, publish.archive_writer(item))
    status, msg = request("POST", path + "/message", text)
    assert status == 200 and len(msg["parts"]) == 1
    assert calls.count(("POST", path + "/prompt_async")) == 1
    assert request("GET", path + "/message") == (200, [msg])
    assert request("GET", path + "/message?before=msg_1") == (200, [])
    assert request("GET", path + "/message?limit=0") == (200, [])
    assert request("DELETE", path) == (200, True)
