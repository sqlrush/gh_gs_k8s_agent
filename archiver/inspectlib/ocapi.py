"""本机 opencode(1.18.27)会话接口的最小客户端。接口形状按 opencode 自己的 /doc 核对过(2026-12-11):

  GET  /session                    会话列表(含 time.created / time.updated、agent、parentID)
  GET  /session/{id}               单个会话;不存在回 404
  GET  /session/{id}/message       消息列表 [{info, parts}];助手消息 info.time.completed 有值即该步结束
  GET  /session/status             忙着的会话 {id: {type: busy|retry}};空闲的不在里面
  POST /session/{id}/abort         中止,回 true
  DELETE /session/{id}             删除,回 true;不存在回 404
  GET  /event                      SSE,每个事件一行 `data: {"type": …, "properties": {…}}`

opencode 设了 OPENCODE_SERVER_PASSWORD 时每个请求都要 HTTP Basic(opencode:<口令>);口令只放进请求头,不进日志。
"""
from __future__ import annotations

import base64
import http.client
import json
import urllib.parse
from typing import Any, Dict, Iterator, List, Optional, Tuple

DEFAULT_TIMEOUT_S = 10.0
EVENT_READ_TIMEOUT_S = 90.0        # opencode 每 30 秒左右发一次 server.heartbeat;超过这个时长没动静就当断线重连
INSPECTOR = "inspector"


class OpencodeError(RuntimeError):
    """opencode 不可达或回了意外的结果。原因写清楚,不带口令。"""


def basic_auth(password: str) -> str:
    return "Basic " + base64.b64encode(("opencode:%s" % password).encode("utf-8")).decode("ascii")


