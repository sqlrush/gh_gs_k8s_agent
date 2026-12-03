"""对话页注入老浏览器兼容补丁(v1.5.3,gateway/legacy.py)。

现场 Edge 109 / 360 企业安全浏览器(Chromium 108)上对话页的行内代码是黑块(color-mix() 要 111+)。网关转发 opencode 的
单页入口时在 <head> 前插一行同源脚本引用,脚本由网关自己出。要钉住的:
① 只改对话路由上 GET 200 的未压缩 HTML,长度按改过的重写;接口、事件流、压缩过的、报告页一律原样;
② 引用在 opencode 主题预载脚本之前(<head> 前),且是同源外链(opencode 的 CSP 拦内联脚本);
③ 固定池化(含 Fuyao)与按需建两条转发路径都生效;④ GATEWAY_LEGACY_COMPAT=0 能关;
⑤(v1.5.8,本机有 node 时把脚本放进 node 跑)http 加 IP 访问时补的 crypto.subtle.digest("SHA-256") 算得对
(标准向量 + 与 hashlib 比对随机数据)、其他算法与方法给清楚的失败;navigator.clipboard.writeText 走 execCommand 复制;
原生的在时一个都不碰。
"""
import dataclasses
import gzip
import hashlib
import json
import pathlib
import random
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from gateway import config as gwconfig  # noqa: E402
from gateway import compaction_view, legacy, pods, server  # noqa: E402
from gateway.tests.test_pods_units import FakeKube  # noqa: E402
from gateway.tests.test_server_pool_units import Router  # noqa: E402

SECRET = "s" * 32
# opencode 1.18.27 单页入口的开头(真实形态:html 上有 style,head 里先是 meta,再是主题预载脚本)
INDEX = (b'<!doctype html>\n<html lang="en" style="background-color: var(--v2-background-bg-deep, #fafafa)">\n'
         b'  <head>\n    <meta charset="utf-8" />\n    <title>OpenCode</title>\n'
         b'    <script id="oc-theme-preload-script">;(function(){})()</script>\n'
         b'    <script type="module" crossorigin src="/assets/index-Cfi2YXOE.js"></script>\n'
         b'  </head>\n  <body><div id="root"></div></body>\n</html>\n')
CSP = "default-src 'self'; script-src 'self' 'wasm-unsafe-eval' 'sha256-x'; style-src 'self' 'unsafe-inline'"
# 对话页默认还插「不显示压缩摘要」的引用(v1.5.9,gateway/compaction_view.py),排在兼容补丁之后
CHAT_TAGS = (legacy.TAG, compaction_view.TAG)


