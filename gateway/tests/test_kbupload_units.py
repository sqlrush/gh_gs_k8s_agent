"""界面上传的网关这一半(gateway/kbupload.py + kbupload_pages.py + 对话页的「上传文件」按钮)。

守的是:只给知识库管理员;**剪藏关着(KB_CLIP_ORIGINS 为空)也能上传**;只认上传页自己发的(自定义头 + 指定类型 + 同源),
跨站来的在网关就拦下、也不为它去起导入环境;K8s 转给本人导入容器的 4095、Fuyao 转给本人导入沙箱,都注入口令、
只转校验过的字段;导入环境的拒收与旧镜像、连不上都回成用户看得懂的话;按钮只出现在导入环境的对话页
(兼容补丁关掉也照样有);导入环境知道自己有上传页(GSDB_KB_UPLOAD_PAGE)。
"""
import dataclasses
import http.client
import json
import pathlib
import re
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from gateway import config as gwconfig  # noqa: E402
from gateway import identity as idt     # noqa: E402
from gateway import compaction_view, importenv, kbupload, kbupload_pages, legacy, pods, poolrouter, server  # noqa: E402
from gateway.tests.test_fuyao_router_units import env  # noqa: E402,F401  —— Fuyao 路由器的夹具
from gateway.tests.test_legacy_units import INDEX  # noqa: E402
from gateway.tests.test_pods_units import FakeKube  # noqa: E402

SECRET = "s" * 32
ADMIN_H = {idt.HEADER_TRUST: SECRET, "X-Agent-User": "u2001", "X-Agent-Roles": "kb-admin"}
USER_H = {idt.HEADER_TRUST: SECRET, "X-Agent-User": "u3001"}
BEGIN_H = {"Content-Type": "application/json", "X-KB-Upload": "1", "Sec-Fetch-Site": "same-origin"}
PIECE_H = {"Content-Type": "application/octet-stream", "X-KB-Upload": "1", "Sec-Fetch-Site": "same-origin"}
UID = "0123456789abcdef0123456789abcdef"
BEGIN = {"name": "开发规范(2025).docx", "size": 6}
DONE = {"done": True, "name": "开发规范_2025.docx", "path": "/nas/kb/inbox/uploads/开发规范_2025.docx", "bytes": 6,
        "renamed": False, "received": 6}


class _Receiver(BaseHTTPRequestHandler):
    """假的导入环境接收(clipd):记下收到的,按路径回。"""
    protocol_version = "HTTP/1.1"
    got: list = []
    replies: dict = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).got.append((self.path, self.headers.get("Authorization"), self.headers.get("Content-Type"),
                               self.headers.get("X-Forwarded-User"), body))
        code, obj = type(self).replies.get(self.path.split("?", 1)[0], (404, {"error": "没有这个接口"}))
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _default_replies():
    return {"/upload/begin": (200, {"id": UID, "name": "开发规范_2025.docx", "piece_bytes": 8 << 20, "max_bytes": 512 << 20}),
            "/upload/piece": (200, DONE)}


