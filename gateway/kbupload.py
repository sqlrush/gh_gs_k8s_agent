"""界面上传的网关这一半(2026-12-01,v1.5.6):把管理员电脑上的文件传进本人导入环境的知识库收件目录。

    GET  /kb-import/upload                       上传页(多文件、拖拽、进度)
    POST /kb-import/upload/begin                 {"name", "size"} → 本人导入环境 4095 的 /upload/begin(docker/clipd.py)
    POST /kb-import/upload/piece?id=&offset=     一片原始字节 → /upload/piece;收满时回沙箱内的完整路径
    GET  /__agent/kb-upload-button.js            导入环境对话页上的「上传文件」按钮(网关转发导入环境的对话页时注入引用)

现场(2026-12-01,鲲鹏 Fuyao 沙箱):模型让用户「通过界面上传到 /data/kb/inbox/uploads」,可产品里没有这个入口 ——
原设计是平台把文件直接写进 NAS 的 kb/inbox/uploads,Fuyao 沙箱里的知识库是本地副本,写进 NAS 的进不去;
opencode 对话框的「+」只是给消息附图片 / PDF,不落盘。这里给两种模式一个行为一致的入口,同剪藏一样转给导入环境的 4095。

- **只给知识库管理员**(与 /kb-import 同一套身份校验);**不看 KB_CLIP_ORIGINS**:剪藏关着也能上传。
- 只认上传页自己发的请求:要带 X-KB-Upload 头,begin 是 JSON、piece 是 application/octet-stream ——
  跨站页面这样发会先触发预检,网关不答预检,浏览器就不发;浏览器带了 Sec-Fetch-Site 的,还要是 same-origin。
- **分片**而不是一个请求传整个文件:网关单请求上限 64 MB(server._MAX_BODY),上游统一认证 / WAF 也可能限请求体;
  每片最多 16 MB,网关读进内存再转(内存占用有界),导入环境按顺序追加,收满才出现正式文件。
"""
from __future__ import annotations

import json
import pathlib
import re
import secrets
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from . import identity as idt
from . import importenv
from . import kbupload_pages as pages
from . import proxy

PATHS = frozenset({pages.PAGE_PATH, pages.BEGIN_PATH, pages.PIECE_PATH})
BUTTON_TAG = ('<script src="%s"></script>' % pages.BUTTON_PATH).encode("ascii")
BEGIN_CAP = 64 * 1024
NAME_CAP = 1000
UPSTREAM = {pages.BEGIN_PATH: "/upload/begin", pages.PIECE_PATH: "/upload/piece"}
_ID_RE = re.compile(r"[0-9a-f]{32}")
_BUTTON_FILE = pathlib.Path(__file__).with_name("static") / "kb-upload-button.js"
_button_cache: Optional[bytes] = None
OLD_RECEIVER = ("您的导入环境版本较旧,还不支持界面上传:请平台把导入镜像升级到 v1.5.6 及以上,并重建一次导入环境")
UNREACHABLE = ("连不上您导入环境里的上传接收服务,请稍后再试;一直这样请联系平台(导入镜像要 v1.5.6 及以上,"
               "升级后导入环境要重建一次)")


def handles(path: str) -> bool:
    return path == pages.BUTTON_PATH or path.rstrip("/") in PATHS


def button_script() -> bytes:
    """按钮脚本(读一次缓存)。文件随网关镜像发布,读不到说明镜像不完整,让它报错。"""
    global _button_cache
    if _button_cache is None:
        _button_cache = _BUTTON_FILE.read_bytes()
    return _button_cache


def handle(h, who: idt.Identity, path: str) -> None:
    """h 是 server._Handler;身份已经校验过(代理入口那一层)。"""
    path = path if path == pages.BUTTON_PATH else path.rstrip("/")
    api = path in UPSTREAM
    if not h.app.is_kb_admin(who):
        msg = "您不是知识库管理员,上传到知识库收件目录只对知识库管理员开放。"
        h.close_connection = True                       # 请求体没读,这条连接不能再用
        return _reject(h, 403, msg) if api else h._text(403, msg)
    if api:
        return _api(h, who, path)
    if h.command not in ("GET", "HEAD"):
        return h._text(405, "这个地址只能打开,不能提交")
    if path == pages.BUTTON_PATH:
        return _send(h, button_script(), "text/javascript; charset=utf-8", {"Cache-Control": "no-cache",
                                                                            "X-Content-Type-Options": "nosniff"})
    nonce = secrets.token_urlsafe(16)
    return _send(h, pages.upload_page(nonce), "text/html; charset=utf-8", pages.headers(nonce))


def _send(h, body: bytes, ctype: str, extra) -> None:
    h.send_response(200)
    h.send_header("Content-Type", ctype)
    for k, v in extra.items():
        h.send_header(k, v)
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(body)


