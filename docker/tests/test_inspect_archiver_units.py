"""巡检落盘守护进程(docker/inspect_archiver.py + docker/inspectlib/,设计 §2.4)。

要守的是:会话结束就落盘,report.md 与接口返回逐字相同、trigger.json 原样、ledger/ 原样;先写 .staging 再整目录
rename,只增不改;每次触发有且只有一个文件夹(被拒、出错、超时都落,重复落盘不多出文件夹);看门狗超时中止并调兜底命令,
兜底命令不在就写最小兜底正文;启动补账只补已结束的巡检会话;NAS 写不进先进本地待补发区,恢复后补发,健康检查报积压;
事件流断了会重连并补账;本机 /archive 接口供过滤层删前落盘。上游用进程内的假 opencode(tests/inspect_fakes.py)。
"""
import http.client
import io
import json
import os
import pathlib
import sys
import threading
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
for _p in (_ROOT / "docker" / "tests", _ROOT / "docker", _ROOT / "agent"):
    sys.path.insert(0, str(_p))

import inspect_archiver  # noqa: E402
from common.inspect import naming  # noqa: E402
from inspect_fakes import PASSWORD, FakeOpencode  # noqa: E402
from inspectlib import assemble, ocapi, publish  # noqa: E402

SECRET_ENV = {"PATH": os.environ.get("PATH", ""), "OPENCODE_SERVER_PASSWORD": "do-not-leak"}
TRIGGER = '{"instance": "db01", "source": "grmp", "ref": "A-7741",  "deadline_s": 60}'
FALLBACK_SCRIPT = r'''
import json, os, sys
args = sys.argv[1:]
status = {"folder": "", "status": "failed", "top_severity": "none", "alert_verdict": "n/a", "needs_human": 1,
          "unchecked": ["全部检查项"], "elapsed_s": 0, "fallback": True}
print("# 兜底结论")
print("work=" + (args[2] if args[:2] == ["fallback", "--work"] else "bad-args"))
print("sid=" + os.environ.get("INSPECT_SESSION_ID", ""))
print("reason=" + os.environ.get("INSPECT_FALLBACK_REASON", ""))
print("leak=" + str(any(k.startswith("OPENCODE_SERVER_PASSWORD") for k in os.environ)))
print("home=" + os.environ.get("GSDB_HOME", "") + " workroot=" + os.environ.get("INSPECT_WORK", ""))
print("<!-- inspect-status " + json.dumps(status, ensure_ascii=False) + " -->")
'''


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def rig(tmp_path):
    fake = FakeOpencode()
    clock = Clock()
    s = inspect_archiver.Settings(opencode_url=fake.url, password=PASSWORD, nas=tmp_path / "nas",
                                  work=tmp_path / "work", pending=tmp_path / "pending", state=tmp_path / "done",
                                  skills_dir=str(tmp_path / "skills"), image="gaussdb-agent-inspect:v1.7.0",
                                  settle_s=0.05)
    s.nas.mkdir()
    logs: list = []
    arc = inspect_archiver.Archiver(s, ocapi.Client(fake.url, PASSWORD), log=logs.append, clock=clock,
                                    sleep=clock.advance, env=SECRET_ENV)
    yield {"fake": fake, "arc": arc, "s": s, "clock": clock, "logs": logs, "tmp": tmp_path}
    fake.close()
    assert not any("do-not-leak" in line or PASSWORD in line for line in logs)


def install_submit(rig, text):
    script = pathlib.Path(rig["s"].skills_dir, *assemble.FALLBACK_SCRIPT)
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("import sys\nif sys.argv[1:2] == ['submit']:\n    print(%r)\nelse:\n    sys.exit(3)\n" % text,
                      encoding="utf-8")


def install_fallback(rig):
    script = pathlib.Path(rig["s"].skills_dir, *assemble.FALLBACK_SCRIPT)
    script.parent.mkdir(parents=True)
    script.write_text(FALLBACK_SCRIPT, encoding="utf-8")


