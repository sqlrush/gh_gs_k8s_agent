"""对话页不显示压缩摘要(v1.5.9,gateway/compaction_view.py + static/compaction-view.js)。

opencode 把较早的对话压缩成摘要后,网页在「会话已压缩」分隔线下面把摘要当成一段助手回复显示。网关转发对话页时注入
一段同源脚本把摘要藏起来、分隔线保留。要钉住的:
① 认法只用 opencode 1.18.27 网页里的语义属性(分隔线行 + compaction-part,摘要行 data-message-id 与分隔线相同),
   两样都对上才藏;对不上(opencode 改版)什么都不做 —— 退化成摘要重新显示,不会藏掉别的内容;
② 只藏加了标记的行,分隔线本身不碰;自己加的标记不在监听名单里,不会自激;
③ 同源外链引用(opencode 的 CSP 拦内联脚本)。
真浏览器里的效果(虚拟列表重新量高、后面的回答上移、不留空白)用无头 Chrome 对 1.18.27 实测过,见 compaction_view.py。
"""
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from gateway import compaction_view  # noqa: E402

JS = compaction_view.script().decode("utf-8")
CODE = re.sub(r"/\*.*?\*/", "", JS, flags=re.S)                 # 去掉块注释,只看代码
MARK = re.search(r'var MARK = "([^"]+)"', CODE).group(1)


def test_the_reference_is_a_same_origin_external_script():
    assert compaction_view.TAG == b'<script src="/__agent/compaction-view.js"></script>'
    assert compaction_view.SCRIPT_PATH.startswith("/__agent/")


def test_it_recognises_the_summary_only_by_the_divider_and_the_shared_message_id():
    for sel in ('[data-timeline-row="TurnDivider"][data-message-id]', '[data-component="compaction-part"]',
                '[data-timeline-row="AssistantPart"][data-message-id]'):
        assert sel in CODE, sel
    assert 'ids[row.getAttribute("data-message-id")] === true' in CODE, "摘要行要与某条分隔线同一个消息 id 才算"
    assert "Object.create(null)" in CODE, "按消息 id 查表,不让原型上的键混进来"


def test_only_marked_rows_are_hidden_and_the_divider_stays():
    rules = re.findall(r'textContent = "([^"]*)"\s*\+?\s*([^;]*);', CODE)
    css = "".join(a + b for a, b in rules)
    assert "display:none" in css and "MARK" in css
    assert "TurnDivider" not in css and "compaction-part" not in css, "分隔线不藏"
    assert CODE.count("display:none") == 1


def test_rows_are_re_evaluated_when_reused_and_the_marker_does_not_trigger_itself():
    assert "row.removeAttribute(MARK)" in CODE, "虚拟列表复用的行不再匹配时要去掉标记"
    m = re.search(r"attributeFilter:\s*\[([^\]]*)\]", CODE)
    assert m and '"data-message-id"' in m.group(1) and MARK not in m.group(1)
    assert "requestAnimationFrame" in CODE, "流式输出时变化频繁,合并到下一帧再判"


# ---------------------------------------------------------------- 经网关(导入环境、按需建 Pod 两条路径见
# test_kbupload_units 与 test_legacy_units 里更新过的期望值:都带上了这条引用)

import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

import pytest  # noqa: E402

from gateway import config as gwconfig  # noqa: E402
from gateway import legacy  # noqa: E402
from gateway.tests.test_legacy_units import CHAT_TAGS, INDEX, SECRET, _gateway, _get, gw  # noqa: E402,F401


def _close(servers):
    for s in servers:
        s.shutdown()
        s.server_close()


def test_chat_pages_get_the_reference_right_after_the_compat_patch(gw):  # noqa: F811
    code, _h, body = _get(gw, "/")
    assert code == 200 and body == legacy.inject(INDEX, CHAT_TAGS)
    assert body.index(legacy.TAG) < body.index(compaction_view.TAG) < body.index(b"<head>")


@pytest.mark.parametrize("path", ["/api", "/event", "/reports/x.html"])
def test_apis_event_streams_and_report_pages_are_not_touched(gw, path):  # noqa: F811
    _c, _h, body = _get(gw, path)
    assert compaction_view.TAG not in body


def test_the_gateway_serves_the_script_itself(gw):  # noqa: F811
    code, headers, body = _get(gw, compaction_view.SCRIPT_PATH)
    assert code == 200 and body == compaction_view.script()
    assert headers["Content-Type"].startswith("text/javascript") and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "no-cache"
    code, _h, body = _get(gw, compaction_view.SCRIPT_PATH, method="HEAD")
    assert code == 200 and body == b""


