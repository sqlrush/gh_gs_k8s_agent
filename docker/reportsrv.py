#!/usr/bin/env python3
"""报告只读端口(4097):本人 reports/ 目录的只读静态服务,大盘经网关按工号读它。

由 podctl serve-reports 拉起(入口不变);1.7.0 从 podctl.py 拆出来单独成文件,podctl 仍以同名导出
make_reports_server(子命令与单测都从 podctl 取)。只用标准库;知识库目录的两个模块按需 import。
"""
from __future__ import annotations

import json
import os
import pathlib
from typing import Optional


_REPORT_TYPES = {".json": "application/json; charset=utf-8",
                 ".jsonl": "application/x-ndjson; charset=utf-8",
                 ".html": "text/html; charset=utf-8"}


def make_reports_server(root: pathlib.Path, port: int, user_id: str = "", kb_dir: Optional[pathlib.Path] = None,
                        token: str = ""):
    """本人 reports/ 目录的只读静态服务(4097),大盘经网关按工号读它。

    **只做三件事以外的一律 404**:GET、本目录之内、三种后缀。它和 opencode 同一个 Pod,
    但不共用端口 —— opencode 的 API 有口令,这个端口的鉴权靠网关只把本人的请求路由过来。
    唯一不是文件的路径是 /whoami.json:回 GSDB_USER_ID(平台按 Pod 注入),大盘侧栏显示工号用。
    不从目录里读 —— 目录里的东西用户自己能改,工号不能让他改。
    /kb/health.json 给了 kb_dir 时也不是原样给文件:本人那份与共享知识库 index/health.json 取较新的(见 _kb_health)。
    另一条不是文件的路径是 /_kb/catalog.json:大盘知识库页签的目录,由 kbcatalog 从共享知识库现读现算
    (只读案例 / 现行条款 / 已确认的边,不读收件目录与原件)。没给 kb_dir 就没有这条路。
    「目录」页签按渐进式披露一层层取(kboutline,2026-10-25):/_kb/outline.json(L0 + L1)、
    /_kb/list.json(L1 下钻,分页)、/_kb/item/<ID>.json(L2)、/_kb/evidence/<ID>.json(L3;本行条目只给出处,不给原件)。
    知识库里的文件本身不能经这个端口直接取 —— 只端算好的目录。

    token 非空时(固定池化,2026-10-23)每个请求都要带 `Authorization: Bearer <token>`,否则 401:
    同一个 Pod 的 8 个槽位共用 localhost,只靠「网关只把本人的请求路由过来」挡不住同 Pod 的别人。
    令牌每次绑定 / 恢复都换,由网关注入,不到浏览器。
    """
    import http.server
    import posixpath
    import socketserver
    import urllib.parse
    root = pathlib.Path(root).resolve()
    catalog = None
    outline = None
    if kb_dir is not None:
        # 同目录的 kbcatalog.py / kboutline.py;不给 kb_dir 时连 import 都不做(注释单独一行:镜像内容守卫按整行匹配 import)
        import kbcatalog
        import kboutline
        catalog = kbcatalog.Cached(pathlib.Path(kb_dir))
        outline = kboutline.Outline(pathlib.Path(kb_dir))

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):          # 不打访问日志:每次刷新大盘都是几条请求
            pass

        def do_GET(self):
            if token:
                import hmac
                got = self.headers.get("Authorization") or ""
                if not hmac.compare_digest(got.encode("utf-8"), ("Bearer " + token).encode("utf-8")):
                    return self._status(401)
            rel = posixpath.normpath(urllib.parse.unquote(self.path.split("?", 1)[0])).lstrip("/")
            if rel.startswith("_kb/") and rel != "_kb/catalog.json" and outline is not None:
                return self._outline(rel)
            if rel == "_kb/catalog.json" and catalog is not None:
                try:
                    data = json.dumps(kbcatalog.with_sync(catalog.get()), ensure_ascii=False).encode("utf-8")
                except Exception as exc:        # noqa: BLE001  知识库文件坏了也只影响这一页
                    data = json.dumps({"attached": False, "reason": "知识库目录读取失败:%s" % exc}, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", _REPORT_TYPES[".json"])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if rel == "kb/health.json" and kb_dir is not None:
                return self._kb_health()
            if rel == "whoami.json":
                data = json.dumps({"user_id": user_id}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", _REPORT_TYPES[".json"])
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            target = (root / rel).resolve() if rel else root
            ctype = _REPORT_TYPES.get(target.suffix)
            if (not rel or ctype is None or not str(target).startswith(str(root) + os.sep)
                    or not target.is_file()):
                return self._status(404)
            try:
                data = target.read_bytes()
            except OSError:
                return self._status(404)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _kb_health(self):
            """知识库状态:本人那份与共享知识库 index/health.json 取较新的(2026-11-03)。

            管理员在导入环境查的状态,本人那份写进了 admins/<工号>/reports,诊断环境这里读不到;共享那份由导入环境的
            kb.py health 写。共享那份的「可写」是导入环境的,这里按本端口所在环境改写(诊断环境的知识库是只读挂载)。"""
            cands = []
            for src, path in (("personal", root / "kb" / "health.json"), ("shared", pathlib.Path(kb_dir) / "index" / "health.json")):
                try:
                    cands.append((path.stat().st_mtime, src, path))
                except OSError:
                    pass
            if not cands:
                return self._status(404)
            _mtime, src, path = max(cands)
            try:
                obj = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return self._status(404)
            if src == "shared":
                obj["readonly"] = not os.access(str(kb_dir), os.W_OK)
            obj["source"] = src
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", _REPORT_TYPES[".json"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _outline(self, rel: str):
            """「目录」页签的四条路;ID 只在目录里查,不拼路径。"""
            import re
            query = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            arg = lambda k, d="": (query.get(k) or [d])[0]                       # noqa: E731
            try:
                if rel == "_kb/outline.json":
                    obj = outline.outline()
                elif rel == "_kb/list.json":
                    obj = outline.list(docset=arg("docset"), path=arg("path"), topic=arg("topic"),
                                       offset=int(arg("offset", "0") or 0), limit=int(arg("limit", "100") or 100))
                else:
                    m = re.fullmatch(r"_kb/(item|evidence)/(.+)\.json", rel)
                    obj = (outline.item(m.group(2)) if m.group(1) == "item" else outline.evidence(m.group(2))) if m else None
                    if obj is None:
                        return self._status(404)
            except (ValueError, OSError) as exc:
                obj = {"error": str(exc)}
            except Exception as exc:            # noqa: BLE001  知识库文件坏了也只影响这一页
                obj = {"attached": False, "reason": "知识库目录读取失败:%s" % exc}
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", _REPORT_TYPES[".json"])
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _status(self, code: int):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            self._status(405)

        do_PUT = do_DELETE = do_PATCH = do_POST

    class ReportsServer(http.server.ThreadingHTTPServer):
        def server_bind(self):
            # 这里只按绑定地址提供静态文件。HTTPServer 默认会在开始监听前反查主机名，
            # 无 DNS 的节点有时要等 30 秒，超过槽位就绪时限。
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = self.server_address[:2]

    srv = ReportsServer(("0.0.0.0", port), H)
    srv.daemon_threads = True
    return srv