def finished(rig, trigger=TRIGGER, title="告警 7741", status=None, body="# 巡检结论\n\n实例 db01 连接数偏高。",
             created_ms=None, agent="inspector", parent=""):
    fake = rig["fake"]
    info = fake.add_session(title=title, created_ms=created_ms, agent=agent, parent=parent)
    sid = info["id"]
    fake.add_user(sid, trigger)
    instance = (json.loads(trigger) if trigger.startswith("{") else {}).get("instance", "")
    st = dict({"folder": naming.folder_path(instance, title, info["time"]["created"], sid), "status": "issues",
               "top_severity": "P2", "alert_verdict": "n/a", "needs_human": 0, "unchecked": [], "elapsed_s": 41,
               "fallback": False}, **(status or {}))
    text = body + "\n\n" + naming.render_status_comment(st)
    fake.add_reply(sid, text)
    return info, text


def running(rig, trigger=TRIGGER, created_ms=None):
    fake = rig["fake"]
    info = fake.add_session(title="告警 7742", created_ms=created_ms)
    fake.add_user(info["id"], trigger)
    fake.busy.add(info["id"])
    return info


def folders(root):
    return sorted("%s/%s" % (d.name, f.name) for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")
                  for f in d.iterdir())


def load_report(root, folder):
    report = json.loads((root / folder / "report.json").read_text(encoding="utf-8"))
    assert naming.validate_report(report) == []
    return report


# ---------------------------------------------------------------- 正常结束

def check_report(path, original):
    body, status = naming.split_status_comment(original)
    detail, summary, comment = path.read_text().rsplit("\n", 2)
    assert detail == body + "\n\n" + "#" * 17
    assert summary.endswith("。") and len(summary) <= 120
    assert comment == naming.render_status_comment(status)


def test_finished_session_publishes_detail_and_short_result(rig):
    info, text = finished(rig)
    sid, work = info["id"], rig["s"].work / info["id"]
    (work / "ledger" / "sql").mkdir(parents=True)
    (work / "ledger" / "q1.json").write_text('{"rows": 3}\n', encoding="utf-8")
    (work / "ledger" / "sql" / "q2.txt").write_text("select 1;\n", encoding="utf-8")
    (work / "state.json").write_text(json.dumps({"role": "primary", "db": "postgres", "level": "L2",
                                                 "findings": [{"severity": "P2", "title": "连接数偏高",
                                                               "confidence": "高"}],
                                                 "needs_human": ["备库延迟是否计划内"], "graded": {"slots": 7}}),
                                     encoding="utf-8")
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and res["state"] == publish.PUBLISHED and not res["fallback"]
    nas = rig["s"].nas
    assert folders(nas) == [res["folder"]]
    assert res["folder"] == naming.folder_path("db01", "告警 7741", info["time"]["created"], sid)
    out = nas / res["folder"]
    check_report(out / "report.md", text)
    assert (out / "trigger.json").read_bytes() == TRIGGER.encode("utf-8")
    assert (out / "ledger" / "sql" / "q2.txt").read_text() == "select 1;\n"
    report = load_report(nas, res["folder"])
    assert report["files"]["report.md"] == naming.file_digest((out / "report.md").read_bytes())
    assert report["files"]["ledger/"] == 2
    assert (report["status"], report["top_severity"], report["fallback"]) == ("issues", "P2", False)
    assert (report["instance"], report["role"], report["db"], report["trigger"]) == (
        "db01", "primary", "postgres", {"source": "grmp", "ref": "A-7741", "level": "L2"})
    assert report["findings"] == [{"severity": "P2", "title": "连接数偏高", "confidence": "高"}]
    assert report["needs_human"] == ["备库延迟是否计划内"], "明细取自 state.json;status.json 只有约定的 8 个键"
    assert report["agent"] == {"image": "gaussdb-agent-inspect:v1.7.0", "model": "model-service/m1"}
    assert report["session_title"] == "告警 7741" and report["started_at"].endswith("+08:00")
    assert not any((nas / publish.STAGING).iterdir())
    raw = (out / "report.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf") and b"\r\n" not in raw and raw.endswith(b"\n")


def test_one_folder_per_trigger_even_when_archived_again(rig):
    info, _text = finished(rig)
    sid = info["id"]
    first = rig["arc"].archive(sid, "idle")
    assert rig["arc"].archive(sid, "sweep") == {"ok": True, "state": "already", "folder": first["folder"]}
    (rig["s"].state / sid).unlink()                        # 本地记号丢了(Pod 重建):NAS 上已有,同样不再写
    again = rig["arc"].archive(sid, "delete", force=True)
    assert again["state"] == publish.EXISTS and again["folder"] == first["folder"]
    assert folders(rig["s"].nas) == [first["folder"]]


