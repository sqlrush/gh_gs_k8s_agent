"""兼容补丁之二:没有彩色表情字体时,回答里的严重度等符号换成带底色的文字标签(v1.5.9,gateway/static/legacy-emoji.js)。

现场(2026-12-03 照片):Windows 7 上健康检查的严重度显示成「□告警」「□关注」「□健康」。要钉住的:
① 画布上画得出颜色的符号一个都不动(新浏览器零开销:不挂观察者);画不出的才换,只换画不出的那几个;
② 只换回答(markdown 区),代码块、行内代码、输入框、回答区外面不动;「🟠告警」并成一个标签不重复,「🟢健康度」不并;
③ 流式输出时 opencode 把标签还原成符号,观察者回调里再换回去,不会自己触发自己没完没了;
④ localStorage 能强制开、关;检测出错按「显示得了」处理(宁可不动);
⑤ 网关发出去的是两份脚本拼起来的那一份。
本机有 node 时把脚本放进 node 的 vm 里跑(没有 DOM:这里搭一个够用的假 DOM)。
"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from gateway import legacy  # noqa: E402

_NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(_NODE is None, reason="本机没有 node")

RED, ORANGE, YELLOW, GREEN = "\U0001F534", "\U0001F7E0", "\U0001F7E1", "\U0001F7E2"
CHECK, CROSS, WARN, INFO, STOP, VS16 = "✅", "❌", "⚠", "ℹ", "\U0001F6D1", "️"
ALL = [RED, ORANGE, YELLOW, GREEN, CHECK, CROSS, WARN, INFO + VS16, STOP]

# 假 DOM:元素 / 文字节点 / 片段,closest 认这里用到的几种选择器;改动记进一个队列,__flush() 当作微任务交给观察者
_HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const [script, cfgFile] = process.argv.slice(2);
const cfg = JSON.parse(fs.readFileSync(cfgFile, "utf8"));
const body = fs.readFileSync(0, "utf8");
const ctx = vm.createContext({ console: { warn() {}, log() {} }, URL, CFG: cfg });
vm.runInContext(`
globalThis.window = globalThis;
const queue = [], observers = [];
function rec(r) { queue.push(r); }
class Node { constructor(t) { this.nodeType = t; this.parentNode = null; }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === document.documentElement; }
  get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; } }
class Text extends Node { constructor(d) { super(3); this._d = String(d); }
  get data() { return this._d; } set data(v) { this._d = String(v); rec({ type: "characterData", target: this, addedNodes: [] }); }
  get textContent() { return this._d; } }
class Frag { constructor() { this.nodeType = 11; this.childNodes = []; }
  appendChild(n) { n.parentNode = this; this.childNodes.push(n); return n; } }
function take(n) { if (n.parentNode) n.parentNode.removeChild(n); }
function match1(el, s) {
  let m;
  if ((m = /^\\[([\\w-]+)(?:=([^\\]]+))?\\]$/.exec(s))) return m[2] === undefined ? m[1] in el.attrs : el.attrs[m[1]] === m[2];
  if (s[0] === ".") return (el.attrs.class || "").split(/\\s+/).includes(s.slice(1));
  return el.tagName === s.toUpperCase();
}
class Element extends Node {
  constructor(tag, attrs) { super(1); this.tagName = tag.toUpperCase(); this.attrs = Object.assign({}, attrs || {}); this.childNodes = []; this.style = {}; }
  setAttribute(k, v) { this.attrs[k] = String(v); } getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  get className() { return this.attrs.class || ""; } set className(v) { this.attrs.class = v; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) { this.childNodes.forEach((c) => { c.parentNode = null; }); this.childNodes = []; this.appendChild(new Text(v)); }
  appendChild(n) {
    const add = n.nodeType === 11 ? n.childNodes.splice(0) : [n];
    add.forEach((a) => { if (a.parentNode && a.parentNode !== n) take(a); a.parentNode = this; this.childNodes.push(a); });
    rec({ type: "childList", target: this, addedNodes: add }); return n;
  }
  removeChild(n) { this.childNodes.splice(this.childNodes.indexOf(n), 1); n.parentNode = null; rec({ type: "childList", target: this, addedNodes: [] }); return n; }
  replaceChild(n, old) {
    const add = n.nodeType === 11 ? n.childNodes.splice(0) : [n];
    add.forEach((a) => { a.parentNode = this; });
    this.childNodes.splice(this.childNodes.indexOf(old), 1, ...add); old.parentNode = null;
    rec({ type: "childList", target: this, addedNodes: add }); return old;
  }
  matches(sel) { return sel.split(",").some((s) => match1(this, s.trim())); }
  closest(sel) { let n = this; while (n && n.nodeType === 1) { if (n.matches(sel)) return n; n = n.parentNode; } return null; }
}
function canvas() {
  let drawn = "";
  const ctx = { fillText(t) { drawn = t; }, getImageData() {
    if (CFG.detect === "throw") throw new Error("画布被禁用");
    const d = new Uint8ClampedArray(32 * 32 * 4), ch = drawn.replace(/\\uFE0F/g, "");
    const color = CFG.color === "all" || (CFG.color || []).includes(ch);
    for (let i = 0; i < 40; i++) d.set(color ? [220, 30, 30, 255] : [0, 0, 0, 255], i * 4);
    calls.push(drawn); return { data: d }; } };
  return { width: 0, height: 0, getContext() { return CFG.detect === "nocontext" ? null : ctx; } };
}
const calls = [];
const html = new Element("html"), head = new Element("head"), bodyEl = new Element("body");
html.appendChild(head); html.appendChild(bodyEl);
globalThis.document = { documentElement: html, head, body: bodyEl, readyState: "complete", addEventListener() {},
  createElement: (t) => (t === "canvas" ? canvas() : new Element(t)), createTextNode: (t) => new Text(t),
  createDocumentFragment: () => new Frag(),
  createTreeWalker(root) { const out = []; (function walk(n) { (n.childNodes || []).forEach((c) => { if (c.nodeType === 3) out.push(c); else walk(c); }); })(root);
    let i = 0; return { nextNode: () => (i < out.length ? out[i++] : null) }; } };
globalThis.MutationObserver = class { constructor(cb) { this.cb = cb; } observe() { observers.push(this); }
  takeRecords() { return queue.splice(0); } };
globalThis.localStorage = { getItem: (k) => (k === "legacy-compat-emoji" ? CFG.force || null : null) };
queue.length = 0;
globalThis.__flush = () => { let rounds = 0; while (queue.length && rounds < 20) { const r = queue.splice(0); observers.forEach((o) => o.cb(r, o)); rounds++; } return rounds; };
globalThis.__h = (tag, attrs, ...kids) => { const e = new Element(tag, attrs); kids.forEach((k) => e.appendChild(typeof k === "string" ? new Text(k) : k)); return e; };
globalThis.__show = (n) => n.nodeType === 3 ? n.data : n.attrs.class === "legacy-compat-emoji"
  ? "[" + n.attrs["data-level"] + ":" + n.textContent + "]" : n.childNodes.map(__show).join("");
globalThis.__state = () => ({ observers: observers.length, calls: calls.slice(), emoji: window.__legacyCompat.emoji,
  errors: window.__legacyCompat.errors, styles: head.childNodes.filter((s) => s.attrs["data-legacy-compat"] === "emoji").length });
`, ctx);
vm.runInContext(fs.readFileSync(script, "utf8"), ctx, { filename: "legacy-compat.js" });
process.stdout.write(JSON.stringify(vm.runInContext("(() => {\n" + body + "\n})()", ctx)));
"""


