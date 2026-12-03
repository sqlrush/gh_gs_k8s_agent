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