def read_password(env: Dict[str, str]) -> str:
    """opencode 的口令:OPENCODE_SERVER_PASSWORD_FILE 指向的文件优先(K8s 挂 Secret 文件时),其次环境变量。"""
    path = (env.get("OPENCODE_SERVER_PASSWORD_FILE") or "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
        except OSError as exc:
            raise OpencodeError("读不了口令文件 OPENCODE_SERVER_PASSWORD_FILE:%s" % exc.strerror) from exc
    return (env.get("OPENCODE_SERVER_PASSWORD") or "").strip()


class Client:
    def __init__(self, base_url: str, password: str = "", timeout: float = DEFAULT_TIMEOUT_S):
        parts = urllib.parse.urlsplit(base_url)
        if parts.scheme != "http" or not parts.hostname:
            raise ValueError("opencode 地址要写成 http://<主机>:<端口>,收到 %r" % base_url)
        self.host, self.port = parts.hostname, parts.port or 80
        self.password = password
        self.timeout = timeout

    def _headers(self, body: Optional[bytes]) -> Dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.password:
            headers["Authorization"] = basic_auth(self.password)
        if body is not None:
            headers["Content-Type"] = "application/json"
        return headers

    def request(self, method: str, path: str, payload: Any = None,
                timeout: Optional[float] = None) -> Tuple[int, Any]:
        """→ (状态码, 解析后的 JSON;空正文为 None)。连不上、读超时一律抛 OpencodeError。"""
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)
        try:
            conn.request(method, path, body=body, headers=self._headers(body))
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise OpencodeError("%s %s 失败:%s" % (method, path.split("?")[0], exc)) from exc
        finally:
            conn.close()
        if not raw.strip():
            return resp.status, None
        try:
            return resp.status, json.loads(raw.decode("utf-8"))
        except ValueError:
            return resp.status, raw.decode("utf-8", "replace")

    def _ok(self, method: str, path: str, payload: Any = None, timeout: Optional[float] = None,
            missing_ok: bool = False) -> Any:
        status, data = self.request(method, path, payload, timeout)
        if status == 404 and missing_ok:
            return None
        if status >= 400:
            raise OpencodeError("%s %s 回 HTTP %d" % (method, path.split("?")[0], status))
        return data

    @staticmethod
    def _sid(session_id: str) -> str:
        return urllib.parse.quote(str(session_id), safe="")

    def health(self) -> bool:
        try:
            data = self._ok("GET", "/global/health", timeout=3)
        except OpencodeError:
            return False
        return isinstance(data, dict) and data.get("healthy") is True

    def sessions(self) -> List[dict]:
        data = self._ok("GET", "/session")
        if not isinstance(data, list):
            raise OpencodeError("GET /session 回的不是列表")
        return [s for s in data if isinstance(s, dict)]

    def session(self, session_id: str) -> Optional[dict]:
        data = self._ok("GET", "/session/" + self._sid(session_id), missing_ok=True)
        return data if isinstance(data, dict) else None

    def messages(self, session_id: str) -> Optional[List[dict]]:
        data = self._ok("GET", "/session/%s/message" % self._sid(session_id), missing_ok=True)
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else None

    def busy(self) -> Dict[str, str]:
        """忙着的会话 → 状态类型(busy / retry)。"""
        data = self._ok("GET", "/session/status")
        if not isinstance(data, dict):
            return {}
        return {sid: str((st or {}).get("type") or "") for sid, st in data.items() if isinstance(st, dict)}

    def prompt(self, session_id: str, payload: Dict[str, Any]) -> bool:
        """POST /session/{id}/prompt_async:往会话里追加一条消息(不等回复)。受理(2xx)返回 True。"""
        status, _data = self.request("POST", "/session/%s/prompt_async" % self._sid(session_id), payload)
        return 200 <= status < 300

    def abort(self, session_id: str) -> bool:
        return self._ok("POST", "/session/%s/abort" % self._sid(session_id), missing_ok=True) is True

    def delete(self, session_id: str) -> bool:
        return self._ok("DELETE", "/session/" + self._sid(session_id), missing_ok=True) is True

    def events(self, read_timeout: float = EVENT_READ_TIMEOUT_S) -> Iterator[dict]:
        """订阅 /event,逐个产出事件对象。连接断开或读超时时抛 OpencodeError(调用方负责重连)。"""
        conn = http.client.HTTPConnection(self.host, self.port, timeout=read_timeout)
        try:
            headers = self._headers(None)
            headers["Accept"] = "text/event-stream"
            conn.request("GET", "/event", headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                raise OpencodeError("GET /event 回 HTTP %d" % resp.status)
            yield from iter_sse(resp)
        except (OSError, http.client.HTTPException) as exc:
            raise OpencodeError("事件流断开:%s" % exc) from exc
        finally:
            conn.close()
        raise OpencodeError("事件流被对端关闭")


def iter_sse(stream) -> Iterator[dict]:
    """SSE 字节流 → 事件对象。每个事件是一行或多行 `data:`,空行结束;解析不了的事件跳过。"""
    lines: List[str] = []
    while True:
        raw = stream.readline()
        if not raw:
            return
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line:
            if line.startswith("data:"):
                lines.append(line[5:].lstrip(" "))
            continue
        if lines:
            event = _parse_event("\n".join(lines))
            lines = []
            if event is not None:
                yield event


def _parse_event(text: str) -> Optional[dict]:
    try:
        event = json.loads(text)
    except ValueError:
        return None
    return event if isinstance(event, dict) and isinstance(event.get("type"), str) else None


def event_session(event: dict) -> str:
    """事件属于哪个会话:properties.sessionID,或 properties.info 里的 sessionID / 会话本身的 id。"""
    props = event.get("properties") if isinstance(event.get("properties"), dict) else {}
    if isinstance(props.get("sessionID"), str):
        return props["sessionID"]
    info = props.get("info") if isinstance(props.get("info"), dict) else {}
    if isinstance(info.get("sessionID"), str):
        return info["sessionID"]
    part = props.get("part") if isinstance(props.get("part"), dict) else {}
    if isinstance(part.get("sessionID"), str):
        return part["sessionID"]
    if event.get("type", "").startswith("session.") and isinstance(info.get("id"), str):
        return info["id"]
    return ""


def is_inspection(session: Optional[dict]) -> bool:
    """巡检会话:inspector 建的根会话(子会话不单独落盘;inspector 本来也没有子代理)。"""
    return bool(session) and session.get("agent") == INSPECTOR and not session.get("parentID")