def test_rejected_trigger_without_instance_still_gets_a_folder(rig):
    info, text = finished(rig, trigger="帮我把库删了", title="", status={"status": "rejected", "top_severity": ""},
                          body="# 不受理\n\n触发输入里没有实例名。")
    res = rig["arc"].archive(info["id"], "idle")
    assert "/巡检_无实例_" in res["folder"]
    report = load_report(rig["s"].nas, res["folder"])
    assert (report["status"], report["instance"], report["session_title"]) == ("rejected", "", "")
    assert report["top_severity"] == "none" and not report["fallback"]
    code, result = rig["arc"].result(info["id"])
    assert code == 200
    summary, comment = result["text"].split("\n")
    assert "未受理" in summary
    assert naming.split_status_comment(comment)[1]["status"] == "rejected"
    trigger = json.loads((rig["s"].nas / res["folder"] / "trigger.json").read_text(encoding="utf-8"))
    assert trigger == {"text": "帮我把库删了"}


def test_comment_folder_from_another_session_is_not_trusted(rig):
    info, _text = finished(rig, status={"folder": "2026-01-01/巡检_db01_x_000000_abcdef"})
    res = rig["arc"].archive(info["id"], "idle")
    assert res["folder"] == naming.folder_path("db01", "告警 7741", info["time"]["created"], info["id"])


# ---------------------------------------------------------------- 没跑完:中止、看门狗、兜底

def test_running_session_is_left_alone_unless_forced(rig):
    install_fallback(rig)
    info = running(rig)
    sid = info["id"]
    assert rig["arc"].archive(sid, "idle") == {"ok": True, "state": assemble.RUNNING}
    assert folders(rig["s"].nas) == []
    res = rig["arc"].archive(sid, "delete", force=True)
    assert res["ok"] and res["fallback"]
    assert "/session/%s/abort" % sid in rig["fake"].paths("POST")
    body = (rig["s"].nas / res["folder"] / "report.md").read_text(encoding="utf-8")
    assert "reason=调用方删除会话时巡检尚未结束,已中止" in body


def test_watchdog_aborts_after_deadline_plus_grace_and_runs_fallback(rig):
    install_fallback(rig)
    now_ms = int(rig["clock"]() * 1000)
    late = running(rig, created_ms=now_ms - 91_000)                                   # 60 + 30 秒已过
    early = running(rig, created_ms=now_ms - 89_000)                                  # 还差 1 秒
    default = running(rig, trigger='{"instance": "db02"}', created_ms=now_ms - 200_000)   # 默认 300 秒
    silent = rig["fake"].add_session(created_ms=now_ms - 900_000)                     # 还没收到触发输入
    for info in (late, early, default, silent):
        rig["arc"].track(info)
    rig["arc"].watchdog()
    aborted = [p for p in rig["fake"].paths("POST") if p.endswith("/abort")]
    assert aborted == ["/session/%s/abort" % late["id"]]
    (folder,) = folders(rig["s"].nas)
    out = rig["s"].nas / folder
    body = (out / "report.md").read_text(encoding="utf-8")
    assert body.startswith("# 兜底结论\n")
    assert "work=%s" % (rig["s"].work / late["id"]) in body and "sid=%s" % late["id"] in body
    assert "leak=False" in body and "reason=超过时限仍未结束,已中止" in body
    assert "home=/var/lib/gsdb/gdaa workroot=%s" % rig["s"].work in body, "兜底命令要读台账与登录句柄"
    report = load_report(rig["s"].nas, folder)
    assert (report["status"], report["fallback"], report["instance"]) == ("failed", True, "db01")
    assert report["files"]["report.md"] == naming.file_digest(body.encode("utf-8"))
    assert folder == naming.folder_path("db01", "告警 7742", late["time"]["created"], late["id"])


def test_deadline_is_capped_at_600(rig):
    assert assemble.deadline_s({"deadline_s": 5000}) == 600
    assert assemble.deadline_s({"deadline_s": 120}) == 120
    for bad in ({}, {"deadline_s": "60"}, {"deadline_s": -1}, {"deadline_s": True}, {"deadline_s": 0}):
        assert assemble.deadline_s(bad) == 300