def test_the_script_still_needs_a_trusted_request():
    base, servers = _gateway()
    try:
        r = urllib.request.Request(base + compaction_view.SCRIPT_PATH, headers={"X-Agent-User": "u1234"})
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(r, timeout=10)
        assert ei.value.code == 403
    finally:
        _close(servers)


def test_it_can_be_switched_off_on_its_own():
    base, servers = _gateway({"GATEWAY_HIDE_COMPACTION_SUMMARY": "0"})
    try:
        _c, _h, body = _get(base, "/")
        assert body == legacy.inject(INDEX) and compaction_view.TAG not in body, "兼容补丁照常,摘要那条不插"
        _c, _h, body = _get(base, compaction_view.SCRIPT_PATH)
        assert body == legacy.inject(INDEX), "关掉后这个路径不归网关,照常转给 opencode"
    finally:
        _close(servers)


def test_config_defaults_on_and_rejects_a_typo():
    base = {"GATEWAY_NAMESPACE": "ns", "GATEWAY_IMAGE_TAG": "t", "GATEWAY_TRUST_SECRET": SECRET}
    assert gwconfig.load(base).hide_compaction_summary is True
    assert gwconfig.load(dict(base, GATEWAY_HIDE_COMPACTION_SUMMARY="0")).hide_compaction_summary is False
    with pytest.raises(gwconfig.ConfigError):
        gwconfig.load(dict(base, GATEWAY_HIDE_COMPACTION_SUMMARY="off"))


def test_history_and_export_keep_only_real_dialogue_and_status(tmp_path):
    """SDK 消息里即使压缩和排队交错，展示和下载也不混入机器指令或工具读数。"""
    import shutil
    import subprocess
    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行网关脚本")
    case = tmp_path / "history.cjs"
    case.write_text("""
const assert = require('node:assert/strict')
const window = {}, document = {readyState: "loading", addEventListener(){}};
""" + JS + r"""
const h = window.GsdbHistory
const message = (role,id,text,meta={},extra={}) => ({
  info:{role,id,sessionID:"s", ...meta},parts:[{type:"text",text,...extra}]
})
const ask = (id, text, extra) => message("user",id,text,{},extra)
const say = (id, parentID, text, finish, error) => message("assistant",id,text,{parentID,finish,error})
const raw = [
  ask("q","昨天有长事务吗"), say("r","q","内部进度","tool-calls"),
  message("user","c","隐藏",{},{type:"compaction"}),
  message("assistant","s","内部摘要",{summary:true,finish:"stop",parentID:"c"}),
  ask("a","Continue if",{synthetic:true,metadata:{compaction_continue:true}}),
  say("r2","a",'<font color="#ff0000">至少 300 秒</font>，未确认结束。',"stop"),
  ask("q2","Continue if"),ask("q3","下一问"),
  say("r3","q2","中途输出",undefined,{name:"MessageAbortedError",data:{message:"私有细节"}}),
  say("r4","q3","截断","length"),ask("q4","第四问"),
  say("r5","q4","工具进度","tool-calls"),ask("q5","第五问"),
  say("r6","q5","核对完成","stop"),
  message("user","last","已压缩",{},{type:"compaction"})
]
raw[4].parts.push({type:"text",text:"机器补充",metadata:{compaction_continue:true}})
raw[5].parts.push({type:"reasoning",text:"推理"},{type:"tool",text:"密钥"},{type:"text",text:"忽略",ignored:true})
const before = JSON.stringify(raw)
const turns = h.turns(raw), text=h.text(raw)
assert.deepEqual(turns.map(t=>t.status),["已完成","已中止","未完成","未完成","已完成"])
assert.equal(turns[0].answer,"至少 300 秒，未确认结束。")
assert.equal(turns[1].question,"Continue if")
assert.equal(text.split("Continue if").length,2)
assert.ok(text.includes("已中止") && text.includes("未完成") && text.trim().endsWith("核对完成"))
assert.doesNotMatch(text,/机器补充|私有细节|内部|工具进度|推理|密钥|忽略|font|截断|中途输出/)
assert.equal(JSON.stringify(raw),before)
assert.throws(()=>h.text([...raw, {info:{role:"user",sessionID:"foreign"},parts:[]}]))
assert.equal(h.turns([ask("z","新问题")])[0].status,"未完成")
assert.equal(h.turns([ask("q","示例"),say("r","q",'`<font color="red">示例</font>`',"stop")])[0].answer,
             '`<font color="red">示例</font>`')
""", encoding="utf-8")
    subprocess.run([node, str(case)], check=True, capture_output=True)