def _run(tmp_path, body, **cfg):
    (tmp_path / "harness.js").write_text(_HARNESS, encoding="utf-8")
    (tmp_path / "script.js").write_bytes(legacy.script())
    (tmp_path / "cfg.json").write_text(json.dumps(cfg), encoding="utf-8")
    r = subprocess.run([_NODE, str(tmp_path / "harness.js"), str(tmp_path / "script.js"), str(tmp_path / "cfg.json")],
                       input=body, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# 一段回答(markdown 区)+ 回答区外的标题 + 输入框;返回 markdown 区与另外两处替换后的样子
_PAGE = """
const md = __h("div", { "data-component": "markdown" },
  __h("p", {}, "%(R)s严重 发现两处问题"),
  __h("table", {}, __h("tr", {}, __h("td", {}, "%(O)s告警"), __h("td", {}, "%(Y)s 关注"), __h("td", {}, "%(G)s健康度"))),
  __h("div", { "data-component": "markdown-code" }, __h("pre", {}, __h("code", {}, "-- %(R)s 代码块里不换"))),
  __h("p", {}, "行内 ", __h("code", {}, "%(C)s 行内代码"), " 不换"),
  __h("p", {}, "%(C)s 通过 %(X)s 失败 %(W)s%(V)s 注意 %(W)s 无默认 %(I)s%(V)s 说明 %(I)s 普通 %(S)s 停止"));
const title = __h("div", { class: "session-title" }, "%(R)s 回答区外面");
const editor = __h("div", { contenteditable: "true" }, "%(R)s 正在输入");
document.body.appendChild(md); document.body.appendChild(title); md.appendChild(editor);
const rounds = __flush();
return Object.assign(__state(), { md: md.childNodes.slice(0, 5).map(__show), title: __show(title), editor: __show(editor), rounds });
""" % {"R": RED, "O": ORANGE, "Y": YELLOW, "G": GREEN, "C": CHECK, "X": CROSS, "W": WARN, "I": INFO, "S": STOP, "V": VS16}


def test_browsers_that_draw_color_emoji_are_left_alone(tmp_path):
    out = _run(tmp_path, _PAGE, color="all")
    assert out["observers"] == 0 and out["styles"] == 0, "新浏览器上不挂观察者、不加样式"
    assert out["emoji"]["missing"] == [] and out["emoji"]["mode"] == "auto"
    assert out["md"][0] == RED + "严重 发现两处问题" and out["title"].startswith(RED)
    assert len(out["calls"]) == len(ALL) and all(c.endswith(VS16) for c in out["calls"]), "每个符号按表情(带 FE0F)画一次"


def test_without_color_emoji_answers_get_colored_labels_and_code_stays(tmp_path):
    out = _run(tmp_path, _PAGE, color=[])
    assert out["emoji"]["missing"] == ALL and out["observers"] == 1 and out["styles"] == 1
    md = out["md"]
    assert md[0] == "[red:严重] 发现两处问题", "「🔴严重」并成一个标签"
    assert md[1] == "[orange:告警][yellow:关注][green:健康]健康度", "隔一个空格也并;「健康度」不并"
    assert md[2] == "-- %s 代码块里不换" % RED
    assert md[3] == "行内 %s 行内代码 不换" % CHECK
    assert md[4] == "[green:√] 通过 [red:×] 失败 [orange:!] 注意 [orange:!] 无默认 [blue:i] 说明 %s 普通 [red:停] 停止" % INFO, \
        "⚠ 带不带 FE0F 都换;ℹ 只在带 FE0F 时才是表情"
    assert out["title"].startswith(RED) and out["editor"].startswith(RED), "回答区外面、输入框不动"
    assert out["emoji"]["replaced"] == 10 and out["errors"] == []
    assert out["rounds"] <= 2, "换完丢掉自己引起的记录,不会自己触发自己"


def test_only_the_symbols_that_cannot_be_drawn_are_replaced(tmp_path):
    out = _run(tmp_path, _PAGE, color=[RED, YELLOW, GREEN, CHECK, CROSS, WARN, INFO, STOP])
    assert out["emoji"]["missing"] == [ORANGE], "比如老的彩色表情字体里没有 Unicode 12 的橙色圆"
    assert out["md"][0].startswith(RED) and out["md"][1] == "[orange:告警]%s 关注%s健康度" % (YELLOW, GREEN)


def test_streaming_updates_that_restore_the_symbol_are_replaced_again(tmp_path):
    body = """
    const p = __h("p", {}, "等待");
    const md = __h("div", { "data-component": "markdown" }, p);
    document.body.appendChild(md); __flush();
    p.childNodes[0].data = "%(O)s告警 第一段";                     // 流式:文字节点改了内容
    __flush();
    const first = __show(p);
    p.replaceChild(document.createTextNode("%(O)s告警 第一段,%(R)s严重 第二段"), p.childNodes[0]);   // 比对更新:标签被换回原文
    p.childNodes.slice(1).forEach((n) => p.removeChild(n));
    const rounds = __flush();
    p.appendChild(document.createTextNode(" 追加 %(G)s"));          // 新加的文字节点
    __flush();
    return Object.assign(__state(), { first, second: __show(p), rounds });
    """ % {"O": ORANGE, "R": RED, "G": GREEN}
    out = _run(tmp_path, body, color=[])
    assert out["first"] == "[orange:告警] 第一段"
    assert out["second"] == "[orange:告警] 第一段,[red:严重] 第二段 追加 [green:健康]"
    assert out["rounds"] <= 2 and out["emoji"]["replaced"] == 4


@pytest.mark.parametrize("force,color,want_missing", [("on", "all", ALL), ("off", [], [])])
def test_local_storage_can_force_it_on_or_off(tmp_path, force, color, want_missing):
    out = _run(tmp_path, _PAGE, color=color, force=force)
    assert out["emoji"]["mode"] == force and out["emoji"]["missing"] == want_missing
    assert out["md"][0] == ("[red:严重] 发现两处问题" if force == "on" else RED + "严重 发现两处问题")
    if force == "on":
        assert out["calls"] == [], "强制开时不用检测"


@pytest.mark.parametrize("detect,errors", [("nocontext", 0), ("throw", 9)])
def test_when_detection_fails_nothing_is_replaced(tmp_path, detect, errors):
    out = _run(tmp_path, _PAGE, color=[], detect=detect)
    assert out["emoji"]["missing"] == [] and out["observers"] == 0 and out["md"][0].startswith(RED)
    assert len(out["errors"]) == errors, "读不了像素的记进 __legacyCompat.errors,便于排查"


def test_the_gateway_serves_both_files_as_one_script(tmp_path):
    js = legacy.script().decode("utf-8")
    compat, emoji = (_ROOT / "gateway" / "static" / "legacy-compat.js"), (_ROOT / "gateway" / "static" / "legacy-emoji.js")
    assert js.index("color-mix") < js.index("legacy-compat-emoji"), "兼容补丁在前,表情符号在后"
    assert js == compat.read_text(encoding="utf-8").rstrip("\n") + "\n" + emoji.read_text(encoding="utf-8").rstrip("\n") + "\n"
    (tmp_path / "all.js").write_text(js, encoding="utf-8")
    r = subprocess.run([_NODE, "--check", str(tmp_path / "all.js")], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