def test_missing_fallback_command_writes_minimal_body(rig):
    fake = rig["fake"]
    info = fake.add_session(title="")
    fake.add_user(info["id"], "巡检一下")
    fake.add_reply(info["id"], "", error={"name": "ProviderAuthError", "data": {"message": "401"}})
    res = rig["arc"].archive(info["id"], "sweep")
    assert res["fallback"] and "/巡检_无实例_" in res["folder"]
    body = (rig["s"].nas / res["folder"] / "report.md").read_text(encoding="utf-8")
    assert body.startswith("# 巡检未完成") and "会话出错结束" in body
    _rest, status = naming.split_status_comment(body)
    assert status["folder"] == res["folder"] and status["fallback"] is True
    report = load_report(rig["s"].nas, res["folder"])
    assert (report["status"], report["fallback"]) == ("failed", True)
    assert report["needs_human"] == ["正文「待人工确认」一节共 1 项"]


def test_broken_fallback_command_falls_back_to_minimal_body(rig):
    script = pathlib.Path(rig["s"].skills_dir, *assemble.FALLBACK_SCRIPT)
    script.parent.mkdir(parents=True)
    script.write_text("import sys\nsys.exit(3)\n")
    info = running(rig)
    res = rig["arc"].archive(info["id"], "delete", force=True)
    body = (rig["s"].nas / res["folder"] / "report.md").read_text(encoding="utf-8")
    assert body.startswith("# 巡检未完成")
    assert any("兜底命令退出码 3" in line for line in rig["logs"])


def test_drain_on_shutdown_aborts_and_archives_running(rig):
    info = running(rig)
    rig["arc"].track(info)
    rig["arc"].drain()
    (folder,) = folders(rig["s"].nas)
    assert load_report(rig["s"].nas, folder)["fallback"] is True
    assert "/session/%s/abort" % info["id"] in rig["fake"].paths("POST")


# ---------------------------------------------------------------- 补账与事件

def test_sweep_reconciles_only_finished_inspections(rig):
    fake = rig["fake"]
    a, _ = finished(rig)
    b, _ = finished(rig, trigger='{"instance": "db02"}', title="")
    running(rig)
    finished(rig, agent="build")
    finished(rig, parent=a["id"])
    fake.add_session()                                    # 建好了还没发触发输入
    rig["arc"].sweep()
    got = folders(rig["s"].nas)
    assert sorted(f[-6:] for f in got) == sorted(i["id"][-6:] for i in (a, b))
    rig["arc"].sweep()
    assert len(folders(rig["s"].nas)) == 2


def test_idle_event_archives_after_settle(rig):
    fake, arc = rig["fake"], rig["arc"]
    info = running(rig)
    arc.on_event({"type": "session.created", "properties": {"info": info}})
    fake.busy.discard(info["id"])
    work = rig["s"].work / info["id"]
    work.mkdir(parents=True)
    (work / "status.json").write_text(json.dumps({"folder": "", "status": "healthy", "top_severity": "none",
                                                  "alert_verdict": "n/a", "needs_human": 0, "unchecked": [],
                                                  "elapsed_s": 9, "fallback": False}), encoding="utf-8")
    fake.add_reply(info["id"], "# 巡检结论\n\n一切正常。")
    arc.on_event({"type": "session.idle", "properties": {"sessionID": info["id"]}})
    end = time.time() + 5
    while time.time() < end and not folders(rig["s"].nas):
        time.sleep(0.05)
    (folder,) = folders(rig["s"].nas)
    assert (rig["s"].nas / folder / "report.md").read_text(encoding="utf-8").startswith("# 巡检结论\n\n一切正常。\n\n" + "#" * 17)
    assert load_report(rig["s"].nas, folder)["status"] == "healthy"     # 收尾过(有 status.json):照常落正文


# ---------------------------------------------------------------- 停在半路:续跑,再不收尾就立刻兜底

def stalled(rig, trigger=TRIGGER, body="接下来我会照提交块提交判断。"):
    """模型停了一轮:最后一条是答完的助手消息,工作目录里没有 status.json。"""
    fake = rig["fake"]
    info = fake.add_session(title="DAILY-1", created_ms=int(rig["clock"]() * 1000))
    fake.add_user(info["id"], trigger)
    fake.add_reply(info["id"], body)
    return info["id"]


def prompts(rig, sid):
    return [body for method, path, body in rig["fake"].calls
            if method == "POST" and path.startswith("/session/%s/prompt_async" % sid)]