@pytest.fixture()
def gw(monkeypatch):
    up = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    _Receiver.got, _Receiver.replies = [], _default_replies()
    # 剪藏关着:KB_CLIP_ORIGINS 为空
    cfg = dataclasses.replace(gwconfig.load({"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t",
                                             "GATEWAY_TRUST_SECRET": SECRET}), port=0)
    assert cfg.kb_clip_origins == ()
    mgr = pods.Manager(FakeKube(), namespace="ns", image_tag="t", pull_policy="IfNotPresent", templates=_ROOT / "k8s" / "templates")
    asked, touched, ready = [], [], []
    monkeypatch.setattr("gateway.proxy.Upstream.__init__",
                        lambda self, host, port=4096, connect_timeout=10.0, retries=4:
                        (asked.append((host, port)), setattr(self, "host", "127.0.0.1"),
                         setattr(self, "port", up.server_address[1]), setattr(self, "connect_timeout", 2.0),
                         setattr(self, "retries", 1)) and None)
    monkeypatch.setattr(pods.Manager, "touch", lambda self, uid, kind=pods.KIND_RUNTIME, **kw: touched.append((uid, kind)))
    app = server.App(cfg, mgr, log=lambda _m: None)
    monkeypatch.setattr(app, "ensure_ready", lambda uid, kb_admin, kind=pods.KIND_RUNTIME: (ready.append((uid, kb_admin, kind)), "pw")[1])
    srv = server.serve(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.socket.getsockname()[1], app, asked, touched, ready, up
    srv.shutdown(); srv.server_close(); up.shutdown(); up.server_close()


def _call(port, path, headers, method="GET", body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers)
    r = c.getresponse()
    out = (r.status, dict(r.getheaders()), r.read().decode("utf-8"))
    c.close()
    return out


def _begin(port, headers=None, body=None):
    return _call(port, kbupload_pages.BEGIN_PATH, {**ADMIN_H, **(headers or BEGIN_H)}, "POST",
                 json.dumps(BEGIN if body is None else body))


def _piece(port, query="?id=%s&offset=0" % UID, data=b"abcdef", headers=None):
    return _call(port, kbupload_pages.PIECE_PATH + query, {**ADMIN_H, **(headers or PIECE_H)}, "POST", data)


# ---------------------------------------------------------------- 谁能用

@pytest.mark.parametrize("path, method", [(kbupload_pages.PAGE_PATH, "GET"), (kbupload_pages.BUTTON_PATH, "GET"),
                                          (kbupload_pages.BEGIN_PATH, "POST"), (kbupload_pages.PIECE_PATH, "POST")])
def test_only_kb_admins_can_upload(gw, path, method):
    port, *_rest, ready, _up = gw
    code, _h, body = _call(port, path, {**USER_H, **BEGIN_H}, method, "{}" if method == "POST" else None)
    assert code == 403 and "知识库管理员" in body
    assert _call(port, path, {"X-Agent-User": "u2001", "X-Agent-Roles": "kb-admin"}, method)[0] == 403, "不可信来源"
    assert _Receiver.got == [] and ready == []


def test_the_page_has_a_nonce_csp_cannot_be_framed_and_knows_its_endpoints(gw):
    code, h, body = _call(gw[0], kbupload_pages.PAGE_PATH, ADMIN_H)
    assert code == 200 and "上传文件到知识库收件目录" in body and h["Content-Type"].startswith("text/html")
    nonce = re.search(r"script-src 'nonce-([^']+)'", h["Content-Security-Policy"]).group(1)
    assert body.count('<script nonce="%s">' % nonce) == 1
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and h["X-Frame-Options"] == "DENY"
    cfg = json.loads(re.search(r'<script type="application/json" id="cfg">(.*?)</script>', body).group(1))
    assert cfg == {"begin": kbupload_pages.BEGIN_PATH, "piece": kbupload_pages.PIECE_PATH, "pieceCap": 16 << 20}
    assert 'type="file" id="file" multiple' in body and 'id="drop"' in body, "多文件、拖拽"
    assert _call(gw[0], kbupload_pages.PAGE_PATH + "/", ADMIN_H)[1]["Content-Security-Policy"] != h["Content-Security-Policy"]
    assert _call(gw[0], kbupload_pages.PAGE_PATH, ADMIN_H, "POST", "x")[0] == 405
    assert _Receiver.got == [] and gw[4] == [], "打开上传页不起导入环境"


# ---------------------------------------------------------------- 转发(K8s)

def test_begin_and_pieces_go_to_the_own_import_container_with_the_password_even_with_clipping_off(gw):
    port, _app, asked, touched, ready, _up = gw
    code, _h, body = _begin(port, body=dict(BEGIN, extra="dropped"))
    assert code == 200 and json.loads(body)["id"] == UID
    code, h, body = _piece(port)
    assert code == 200 and json.loads(body) == DONE and h["Cache-Control"] == "no-store"
    assert asked == [("kb-import-u2001.ns.svc", importenv.RECEIVER_PORT)] * 2
    assert ready == [("u2001", True, pods.KIND_KB_IMPORT)] * 2
    (p1, a1, t1, u1, b1), (p2, a2, t2, _u2, b2) = _Receiver.got
    assert p1 == "/upload/begin" and t1 == "application/json" and json.loads(b1) == BEGIN, "只转 name 与 size"
    assert p2 == "/upload/piece?id=%s&offset=0" % UID and t2 == "application/octet-stream" and b2 == b"abcdef"
    assert a1 == a2 and a1.startswith("Basic ") and u1 == "u2001"
    assert touched == [("u2001", pods.KIND_KB_IMPORT)] * 2, "上传算导入环境的活动,传大文件时不被回收"


@pytest.mark.parametrize("which, headers, text", [
    ("begin", {"Content-Type": "application/json", "Sec-Fetch-Site": "same-origin"}, "上传页"),
    ("begin", {**BEGIN_H, "Content-Type": "text/plain"}, "上传页"),
    ("begin", {**BEGIN_H, "Sec-Fetch-Site": "cross-site"}, "上传页"),
    ("begin", {**BEGIN_H, "Sec-Fetch-Site": "same-site"}, "上传页"),
    ("piece", {**PIECE_H, "Content-Type": "multipart/form-data; boundary=x"}, "上传页"),
    ("piece", {"Content-Type": "application/octet-stream"}, "上传页"),
    ("piece", {**PIECE_H, "Sec-Fetch-Site": "cross-site"}, "上传页"),
])
def test_requests_from_anywhere_but_the_upload_page_are_refused(gw, which, headers, text):
    code, _h, body = _begin(gw[0], headers) if which == "begin" else _piece(gw[0], headers=headers)
    assert code == 403 and text in json.loads(body)["error"]
    assert _Receiver.got == [] and gw[4] == [], "跨站来的不为它起导入环境"


def test_cors_preflight_gets_no_allowance(gw):
    """跨站页面带自定义头发上传,浏览器先发预检;网关不答预检(没有 Access-Control-Allow-*),浏览器就不会发真正的请求。"""
    code, h, _b = _call(gw[0], kbupload_pages.BEGIN_PATH, {**ADMIN_H, "Origin": "https://evil.example",
                                                          "Access-Control-Request-Method": "POST",
                                                          "Access-Control-Request-Headers": "content-type,x-kb-upload"},
                        "OPTIONS")
    assert code >= 400 and not any(k.lower().startswith("access-control-allow") for k in h)
    assert _Receiver.got == [] and gw[4] == []


def test_bad_requests_are_stopped_at_the_gateway(gw):
    port = gw[0]
    assert _call(port, kbupload_pages.BEGIN_PATH, {**ADMIN_H, **BEGIN_H}, "GET")[0] == 405
    for body in ([1], {"name": "", "size": 1}, {"name": "a", "size": "1"}, {"name": "a", "size": True},
                 {"name": "a" * 1001, "size": 1}, {"name": "a", "size": -1}):
        assert _begin(port, body=body)[0] == 400, body
    for query in ("?id=../../x&offset=0", "?id=%s&offset=-1" % UID, "?id=%s&offset=x" % UID, ""):
        assert _piece(port, query=query)[0] == 400, query
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.putrequest("POST", kbupload_pages.PIECE_PATH + "?id=%s&offset=0" % UID)
    for k, v in {**ADMIN_H, **PIECE_H}.items():
        c.putheader(k, v)
    c.putheader("Content-Length", str(kbupload_pages.PIECE_CAP + 1))
    c.endheaders()
    assert c.getresponse().status == 413, "超过单片上限的不读就拒"
    c.close()
    assert _Receiver.got == [] and gw[4] == []


def test_receiver_refusals_old_images_and_outages_come_back_in_plain_words(gw):
    port, _app, _a, touched, _r, up = gw
    _Receiver.replies["/upload/piece"] = (409, {"error": "分片位置对不上(已收 5 字节)", "received": 5})
    code, _h, body = _piece(port)
    assert code == 409 and json.loads(body) == {"error": "分片位置对不上(已收 5 字节)", "received": 5}, \
        "received 原样带回:上传页从那里接着传"
    _Receiver.replies["/upload/begin"] = (413, {"error": "超过单个文件 512.0 MB 的上限"})
    code, _h, body = _begin(port)
    assert code == 413 and "上限" in json.loads(body)["error"] and touched == []
    del _Receiver.replies["/upload/begin"]                     # 旧镜像的 clipd:没有这个接口
    code, _h, body = _begin(port)
    assert code == 502 and "v1.5.6" in json.loads(body)["error"]
    _Receiver.replies["/upload/begin"] = (200, b"<html>")
    assert _begin(port)[0] == 502
    up.shutdown(); up.server_close()
    code, _h, body = _begin(port)
    assert code == 502 and "上传接收服务" in json.loads(body)["error"]


def test_upload_routes_do_not_shadow_the_switch_or_the_clip_pages(gw):
    code, h, _b = _call(gw[0], "/kb-import/", ADMIN_H)
    assert code == 303 and h["Location"] == server.LANDING
    assert _call(gw[0], "/kb-import/clip/install", ADMIN_H)[0] == 200
    assert not kbupload.handles("/kb-import/uploads") and not kbupload.handles("/kb-import/clip/upload")


# ---------------------------------------------------------------- Fuyao 模式

class _ImportSandboxRouter:
    handles_kb_import = True

    def __init__(self):
        self.noted = []

    def target(self, user, interactive=True, kind=pods.KIND_RUNTIME):
        return poolrouter.Target("sbx-imp", 0, "10.9.9.9", 4096, "pw-imp", 4097, "rt-imp")

    def note_activity(self, user, kind=pods.KIND_RUNTIME):
        self.noted.append((user, kind))


def test_fuyao_uploads_go_to_the_import_sandbox(gw):
    port, app, asked, touched, ready, _up = gw
    app.cfg = dataclasses.replace(app.cfg, runtime_mode=gwconfig.RUNTIME_FUYAO)
    app.pool = router = _ImportSandboxRouter()
    _Receiver.replies["/upload/piece"] = (200, dict(DONE, path="/data/kb/inbox/uploads/开发规范_2025.docx"))
    assert _begin(port)[0] == 200
    code, _h, body = _piece(port)
    assert code == 200 and json.loads(body)["path"] == "/data/kb/inbox/uploads/开发规范_2025.docx"
    assert asked == [("10.9.9.9", importenv.RECEIVER_PORT)] * 2 and ready == [] and touched == []
    assert router.noted == [("u2001", pods.KIND_KB_IMPORT)] * 2
    assert _Receiver.got[0][1] == "Basic " + __import__("base64").b64encode(b"opencode:pw-imp").decode()


def test_fuyao_import_sandboxes_are_told_about_the_upload_page(env):  # noqa: F811
    _fake, envd, router, *_ = env
    router.target("u2001", kind=pods.KIND_KB_IMPORT)
    router.target("u1001")
    by_kind = {e["GSDB_KIND"]: e for _h, _a, _u, e in envd.runs}
    assert by_kind["kb-import"]["GSDB_KB_UPLOAD_PAGE"] == kbupload_pages.PAGE_PATH
    assert "GSDB_KB_UPLOAD_PAGE" not in by_kind["runtime"], "诊断环境没有上传页"
    sys.path.insert(0, str(_ROOT / "docker"))
    import fuyao as launcher                     # 沙箱里的启动器按前缀把它转给 agent(跑 opencode 与技能的身份)
    assert launcher.agent_env(by_kind["kb-import"], "kb-import")["GSDB_KB_UPLOAD_PAGE"] == kbupload_pages.PAGE_PATH


def test_k8s_import_containers_are_told_about_the_upload_page():
    tpl = (_ROOT / "k8s" / "templates" / "kb-import.yaml").read_text(encoding="utf-8")
    assert "{name: GSDB_KB_UPLOAD_PAGE, value: %s}" % kbupload_pages.PAGE_PATH in tpl
    assert "GSDB_KB_UPLOAD_PAGE" not in (_ROOT / "k8s" / "templates" / "runtime.yaml").read_text(encoding="utf-8")


# ---------------------------------------------------------------- 对话页上的按钮

class _Opencode(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(INDEX)))
        self.end_headers()
        self.wfile.write(INDEX)