def _reject(h, code: int, msg: str, **extra) -> None:
    return h._json(code, dict(extra, error=msg), no_store=True)


def _api(h, who: idt.Identity, path: str) -> None:
    h.close_connection = True                           # 读完请求体之前拒收的,这条连接不能再用(剩下的字节不能当下一个请求)
    if h.command != "POST":
        return _reject(h, 405, "只收 POST")
    begin = path == pages.BEGIN_PATH
    site = (h.headers.get("Sec-Fetch-Site") or "same-origin").lower()
    ctype = (h.headers.get("Content-Type") or "").lower()
    if (h.headers.get("X-KB-Upload") != "1" or site != "same-origin"
            or not ctype.startswith("application/json" if begin else "application/octet-stream")):
        return _reject(h, 403, "只接受上传页自己发来的请求")
    try:
        n = int(h.headers.get("Content-Length") or 0)
    except ValueError:
        n = -1
    cap = BEGIN_CAP if begin else pages.PIECE_CAP
    if n <= 0 or n > cap:
        return _reject(h, 413 if n > cap else 400, "分片太大" if n > cap else "请求体是空的")
    body = h.rfile.read(n)
    h.close_connection = False
    if begin:
        (up_body, err), query = _begin_body(body), ""
    else:
        up_body, (query, err) = body, _piece_query(h.path)
    if err:
        return _reject(h, 400, err)
    where = importenv.locate(h, who, "上传", "请稍后重新上传")
    if where is None:
        return
    ctype_up = "application/json" if begin else "application/octet-stream"
    return _forward(h, who, where, UPSTREAM[path] + query, up_body, ctype_up)


def _begin_body(body: bytes) -> Tuple[bytes, str]:
    """begin 的请求体只认 name 与 size,重新序列化后再转(不把多余的键带进导入环境)。→ (转发的请求体, 不合格的原因)"""
    try:
        req = json.loads(body)
    except ValueError:
        return b"", "请求体不是 JSON"
    if not isinstance(req, dict):
        return b"", "请求体不是 JSON 对象"
    name, size = req.get("name"), req.get("size")
    if not isinstance(name, str) or not name.strip() or len(name) > NAME_CAP:
        return b"", "文件名不对"
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return b"", "文件大小不对"
    return json.dumps({"name": name, "size": size}, ensure_ascii=False).encode("utf-8"), ""


def _piece_query(raw_path: str) -> Tuple[str, str]:
    """→ (转发用的查询串, 不合格的原因)。只转校验过的 id 与 offset。"""
    q = parse_qs(urlsplit(raw_path).query)
    upload_id = (q.get("id") or [""])[0]
    try:
        offset = int((q.get("offset") or [""])[0])
    except ValueError:
        return "", "offset 不对"
    if not _ID_RE.fullmatch(upload_id) or offset < 0:
        return "", "上传编号或位置不对"
    return "?id=%s&offset=%d" % (upload_id, offset), ""


def _forward(h, who: idt.Identity, where: importenv.Where, path: str, body: bytes, ctype: str) -> None:
    headers: List[Tuple[str, str]] = [("Content-Type", ctype), ("Authorization", proxy.basic_auth(where.password)),
                                      ("X-Forwarded-User", who.user_id)]
    try:
        resp = proxy.Upstream(where.host, importenv.RECEIVER_PORT).send("POST", path, headers, body)
        data = resp.read()
        status = resp.status
        resp.close()
    except OSError as exc:
        h.app.log("上传:转给 %s 的导入环境失败:%s" % (who.user_id, exc))
        return _reject(h, 502, UNREACHABLE)
    try:
        out = json.loads(data)
        if not isinstance(out, dict):
            raise ValueError
    except ValueError:
        h.app.log("上传:%s 的上传接收回了 %d,内容不是 JSON" % (who.user_id, status))
        return _reject(h, 502, "导入环境的上传接收回的内容看不懂,请联系平台")
    if status == 404:
        h.app.log("上传:%s 的导入环境没有上传接口(导入镜像早于 v1.5.6)" % who.user_id)
        return _reject(h, 502, OLD_RECEIVER)
    if status != 200:
        h.app.log("上传:%s 被导入环境拒收(%d):%s" % (who.user_id, status, out.get("error")))
        extra = {"received": out["received"]} if isinstance(out.get("received"), int) else {}
        return _reject(h, status if 400 <= status < 600 else 502, str(out.get("error") or "导入环境拒收"), **extra)
    importenv.note_activity(h, who, where)
    if out.get("done"):
        h.app.log("上传:%s → %s(%s 字节)" % (who.user_id, out.get("path"), out.get("bytes")))
    return h._json(200, out, no_store=True)