def test_stalled_inspection_is_nudged_to_finish_with_the_prefilled_block(rig):
    install_submit(rig, "### 提交块\npython3 inspect.py render --session h --ledger l --judgment=- <<'JSON'\n{}\nJSON")
    sid = stalled(rig)
    res = rig["arc"].archive(sid, "idle")
    assert res == {"ok": True, "state": "continued"} and folders(rig["s"].nas) == []
    (body,) = prompts(rig, sid)
    text = body["parts"][0]["text"]
    assert text.startswith(inspect_archiver.nudge.MARK) and "不要读源码" in text and "render --session h" in text
    assert body["agent"] == "inspector" and body["model"] == {"providerID": "model-service", "modelID": "m1"}
    assert any("续跑" in line for line in rig["logs"])


def test_after_two_nudges_the_fallback_is_written_at_once(rig):
    install_fallback(rig)
    sid = stalled(rig)
    for _ in range(inspect_archiver.nudge.MAX_NUDGES):
        assert rig["arc"].archive(sid, "idle")["state"] == "continued"
        rig["fake"].busy.discard(sid)
        rig["fake"].add_reply(sid, "我先整理一下思路。")
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and res["fallback"] is True and len(prompts(rig, sid)) == inspect_archiver.nudge.MAX_NUDGES
    report = load_report(rig["s"].nas, res["folder"])
    assert report["status"] == "failed" and report["fallback"] is True
    assert report["trigger"]["ref"] == "A-7741"


def test_no_nudge_when_too_little_time_is_left(rig):
    install_fallback(rig)
    sid = stalled(rig, trigger='{"instance": "db01", "ref": "A-7741", "deadline_s": 60}')
    rig["clock"].advance(30)                                    # 60 秒时限只剩 30 秒:来不及再走一轮
    res = rig["arc"].archive(sid, "idle")
    assert res["fallback"] is True and prompts(rig, sid) == []


def test_trigger_sent_as_a_json_string_literal_still_fills_ref(rig):
    install_fallback(rig)
    raw = json.dumps('{"instance": "db01", "source": "调度平台", "ref": "DAILY-20261212"}', ensure_ascii=False)
    info, _text = finished(rig, trigger=raw)
    res = rig["arc"].archive(info["id"], "idle")
    report = load_report(rig["s"].nas, res["folder"])
    assert report["trigger"]["ref"] == "DAILY-20261212"
    assert json.loads((rig["s"].nas / res["folder"] / "trigger.json").read_text(encoding="utf-8"))["ref"] == "DAILY-20261212"


def test_event_loop_reconnects_and_asks_for_a_sweep(rig):
    fake, arc = rig["fake"], rig["arc"]
    stop = threading.Event()
    t = threading.Thread(target=inspect_archiver.event_loop, args=(arc, stop), daemon=True)
    t.start()
    try:
        assert fake.wait_subscribers(1)
        _wait(lambda: arc.events_connected)
        arc.sweep_now = False
        fake.drop_streams()
        _wait(lambda: not arc.events_connected or not fake.subscribers)
        assert fake.wait_subscribers(1, timeout=8)
        _wait(lambda: arc.events_connected and arc.sweep_now)
    finally:
        stop.set()
        fake.drop_streams()