def _chat(monkeypatch, env_extra=None, pool=False):
    oc = ThreadingHTTPServer(("127.0.0.1", 0), _Opencode)
    threading.Thread(target=oc.serve_forever, daemon=True).start()
    port = oc.server_address[1]
    cfg = dataclasses.replace(gwconfig.load(dict({"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t",
                                                  "GATEWAY_TRUST_SECRET": SECRET}, **(env_extra or {}))), port=0)
    mgr = pods.Manager(FakeKube(), namespace="ns", image_tag="t", pull_policy="IfNotPresent", templates=_ROOT / "k8s" / "templates")
    monkeypatch.setattr(pods.Manager, "state", lambda self, uid, kind=pods.KIND_RUNTIME: pods.PodState(uid, kind, True, True))
    monkeypatch.setattr("gateway.proxy.Upstream.__init__",
                        lambda self, host, port_=4096, connect_timeout=10.0, retries=4:
                        (setattr(self, "host", "127.0.0.1"), setattr(self, "port", port),
                         setattr(self, "connect_timeout", 2.0), setattr(self, "retries", 1)) and None)
    router = None
    if pool:
        router = _ImportSandboxRouter()
        router.target = lambda user, interactive=True, kind=pods.KIND_RUNTIME: \
            poolrouter.Target("sbx", 0, "127.0.0.1", port, "pw", port, "rt")
    g = server.serve(server.App(cfg, mgr, log=lambda m: None, pool=router))
    threading.Thread(target=g.serve_forever, daemon=True).start()
    return g.socket.getsockname()[1], (g, oc)


