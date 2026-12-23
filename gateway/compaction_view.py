"""对话页不显示压缩摘要(v1.5.9):转发对话页时注入 static/compaction-view.js 的引用,脚本由网关自己出。

会话较长时 opencode 把较早的部分压缩成摘要,网页在「会话已压缩」分隔线下面把摘要当成一段助手回复显示。摘要是给模型看的,
脚本把它藏起来,分隔线保留;认不出(opencode 改版)就什么都不做。认法与实测见脚本开头的注释。

压缩后 opencode 原本还会插一条英文的「Continue if you have next steps…」自动续跑:网页本来就不显示这条合成消息,
答完后的续跑也已由镜像里的插件关掉(docker/opencode-plugins/no-autocontinue.js),这里不用管。

注入的位置、条件与老浏览器兼容补丁相同(gateway/legacy.py 的 ``inject``:只改对话路由上 GET 200 的未压缩 HTML,
同源外链,CSP 不动),诊断环境与导入环境的对话页都插。关:``GATEWAY_HIDE_COMPACTION_SUMMARY=0``(默认开)。
"""
from __future__ import annotations

import pathlib
from typing import Optional

SCRIPT_PATH = "/__agent/compaction-view.js"
TAG = ('<script src="%s"></script>' % SCRIPT_PATH).encode("ascii")
_SCRIPT_FILE = pathlib.Path(__file__).with_name("static") / "compaction-view.js"
_script_cache: Optional[bytes] = None


def script() -> bytes:
    """脚本内容(读一次缓存)。文件随网关镜像发布,读不到说明镜像不完整,让它报错。"""
    global _script_cache
    if _script_cache is None:
        # SDK 嵌入方可复用历史记录和文本下载逻辑，原生网页不自动触发导出。
        _script_cache = _SCRIPT_FILE.read_bytes() + b"\n" + _SCRIPT_FILE.with_name("answer-history.js").read_bytes()
    return _script_cache