def _wait(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("条件没等到")


def test_sse_parsing_and_session_of_event():
    raw = (b'data: {"type":"server.connected","properties":{}}\n\n'
           b": comment\n\ndata: not json\n\n"
           b'data: {"type":"message.updated",\r\ndata: "properties":{"info":{"sessionID":"ses_1"}}}\r\n\r\n'
           b'data: {"type":"session.created","properties":{"info":{"id":"ses_2"}}}\n\n')
    events = list(ocapi.iter_sse(io.BytesIO(raw)))
    assert [e["type"] for e in events] == ["server.connected", "message.updated", "session.created"]
    assert [ocapi.event_session(e) for e in events] == ["", "ses_1", "ses_2"]
    assert ocapi.event_session({"type": "message.part.updated", "properties": {"part": {"sessionID": "ses_3"}}}) == "ses_3"


# ---------------------------------------------------------------- NAS 故障与原子发布

def test_nas_failure_goes_pending_then_replays(rig):
    s, arc = rig["s"], rig["arc"]
    s.nas.rmdir()
    s.nas.write_text("NAS 掉线时挂载点不可写")
    info, text = finished(rig)
    res = arc.archive(info["id"], "idle")
    assert res["ok"] and res["state"] == "pending"
    assert arc.result(info["id"])[0] == 503
    assert arc.health()[1]["pending"] == 1 and "写 NAS 失败" in arc.health()[1]["last_error"]
    assert arc.archive(info["id"], "sweep")["state"] == "already"           # 已进待补发区,不会再写一份
    arc.flush()                                                              # NAS 还没好:原样留着
    assert publish.count_pending(s.pending) == 1
    s.nas.unlink()
    s.nas.mkdir()
    arc.flush()
    assert folders(s.nas) == [res["folder"]] and publish.count_pending(s.pending) == 0
    check_report(s.nas / res["folder"] / "report.md", text)
    assert arc.result(info["id"])[0] == 200
    assert not list(s.pending.iterdir()) or list(s.pending.iterdir()) == [s.pending / publish.STAGING]
    code, health = arc.health()
    assert code == 200 and health["pending"] == 0


def test_publish_is_atomic_and_append_only(tmp_path):
    folder = "2026-12-11/巡检_db01_094512_plU5c7"

    def broken(dest):
        dest.mkdir()
        (dest / "report.md").write_text("半截")
        raise OSError("NAS 断开")

    with pytest.raises(OSError):
        publish.publish(tmp_path, folder, broken)
    assert not (tmp_path / folder).exists()                                 # 扫描方看不到半截
    assert (tmp_path / publish.STAGING / "巡检_db01_094512_plU5c7").exists()

    def good(text):
        def write(dest):
            dest.mkdir()
            (dest / "report.md").write_text(text)
        return write

    assert publish.publish(tmp_path, folder, good("完整")) == publish.PUBLISHED
    assert not (tmp_path / publish.STAGING / "巡检_db01_094512_plU5c7").exists()
    assert publish.publish(tmp_path, folder, good("覆盖")) == publish.EXISTS
    assert (tmp_path / folder / "report.md").read_text() == "完整"


def test_publish_with_retry_gives_up_after_three(tmp_path):
    calls, waits = [], []

    def failing(dest):
        calls.append(dest)
        raise OSError("EIO")

    with pytest.raises(OSError):
        publish.publish_with_retry(tmp_path, "2026-12-11/巡检_x_000000_abcdef", failing, sleep=waits.append)
    assert len(calls) == publish.RETRIES and waits == [1.0, 2.0]


# ---------------------------------------------------------------- 本机接口

def test_local_archive_endpoint_and_health(rig):
    install_fallback(rig)
    srv = inspect_archiver.make_server(rig["arc"], "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    port = srv.server_address[1]

    def call(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        conn.request(method, path, body=None if body is None else json.dumps(body).encode(),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = json.loads(resp.read())
        conn.close()
        return resp.status, data

    try:
        info = running(rig)
        status, res = call("POST", "/archive", {"session": info["id"], "reason": "delete"})
        assert status == 200 and res["ok"] and res["fallback"]
        status, res = call("POST", "/archive", {"session": info["id"], "reason": "rm -rf"})
        assert status == 200 and res["state"] == "already"
        assert call("POST", "/archive", {"session": "../etc"})[0] == 503
        status, health = call("GET", "/health")
        assert status == 200 and health["opencode"] and health["pending"] == 0 and health["archived"] == 1
        assert call("GET", "/archive")[0] == 404
    finally:
        srv.shutdown()


def test_health_is_503_when_opencode_is_down(rig):
    rig["arc"].client = ocapi.Client("http://127.0.0.1:1", PASSWORD, timeout=1)
    code, body = rig["arc"].health()
    assert code == 503 and body["opencode"] is False


def test_settings_defaults():
    s = inspect_archiver.settings_from({"OPENCODE_SERVER_PASSWORD": "x"})
    assert (str(s.nas), str(s.work), s.listen) == ("/nas/inspect", "/var/lib/gsdb/inspect", "127.0.0.1:4093")
    assert str(s.pending).startswith("/var/lib/gsdb/archiver") and s.password == "x"


def test_the_status_comes_from_status_json_when_the_body_has_no_comment(rig):
    info = rig["fake"].add_session(title="告警 7743")
    sid = info["id"]
    rig["fake"].add_user(sid, TRIGGER)
    rig["fake"].add_reply(sid, "# 巡检结论\n\n未见异常。")
    work = rig["s"].work / sid
    work.mkdir(parents=True)
    saved = {"folder": naming.folder_path("db01", "告警 7743", info["time"]["created"], sid), "status": "healthy",
             "top_severity": "none", "alert_verdict": "n/a", "needs_human": 0, "unchecked": [], "elapsed_s": 12,
             "fallback": False}
    (work / "status.json").write_text(json.dumps(saved), encoding="utf-8")
    res = rig["arc"].archive(sid, "idle")
    report = load_report(rig["s"].nas, res["folder"])
    assert (report["status"], report["top_severity"], report["alert_verdict"]) == ("healthy", "none", "n/a")
    assert report["role"] == "" and report["findings"] == [], "没有 state.json 时明细为空,不从 status.json 猜"


def test_the_fallback_gets_the_work_dir_and_gsdb_home_from_the_environment_first(rig):
    arc = inspect_archiver.Archiver(rig["s"], ocapi.Client(rig["fake"].url, PASSWORD), log=rig["logs"].append,
                                    env=dict(SECRET_ENV, GSDB_HOME="/elsewhere/gdaa", INSPECT_WORK=""))
    assert arc.env["GSDB_HOME"] == "/elsewhere/gdaa"
    assert arc.env["INSPECT_WORK"] == str(rig["s"].work), "空值按设置补上"
    assert "OPENCODE_SERVER_PASSWORD" not in arc.env


def test_settings_take_gsdb_home_from_the_environment():
    assert inspect_archiver.settings_from({"OPENCODE_SERVER_PASSWORD": "x"}).gsdb_home == pathlib.Path("/var/lib/gsdb/gdaa")
    got = inspect_archiver.settings_from({"OPENCODE_SERVER_PASSWORD": "x", "INSPECT_HOME": "/h"})
    assert got.gsdb_home == pathlib.Path("/h/gdaa")
    got = inspect_archiver.settings_from({"OPENCODE_SERVER_PASSWORD": "x", "GSDB_HOME": "/g"})
    assert got.gsdb_home == pathlib.Path("/g")


def test_compaction_after_the_reply_does_not_replace_report_md(rig):
    # 回复之后上下文超限,opencode 追加压缩标记与压缩摘要(「## 目标 …」):落盘的仍是压缩之前那条回复
    info, text = finished(rig)
    sid, fake = info["id"], rig["fake"]
    fake.messages[sid].append({"info": {"id": "msg_c1", "sessionID": sid, "role": "user", "agent": "inspector",
                                        "summary": {"diffs": []}, "time": {"created": 1}},
                               "parts": [{"type": "compaction", "auto": True}]})
    summary = "## 目标\n- 处理监控告警的巡检\n\n## 进展\n- 已提交判断\n\n" + text.rsplit("\n\n", 1)[1]
    fake.messages[sid].append({"info": {"id": "msg_c2", "sessionID": sid, "role": "assistant", "agent": "compaction",
                                        "mode": "compaction", "summary": True, "providerID": "model-service",
                                        "modelID": "m1", "finish": "stop", "time": {"created": 2, "completed": 3}},
                               "parts": [{"type": "text", "text": summary}]})
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and not res["fallback"]
    check_report(rig["s"].nas / res["folder"] / "report.md", text)
    assert assemble.reply_of(fake.messages[sid], False).text == text
    assert assemble.is_compaction(fake.messages[sid][-1]) and assemble.is_compaction(fake.messages[sid][-2])
    assert not assemble.is_compaction(fake.messages[sid][0])


# ---- 压缩之后取正文:消息形状照真实会话(opencode 1.18 的 /session/<id>/message,文本缩短) -----------------------

def _a(sid, mid, text, *, mode="inspector", summary=None, finish="stop", tool=False, at=10):
    info = {"id": mid, "sessionID": sid, "role": "assistant", "parentID": "msg_prev", "mode": mode, "agent": mode,
            "modelID": "m1", "providerID": "model-service", "time": {"created": at, "completed": at + 1},
            "finish": "tool-calls" if tool else finish}
    if summary is not None:
        info["summary"] = summary
    parts = [{"type": "step-start", "snapshot": "4b825dc"}, {"type": "reasoning", "text": "…", "time": {"start": at}}]
    if tool:
        parts.append({"type": "tool", "tool": "bash", "state": {"status": "completed", "input": {"command": "python3 x"}}})
    if text:
        parts.append({"type": "text", "text": text, "time": {"start": at, "end": at + 1}})
    parts.append({"type": "step-finish", "reason": "tool-calls" if tool else finish, "snapshot": "4b825dc"})
    return {"info": info, "parts": parts}


def _marker(sid, mid, overflow=False, at=20):
    return {"info": {"id": mid, "sessionID": sid, "role": "user", "agent": "inspector", "summary": {"diffs": []},
                     "model": {"providerID": "model-service", "modelID": "m1"}, "time": {"created": at}},
            "parts": [{"type": "compaction", "auto": True, "overflow": overflow, "tail_start_id": "msg_tail"}]}


def _summary_text(comment):
    return ("## 目标\n- 对实例 db01 执行只读巡检\n\n## 进展\n- 已提交判断、证据门通过\n\n## 下一步\n- 写正文\n\n"
            + comment + "\n")


def test_answer_then_compaction_is_archived_as_the_answer(rig):
    # 真实形状:答完(末行状态注释)→ 自动压缩标记 → 压缩摘要(插件也给它补了状态注释)
    info, text = finished(rig)
    sid, fake = info["id"], rig["fake"]
    comment = text.rsplit("\n\n", 1)[1]
    fake.messages[sid] += [_marker(sid, "msg_c1"), _a(sid, "msg_c2", _summary_text(comment), mode="compaction",
                                                      summary=True, at=30)]
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and not res["fallback"]
    check_report(rig["s"].nas / res["folder"] / "report.md", text)


def test_compaction_mid_run_then_the_continued_answer_is_archived(rig):
    # 压缩后续写:取证中途溢出 → 压缩标记 → 压缩摘要 → 续跑的用户消息 → 接着取证 → 最终正文
    fake = rig["fake"]
    info = fake.add_session(title="告警 7741")
    sid = info["id"]
    fake.add_user(sid, TRIGGER)
    comment = naming.render_status_comment({
        "folder": naming.folder_path("db01", "告警 7741", info["time"]["created"], sid), "status": "issues",
        "top_severity": "P1", "alert_verdict": "n/a", "needs_human": 0, "unchecked": [], "elapsed_s": 88, "fallback": False})
    body = "# 巡检结论\n\n实例 db01 复制槽积压。\n\n" + comment
    fake.messages[sid] += [
        _a(sid, "msg_t1", "", tool=True, at=10),
        _marker(sid, "msg_c1", overflow=True, at=20),
        _a(sid, "msg_c2", _summary_text(""), mode="compaction", summary=True, at=30),
        {"info": {"id": "msg_u2", "sessionID": sid, "role": "user", "agent": "inspector", "time": {"created": 40}},
         "parts": [{"type": "text", "text": "Continue if you have next steps", "synthetic": True}]},
        _a(sid, "msg_t2", "", tool=True, at=50),
        _a(sid, "msg_f", body, at=60)]
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and not res["fallback"]
    check_report(rig["s"].nas / res["folder"] / "report.md", body)


def test_a_short_reply_after_the_final_body_does_not_replace_it(rig):
    info, text = finished(rig)
    sid, fake = info["id"], rig["fake"]
    fake.messages[sid].append(_a(sid, "msg_x", "以上。", at=99))
    assert assemble.reply_of(fake.messages[sid], False).text == text
    assert assemble.reply_of([fake.messages[sid][0], fake.messages[sid][-1]], False).text == "以上。"   # 没有收尾正文时照旧


def test_length_with_status_never_publishes_truncated_text(rig):
    info, _ = finished(rig, body="中途截断的巡检结论")
    sid = info["id"]
    messages = rig["fake"].messages[sid]
    messages[-1]["info"]["finish"] = "length"
    assert assemble.reply_of(messages, True).state == assemble.RUNNING
    assert assemble.reply_of(messages, False).state == assemble.ERROR
    res = rig["arc"].archive(sid, "idle")
    assert res["ok"] and res["fallback"]
    assert "中途截断" not in (rig["s"].nas / res["folder"] / "report.md").read_text()


def test_resumed_body_beats_incomplete_status_line(rig):
    info, _ = finished(rig)
    sid = info["id"]
    messages = rig["fake"].messages[sid]
    messages[-1]["info"]["finish"] = "length"
    messages.append(_a(sid, "msg_resumed", "续写后完整的正文。"))
    assert assemble.reply_of(messages, False).text == "续写后完整的正文。"