@pytest.mark.parametrize("pool", [False, True], ids=["k8s", "fuyao"])
@pytest.mark.parametrize("compat", ["1", "0"])
def test_only_the_import_chat_page_gets_the_upload_button(monkeypatch, pool, compat):
    port, servers = _chat(monkeypatch, {"GATEWAY_LEGACY_COMPAT": compat}, pool)
    try:
        _c, _h, imp = _call(port, "/", dict(ADMIN_H, Cookie="gsa_target=kb-import"))
        _c, _h, diag = _call(port, "/", ADMIN_H)
        _c, _h, user = _call(port, "/", dict(USER_H, Cookie="gsa_target=kb-import"))
        want = ((legacy.TAG,) if compat == "1" else ()) + (compaction_view.TAG, kbupload.BUTTON_TAG)
        assert imp.encode() == legacy.inject(INDEX, want), "导入环境:兼容补丁(开着时)→ 不显示压缩摘要 → 按钮"
        assert kbupload.BUTTON_TAG.decode() not in diag and kbupload.BUTTON_TAG.decode() not in user, \
            "诊断环境、非管理员(被转回诊断环境)都没有按钮"
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


def test_the_gateway_serves_the_button_script(gw):
    code, h, body = _call(gw[0], kbupload_pages.BUTTON_PATH, ADMIN_H)
    assert code == 200 and h["Content-Type"].startswith("text/javascript") and h["X-Content-Type-Options"] == "nosniff"
    assert kbupload_pages.PAGE_PATH in body and "上传文件" in body
    assert body.encode() == kbupload.button_script()
    assert _call(gw[0], kbupload_pages.BUTTON_PATH, ADMIN_H, "HEAD")[2] == ""


def test_inject_keeps_the_order_and_never_duplicates():
    both = legacy.inject(INDEX, (legacy.TAG, kbupload.BUTTON_TAG))
    assert both.index(legacy.TAG) < both.index(kbupload.BUTTON_TAG) < both.index(b"<head>")
    assert legacy.inject(both, (legacy.TAG, kbupload.BUTTON_TAG)) == both
    assert legacy.inject(INDEX) == legacy.inject(INDEX, (legacy.TAG,)), "老调用方式不变"


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node")
def test_page_and_button_scripts_are_valid_javascript(tmp_path):
    html = kbupload_pages.upload_page("n").decode("utf-8")
    scripts = {"page.js": re.search(r'<script nonce="n">(.*?)</script>', html, re.S).group(1),
               "button.js": kbupload.button_script().decode("utf-8")}
    for name, js in scripts.items():
        f = tmp_path / name
        f.write_text(js, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, "%s 语法错误:%s" % (name, r.stderr)