class _Opencode(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, body: bytes, ctype: str, extra=(), chunked=False):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        for k, v in extra:
            self.send_header(k, v)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(0, len(body), 40):
                part = body[i:i + 40]
                self.wfile.write(b"%x\r\n" % len(part) + part + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        p = self.path
        if p == "/gz":
            return self._send(gzip.compress(INDEX), "text/html", [("Content-Encoding", "gzip")])
        if p == "/chunked":
            return self._send(INDEX, "text/html; charset=utf-8", chunked=True)
        if p == "/api":
            return self._send(b'{"html": "<head>"}', "application/json")
        if p == "/event":
            return self._send(b"data: <head>\n\n", "text/event-stream")
        if p == "/big":
            return self._send(b"<html><head></head><body>" + b"x" * (legacy.MAX_HTML + 10) + b"</body></html>",
                              "text/html")
        return self._send(INDEX, "text/html", [("Content-Security-Policy", CSP), ("ETag", '"v1"')])

    do_HEAD = do_GET

    def do_POST(self):
        return self._send(INDEX, "text/html")

    def log_message(self, *a):
        pass


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _gateway(env_extra=None):
    oc = _serve(_Opencode)
    env = {"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t", "GATEWAY_TRUST_SECRET": SECRET}
    env.update(env_extra or {})
    cfg = dataclasses.replace(gwconfig.load(env), port=0)
    mgr = pods.Manager(FakeKube(), namespace="ns", image_tag="t", pull_policy="IfNotPresent",
                       templates=_ROOT / "k8s" / "templates")
    app = server.App(cfg, mgr, log=lambda m: None, pool=Router(oc.server_address[1], oc.server_address[1]))
    g = server.serve(app)
    threading.Thread(target=g.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % g.socket.getsockname()[1], (g, oc)


@pytest.fixture()
def gw():
    base, servers = _gateway()
    yield base
    for s in servers:
        s.shutdown()
        s.server_close()


def _get(base, path, method="GET", user="u1234", headers=None):
    h = {"X-Agent-User": user, "X-Agent-Trust": SECRET, "Accept": "text/html"}
    h.update(headers or {})
    r = urllib.request.Request(base + path, headers=h, method=method, data=b"{}" if method == "POST" else None)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


# ---------------------------------------------------------------- 纯函数

def test_inject_puts_the_tag_before_head_and_only_once():
    out = legacy.inject(INDEX)
    tag = legacy.TAG
    assert out.count(tag) == 1 and out.index(tag) < out.index(b"<head>") < out.index(b"oc-theme-preload-script")
    assert out.replace(tag + b"\n", b"") == INDEX, "除了插一行,一字不改"
    assert legacy.inject(out) == out, "已经注入过的不重复"


def test_inject_without_head_goes_after_the_doctype_or_first():
    assert legacy.inject(b"<!doctype html><p>x</p>").startswith(b"<!doctype html>" + legacy.TAG)
    assert legacy.inject(b"<p>x</p>").startswith(legacy.TAG)
    assert b"<header>" in legacy.inject(b"<html><header>a</header>"), "<header> 不是 <head>"
    assert legacy.inject(b"<html><header>a</header>").index(legacy.TAG) == 0


@pytest.mark.parametrize("method,status,ctype,enc,want", [
    ("GET", 200, "text/html", None, True),
    ("GET", 200, "text/html; charset=utf-8", "identity", True),
    ("HEAD", 200, "text/html", None, False),
    ("POST", 200, "text/html", None, False),
    ("GET", 304, "text/html", None, False),
    ("GET", 200, "text/html", "gzip", False),
    ("GET", 200, "application/json", None, False),
    ("GET", 200, "text/event-stream", None, False),
    ("GET", 200, None, None, False),
])
def test_applies_only_to_plain_html_pages(method, status, ctype, enc, want):
    assert legacy.applies(method, status, ctype, enc) is want


def test_the_script_ships_with_the_gateway_and_is_the_compat_patch():
    js = legacy.script().decode("utf-8")
    assert "color-mix" in js and "light-dark" in js and "withResolvers" in js and "__legacyCompat" in js
    assert "dsh" not in js.split("*/", 1)[1], "名字已改成通用的(dsh 只在注释里说明来源)"


# ---------------------------------------------------------------- 经网关(固定池化 / Fuyao 走这条)

def test_chat_page_gets_the_reference_with_a_correct_length_and_keeps_its_csp(gw):
    code, headers, body = _get(gw, "/")
    assert code == 200 and body == legacy.inject(INDEX, CHAT_TAGS)
    assert int(headers["Content-Length"]) == len(body) and "chunked" not in (headers.get("Transfer-Encoding") or "")
    assert headers["Content-Security-Policy"] == CSP, "CSP 不动:补丁是同源脚本,script-src 'self' 放行"
    assert headers["ETag"] == '"v1"'


def test_chunked_chat_page_is_injected_too(gw):
    code, _h, body = _get(gw, "/chunked")
    assert code == 200 and body == legacy.inject(INDEX, CHAT_TAGS)


@pytest.mark.parametrize("path", ["/api", "/event", "/gz"])
def test_apis_event_streams_and_compressed_pages_pass_through_untouched(gw, path):
    _code, _h, body = _get(gw, path)
    assert legacy.TAG not in body
    if path == "/gz":
        assert gzip.decompress(body) == INDEX


def test_head_and_post_pass_through(gw):
    code, _headers, body = _get(gw, "/", method="HEAD")
    assert code == 200 and body == b"", "HEAD 照原样转发(没有消息体,也就无从注入)"
    _c, _h, body = _get(gw, "/", method="POST")
    assert legacy.TAG not in body


def test_oversized_html_is_forwarded_whole_and_unchanged(gw):
    code, _h, body = _get(gw, "/big")
    assert code == 200 and legacy.TAG not in body and len(body) == len(b"<html><head></head><body></body></html>") + legacy.MAX_HTML + 10


def test_report_pages_are_not_touched(gw):
    _c, _h, body = _get(gw, "/reports/x.html")
    assert legacy.TAG not in body and body == INDEX


def test_the_gateway_serves_the_script_itself(gw):
    code, headers, body = _get(gw, legacy.SCRIPT_PATH)
    assert code == 200 and body == legacy.script()
    assert headers["Content-Type"].startswith("text/javascript") and headers["X-Content-Type-Options"] == "nosniff"
    code, _h, body = _get(gw, legacy.SCRIPT_PATH, method="HEAD")
    assert code == 200 and body == b""


def test_the_script_still_needs_a_trusted_request():
    """与其它路径一样先认人:不可信来源拿不到(网关不对外说任何东西)。"""
    base, servers = _gateway()
    try:
        r = urllib.request.Request(base + legacy.SCRIPT_PATH, headers={"X-Agent-User": "u1234"})
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(r, timeout=10)
        assert ei.value.code == 403
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


def test_it_can_be_switched_off():
    base, servers = _gateway({"GATEWAY_LEGACY_COMPAT": "0"})
    try:
        only = legacy.inject(INDEX, (compaction_view.TAG,))       # 兼容补丁关了;不显示压缩摘要那条照常插
        _c, _h, body = _get(base, "/")
        assert body == only and legacy.TAG not in body
        _c, _h, body = _get(base, legacy.SCRIPT_PATH)
        assert body == only, "关掉后这个路径不归网关,照常转给 opencode"
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()


def test_config_rejects_a_typo():
    with pytest.raises(gwconfig.ConfigError):
        gwconfig.load({"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t", "GATEWAY_TRUST_SECRET": SECRET,
                       "GATEWAY_LEGACY_COMPAT": "on"})
    assert gwconfig.load({"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t",
                          "GATEWAY_TRUST_SECRET": SECRET}).legacy_compat is True


# ---------------------------------------------------------------- 按需建 Pod 的转发路径

def test_on_demand_path_injects_too(monkeypatch):
    oc = _serve(_Opencode)
    cfg = dataclasses.replace(gwconfig.load({"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t",
                                             "GATEWAY_TRUST_SECRET": SECRET}), port=0)
    mgr = pods.Manager(FakeKube(), namespace="ns", image_tag="t", pull_policy="IfNotPresent",
                       templates=_ROOT / "k8s" / "templates")
    monkeypatch.setattr(pods.Manager, "state", lambda self, uid, kind=pods.KIND_RUNTIME:
                        pods.PodState(uid, kind, exists=True, ready=True))
    port = oc.server_address[1]
    monkeypatch.setattr("gateway.proxy.Upstream.__init__",
                        lambda self, host, port_=4096, connect_timeout=10.0, retries=4:
                        (setattr(self, "host", "127.0.0.1"), setattr(self, "port", port),
                         setattr(self, "connect_timeout", 2.0), setattr(self, "retries", 1)) and None)
    g = server.serve(server.App(cfg, mgr, log=lambda m: None))
    threading.Thread(target=g.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:%d" % g.socket.getsockname()[1]
        _c, _h, body = _get(base, "/")
        assert body == legacy.inject(INDEX, CHAT_TAGS)
        _c, _h, body = _get(base, "/dash/index.html")
        assert legacy.TAG not in body, "大盘是我们自己的页面,不注入"
    finally:
        for s in (g, oc):
            s.shutdown()
            s.server_close()


# ---------------------------------------------------------------- 补丁脚本本身(v1.5.8:http 加 IP 访问时的 crypto.subtle / 剪贴板)

_NODE = shutil.which("node")
needs_node = pytest.mark.skipif(_NODE is None, reason="本机没有 node")

# 在 node 的 vm 里搭一小块浏览器:Crypto / Navigator 是类(补丁挂在原型上,与浏览器一致);
# secure = 原生 crypto.subtle 与 navigator.clipboard 都在(https / localhost);document 只够复制用。
# 被测代码(stdin)在同一个 vm 里跑,返回值按 JSON 打到 stdout。
_HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const [script, mode, dataFile] = process.argv.slice(2);
const body = fs.readFileSync(0, "utf8");
const ctx = vm.createContext({ console: { warn() {}, log() {} }, URL, TextEncoder, DOMException, setTimeout, clearTimeout,
  MODE: mode, __data: dataFile ? new Uint8Array(fs.readFileSync(dataFile)) : null });
vm.runInContext(`
globalThis.window = globalThis;
class Crypto { getRandomValues(a) { for (let i = 0; i < a.length; i++) a[i] = (i * 37) & 255; return a; } }
class Navigator {}
globalThis.Crypto = Crypto; globalThis.Navigator = Navigator;
globalThis.crypto = new Crypto(); globalThis.navigator = new Navigator();
globalThis.__native = { subtle: { digest() { return "native"; } }, clipboard: { writeText() { return "native"; } } };
if (MODE === "secure") {
  Object.defineProperty(Crypto.prototype, "subtle", { get() { return __native.subtle; }, configurable: true, enumerable: true });
  Object.defineProperty(Navigator.prototype, "clipboard", { get() { return __native.clipboard; }, configurable: true, enumerable: true });
}
if (MODE === "clipboard-no-write") {
  Object.defineProperty(Navigator.prototype, "clipboard", { get() { return __native.partial; }, configurable: true });
  __native.partial = { readText() { return "native"; } };
}
const doc = { copies: [], execResult: true, selected: null };
function el(tag, name) {
  return { tagName: tag.toUpperCase(), name: name || tag, style: {}, attrs: {}, value: "",
           setAttribute(k, v) { this.attrs[k] = v; }, focus() { doc.activeElement = this; }, select() { doc.selected = this; } };
}
doc.createElement = (tag) => el(tag);
doc.body = { children: [], appendChild(n) { this.children.push(n); }, removeChild(n) { this.children.splice(this.children.indexOf(n), 1); } };
doc.editor = el("div", "editor");
doc.activeElement = doc.editor;
doc.sel = { ranges: ["r1"], get rangeCount() { return this.ranges.length; }, getRangeAt(i) { return this.ranges[i]; },
            removeAllRanges() { this.ranges = []; }, addRange(r) { this.ranges.push(r); } };
doc.getSelection = () => doc.sel;
doc.execCommand = (cmd) => {
  if (doc.execResult === "throw") throw new Error("不让复制");
  doc.copies.push({ cmd, text: doc.selected && doc.selected.value, inPage: doc.body.children.includes(doc.selected),
                    readonly: doc.selected && doc.selected.attrs.readonly === "" });
  return doc.execResult;
};
globalThis.document = doc;
globalThis.__hex = (b) => Array.from(new Uint8Array(b), (x) => x.toString(16).padStart(2, "0")).join("");
globalThis.__digest = async (d, alg) => __hex(await crypto.subtle.digest(alg || "SHA-256", d));
globalThis.__err = async (p) => { try { await p; return null; } catch (e) { return { name: e.name, message: e.message }; } };
`, ctx);
vm.runInContext(fs.readFileSync(script, "utf8"), ctx, { filename: "legacy-compat.js" });
vm.runInContext("(async () => {\n" + body + "\n})()", ctx).then(
  (out) => process.stdout.write(JSON.stringify(out)),
  (err) => { process.stderr.write(String(err && err.stack || err)); process.exit(1); });
"""


def _js(tmp_path, body, mode="insecure", data=None):
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    (tmp_path / "script.js").write_bytes(legacy.script())          # 网关实际发出的那份(v1.5.9 起两个文件拼成)
    args = [_NODE, str(harness), str(tmp_path / "script.js"), mode]
    if data is not None:
        (tmp_path / "data.bin").write_bytes(data)
        args.append(str(tmp_path / "data.bin"))
    r = subprocess.run(args, input=body, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# FIPS 180-2 附录与 NIST 示例里的标准向量
_VECTORS = {
    "": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "abc": "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq":
        "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
    "abcdefghbcdefghicdefghijdefghijkefghijklfghijklmghijklmnhijklmnoijklmnopjklmnopqklmnopqrlmnopqrsmnopqrstnopqrstu":
        "cf5b16a778af8380036ce59e7b0492370b249b11e8f07a51afac45037afee9d1",
}
_MILLION_A = "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"


@needs_node
def test_sha256_gives_the_standard_vectors(tmp_path):
    for text, want in _VECTORS.items():
        assert hashlib.sha256(text.encode()).hexdigest() == want, "向量表本身抄对了"
    out = _js(tmp_path, """
        const e = new TextEncoder();
        const texts = %s;
        return { got: await Promise.all(texts.map((t) => __digest(e.encode(t)))),
                 million: await __digest(new Uint8Array(1000000).fill(97)),
                 report: window.__legacyCompat.js, errors: window.__legacyCompat.errors };
    """ % json.dumps(list(_VECTORS)))
    assert out["got"] == list(_VECTORS.values())
    assert out["million"] == _MILLION_A, "一百万个 a:跨很多块的长输入"
    assert "crypto.subtle.digest(SHA-256)" in out["report"] and "navigator.clipboard.writeText" in out["report"]
    assert out["errors"] == [], "补丁其余部分在同一环境里照常"


@needs_node
def test_sha256_matches_hashlib_on_random_data_through_every_kind_of_view(tmp_path):
    rnd = random.Random(20261203)
    data = rnd.randbytes(300_000)
    # 填充边界(55/56/64 字节)前后、跨块、带偏移的视图;opencode 传的是 arrayBuffer(),别的视图也要对
    cases = [("u8", 0, n) for n in (0, 1, 55, 56, 57, 63, 64, 65, 119, 120, 128, 1000)]
    cases += [("buffer", 0, 64), ("buffer", 7, 4097), ("dataview", 3, 70_001), ("u16", 0, 2048), ("u8", 5, 299_990),
              ("buffer", 0, len(data))]
    out = _js(tmp_path, """
        const out = [];
        for (const [kind, off, n] of %s) {
          const u = __data.subarray(off, off + n);
          const d = kind === "u8" ? u : kind === "buffer" ? new Uint8Array(u).buffer
                  : kind === "dataview" ? new DataView(__data.buffer, __data.byteOffset + off, n) : new Uint16Array(new Uint8Array(u).buffer);
          out.push(await __digest(d));
        }
        return out;
    """ % json.dumps(cases), data=data)
    assert out == [hashlib.sha256(data[off:off + n]).hexdigest() for _k, off, n in cases]


@needs_node
def test_digest_copies_its_input_and_says_clearly_what_it_does_not_do(tmp_path):
    out = _js(tmp_path, """
        const abc = new TextEncoder().encode("abc");
        const buf = new Uint8Array([1, 2, 3]);
        const pending = crypto.subtle.digest("SHA-256", buf);
        buf[0] = 9;
        const r = crypto.subtle.digest("SHA-256", abc);
        const res = await r;
        const others = [];
        for (const m of ["importKey", "encrypt", "sign", "generateKey", "deriveBits"]) {
          let p; try { p = crypto.subtle[m]({ name: "HMAC" }); } catch (e) { others.push({ sync: e.message }); continue; }
          others.push(await __err(p));
        }
        return { forms: [await __digest(abc, "sha-256"), await __digest(abc, { name: "SHA-256" })],
                 copied: __hex(await pending), promise: r instanceof Promise, len: res.byteLength,
                 kind: Object.prototype.toString.call(res),
                 sha1: await __err(crypto.subtle.digest("SHA-1", abc)), sha512: await __err(crypto.subtle.digest({ name: "SHA-512" }, abc)),
                 noAlg: await __err(crypto.subtle.digest(undefined, abc)), text: await __err(crypto.subtle.digest("SHA-256", "abc")),
                 nothing: await __err(crypto.subtle.digest("SHA-256", null)), others,
                 onProto: Object.prototype.hasOwnProperty.call(Crypto.prototype, "subtle") };
    """)
    assert out["forms"] == [_VECTORS["abc"]] * 2, "算法名大小写不敏感,也收 {name}"
    assert out["copied"] == hashlib.sha256(bytes([1, 2, 3])).hexdigest(), "调用时就取下内容,之后改原数组不影响"
    assert out["promise"] and out["len"] == 32 and out["kind"] == "[object ArrayBuffer]"
    for key, alg in (("sha1", "SHA-1"), ("sha512", "SHA-512"), ("noAlg", "undefined")):
        assert out[key]["name"] == "NotSupportedError" and alg in out[key]["message"] and "https" in out[key]["message"]
    assert out["text"]["name"] == out["nothing"]["name"] == "TypeError"
    for m, got in zip(["importKey", "encrypt", "sign", "generateKey", "deriveBits"], out["others"]):
        assert "sync" not in got, "与原生一样返回失败的 Promise,不同步抛"
        assert got["name"] == "NotSupportedError" and "crypto.subtle." + m in got["message"] and "SHA-256" in got["message"]
    assert out["onProto"], "挂在 Crypto.prototype 上(与 randomUUID 同样做法)"


@needs_node
def test_native_subtle_and_clipboard_are_left_alone(tmp_path):
    out = _js(tmp_path, """
        return { subtle: crypto.subtle === __native.subtle, clip: navigator.clipboard === __native.clipboard,
                 digest: crypto.subtle.digest(), write: navigator.clipboard.writeText("x"), copies: document.copies.length,
                 report: window.__legacyCompat.js };
    """, mode="secure")
    report = out.pop("report")
    assert out == {"subtle": True, "clip": True, "digest": "native", "write": "native", "copies": 0}
    assert not any("subtle" in x or "clipboard" in x for x in report), "https / localhost 下原生的在,补丁什么都不做"


@needs_node
def test_native_clipboard_without_write_text_only_gets_write_text(tmp_path):
    out = _js(tmp_path, """
        await navigator.clipboard.writeText("abc");
        return { same: navigator.clipboard === __native.partial, read: navigator.clipboard.readText(), copies: document.copies };
    """, mode="clipboard-no-write")
    assert out["same"] and out["read"] == "native" and [c["text"] for c in out["copies"]] == ["abc"]


@needs_node
def test_clipboard_write_text_falls_back_to_exec_command_and_gives_focus_back(tmp_path):
    out = _js(tmp_path, """
        const first = await navigator.clipboard.writeText("/nas/kb/inbox/uploads/备注.md");
        const after = { copies: document.copies.slice(), left: document.body.children.length,
                        focus: document.activeElement === document.editor, ranges: document.sel.ranges.slice() };
        await navigator.clipboard.writeText(42);
        document.execResult = false;
        const refused = await __err(navigator.clipboard.writeText("x"));
        document.execResult = "throw";
        const broke = await __err(navigator.clipboard.writeText("y"));
        return { first: first === undefined, after, number: document.copies[1].text, refused, broke,
                 left: document.body.children.length, focus: document.activeElement === document.editor,
                 read: typeof navigator.clipboard.readText, onProto: Object.prototype.hasOwnProperty.call(Navigator.prototype, "clipboard") };
    """)
    assert out["first"] is True
    assert out["after"] == {"copies": [{"cmd": "copy", "text": "/nas/kb/inbox/uploads/备注.md", "inPage": True, "readonly": True}],
                            "left": 0, "focus": True, "ranges": ["r1"]}, "复制完临时框拿掉,焦点与选区还回输入框"
    assert out["number"] == "42", "与原生一样先转成字符串"
    assert out["refused"]["name"] == "NotAllowedError" and "https" in out["refused"]["message"]
    assert out["broke"] == {"name": "Error", "message": "不让复制"}
    assert out["left"] == 0 and out["focus"] is True, "出错时临时框也拿掉"
    assert out["read"] == "undefined", "只补 writeText,读剪贴板照旧不提供"
    assert out["onProto"]
