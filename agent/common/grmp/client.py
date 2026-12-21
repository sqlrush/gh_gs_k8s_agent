"""中间件路径：走 GRMP 的两个 HTTP 接口访问数据库。

调用链与 agent 在现场环境必须做的事完全一致：
    查命令清单 → 按 cmd_name 匹配逻辑名 → 取 id → invoke

**不硬编码 id**：脚本 ID 是环境相关数据。硬编码的失败方式极其隐蔽 ——
换环境后 ID 依然存在，指向另一条脚本，执行成功、结果无关、不报错。

响应解析上有两条不能省的校验（规范说明 §9）：
  接口一判成功看 code，接口二判成功看 status 且 result 必须存在。
  只判 HTTP 200 会把业务错误当成成功；只取 result.data 会把执行失败
  读成「查询结果为空」。
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import api_call, ops_cache, paths, proxy, routing, timing, userid
from .api_entry import ApiEntry
from .errors import (ApiError, ApiNotEnabled, ApiTimeout, GrmpError,  # noqa: F401  GrmpError 照旧可从这里导入
                     QueryError, TIMEOUT_PREFIX)
from .hints import with_hint
from .params import to_typed_param_value
from ..config import state_dir
from ..reports import redact

_ERROR_BODY_MAX = 4000   # 4xx/5xx 响应体最多读这么多字节:够装一条 JDBC 报错,不够装一个页面

# 给用户看的报错不带中间件地址、接口路径前缀与实例 ID(红线第 5 条;2026-11-12 本行要求界面上不出现报错原文)。
# 原文照旧有用 —— 09-14 现场「中间件换地址后老会话打旧地址」排查第一眼要看地址 —— 所以原文写进本机诊断日志,
# 报错末尾带「详情编号」,按编号在日志里查。
ERROR_LOG = os.path.join("logs", "grmp-errors.log")
_ERROR_LOG_MAX = 1 << 20
_INSTANCE_ID = re.compile(r"[,，]?\s*instanceId\s*[:：=]\s*[\w-]+", re.I)


def _log_raw(raw: str) -> str:
    """原文进本机诊断日志,返回详情编号;写不了(只读盘、权限)就返回空串,不影响取数主流程。
    设了状态目录(GSDB_HOME / GDAA_HOME,容器里都设)时写;没设时看默认状态目录(技能目录下的 common/)在不在 ——
    本行技能包不设 GSDB_HOME,状态就在那里(2026-11-12 回归:原先这时不写,详情编号与原文都没了);
    开发机与单测上默认目录不存在,不往别处落文件。"""
    if not (os.environ.get("GSDB_HOME") or os.environ.get("GDAA_HOME") or state_dir().is_dir()):
        return ""
    eid = "E-" + secrets.token_hex(3).upper()
    try:
        path = state_dir() / ERROR_LOG
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _ERROR_LOG_MAX:
            path.replace(path.with_name(path.name + ".1"))
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("%s %s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), eid, raw.replace("\n", " | ")))
        os.chmod(path, 0o600)
    except OSError:
        return ""
    return eid


def user_error(shown: str, raw: Optional[str] = None) -> str:
    """给用户看的报错:按原文配人话提示(提示认的是原文),再隐去地址 / 接口路径 / 实例 ID,原文进日志带编号。

    shown 是给用户看的那句(不含地址与路径);raw 是完整原文(默认同 shown)。"""
    raw = shown if raw is None else raw
    hinted = with_hint(shown)
    text = _INSTANCE_ID.sub("", redact(hinted))
    eid = _log_raw(raw)
    return text + ("(详情编号 %s,完整原文见本机日志 %s)" % (eid, state_dir() / ERROR_LOG) if eid else "")

DEFAULT_TIMEOUT = 120
LIST_PAGE_SIZE = 1000  # 协议上限；脚本数不多，一次拉完
# 接口一翻页上限(每页 LIST_PAGE_SIZE 条,够 5 万条):中间件分页字段不对时防死循环;到上限还没翻完就报错,不缓存半份清单
LIST_MAX_PAGES = 50
_STALE_SCRIPT_ERR = re.compile(r"HTTP 404|脚本.*不存在|未找到.*脚本|script.*not found", re.I)


def _count(value: Any) -> Optional[int]:
    """分页计数字段(total):整数或数字串 → int;缺失、空串、非数字、布尔 → None(当作没给)。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _flag(value: Any) -> bool:
    """hasNextPage:真布尔照用;字符串按字面("true" 才算有下一页,"false" 不能因为非空被当成真)。"""
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return bool(value)


def has_next_page(result: Mapping[str, Any], page_count: int, fetched: int, limit: int) -> bool:
    """接口一取完一页后还要不要翻下一页。page_count:本页条数;fetched:累计已取条数;limit:请求的每页条数。

    有 hasNextPage(本行响应示例里有)就照它;没有时按规范 PageHelper 定义的 total:本页为空就停,
    否则已取条数 < total 就继续(中间件把每页静默压到 limit 以下时也不会少取)。
    total 缺失或不是数字时,本页条数 < limit 就停。
    """
    if result.get("hasNextPage") is not None:
        return _flag(result["hasNextPage"])
    if page_count == 0:
        return False
    total = _count(result.get("total"))
    if total is not None:
        return fetched < total
    return page_count >= limit


def _item_id(item: Any) -> Optional[str]:
    """清单条目的 id(规范里是字符串;数字也认)。没有 id 的条目返回 None,不参与去重。"""
    if not isinstance(item, Mapping):
        return None
    value = item.get("id")
    return None if value is None or value == "" else str(value)


def new_items(items: List[Any], seen: frozenset) -> List[Any]:
    """本页里 id 没见过的条目(本页内同 id 的只留第一条);没有 id 的照收。不改入参。"""
    out: List[Any] = []
    taken: frozenset = frozenset(seen)
    for item in items:
        key = _item_id(item)
        if key is None:
            out = out + [item]
        elif key not in taken:
            out = out + [item]
            taken = taken | {key}
    return out


def _error_body(exc: urllib.error.HTTPError) -> str:
    """把 4xx/5xx 响应体里中间件说的原因带出来;是 JSON 就取 msg 一类字段,不是就给原文。"""
    try:
        raw = exc.read(_ERROR_BODY_MAX).decode("utf-8", errors="replace").strip()
    except Exception:  # 响应体读不了:至少还有状态码
        return ""
    return _error_detail(raw)


def _error_detail(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    detail = raw
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for key in ("msg", "message", "error_msg", "error", "detail"):   # error_msg:本行切库报错的形态
                if parsed.get(key):
                    detail = str(parsed[key])
                    break
    except ValueError:
        pass
    return "；中间件返回：%s" % detail[:500]


def _is_api_detail(detail: Mapping[str, Any]) -> bool:
    """接口一清单里的这条是不是管控 API(cmd_type 为 API;老中间件不回 cmd_type 时按名字前缀认)。"""
    kind = str(detail.get("cmd_type") or "").upper()
    return kind == "API" or (not kind and str(detail.get("cmd_name") or "").startswith("api."))


@dataclasses.dataclass(frozen=True)
class OperationParam:
    """接口一清单里一条命令的一个参数(OperationParam 四字段)。"""
    name: str
    data_type: str = ""
    required: bool = True
    description: str = ""


@dataclasses.dataclass(frozen=True)
class Operation:
    """接口一清单里的一条命令,结构化后的只读副本(v1.7.1 白名单取数用)。

    cmd:清单回了 cmd 键就是它的取值(可能是空串);没回这个键时为 None —— 「没给正文」与「正文为空」要分得开。"""
    id: str
    name: str
    cmd_type: str = ""
    cmd: Optional[str] = None
    description: str = ""
    params: Tuple[OperationParam, ...] = ()

    @property
    def has_body(self) -> bool:
        return bool(self.cmd and self.cmd.strip())


def _operation_param(raw: Mapping[str, Any]) -> OperationParam:
    required = raw.get("required")
    return OperationParam(
        name=str(raw.get("param_name") or ""),
        data_type=str(raw.get("data_type") or ""),
        required=True if required is None else (str(required).lower() not in ("false", "0", "")),
        description=str(raw.get("description") or ""),
    )


def to_operation(detail: Mapping[str, Any]) -> Operation:
    """接口一的一条原始 detail → Operation。不改入参。"""
    params = tuple(_operation_param(p) for p in (detail.get("param") or [])
                   if isinstance(p, dict) and p.get("param_name"))
    cmd = detail.get("cmd") if "cmd" in detail else None
    return Operation(
        id=str(detail.get("id") or ""),
        name=str(detail.get("cmd_name") or ""),
        cmd_type=str(detail.get("cmd_type") or "").upper(),
        cmd=None if cmd is None else str(cmd),
        description=str(detail.get("description") or ""),
        params=params,
    )


class GrmpClient:
    """一个 GRMP 端点 + 一个 dataIp。命令清单在进程内缓存。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        data_ip: str,
        timeout: int = DEFAULT_TIMEOUT,
        signer: Optional[Any] = None,
        user_id: Optional[Any] = None,
        proxy_socket: str = "",
        path_prefix: Optional[str] = None,
        target_db: str = "",
    ):
        # 经凭据代理时本进程里没有令牌:令牌、签名、工号都由代理加(common/grmp/proxy.py)
        if not token and not proxy_socket:
            raise GrmpError("缺少 auth 令牌")
        # 接口路径前缀部署时配置(common/grmp/paths.py);不给就读环境变量 GRMP_PATH_PREFIX,都没有就报清楚
        try:
            prefix = paths.normalize(path_prefix) if path_prefix is not None else paths.require()
        except paths.PrefixError as exc:
            raise GrmpError(str(exc)) from None
        if not prefix:
            raise GrmpError("中间件接口路径前缀为空(%s)" % paths.PREFIX_ENV)
        self.list_path = paths.list_path(prefix)
        self.invoke_path = paths.invoke_path(prefix)
        self._proxy = proxy_socket
        self.base_url = base_url.rstrip("/")
        self.data_ip = data_ip
        self._token = token
        self._timeout = timeout
        self._signer = signer          # common.grmp.signing.RequestSigner;None = 中间件未开签名校验
        self._user_id = user_id        # common.grmp.userid.UserIdSettings;None = 中间件不收工号
        self._ids: Optional[Dict[str, str]] = None
        self._declared: Dict[str, set] = {}
        self._types: Dict[str, Dict[str, str]] = {}
        # 管控 API 条目在接口一清单里的 cmd(规范化 JSON:超时、参数类型、时间窗上限都从这里取,v1.7.0)
        self._cmds: Dict[str, str] = {}
        self._lock = threading.Lock()
        # 本线程这次请求的超时(管控 API 按登记的 timeout_s 走);None = 用 self._timeout。按线程放,并发的 SQL 不受影响
        self._tls = threading.local()
        self._from_disk_cache = False
        # 切到业务库(common/grmp/routing.py):登录时核实过中间件真的会切,会话才带上这个库名;空 = 一律连 postgres
        self.target_db = target_db
        # 接口一没列出 dbName、执行时却报「数据库[]不存在」的脚本:本进程里之后直接带 postgres,不再撞一次
        self._needs_db: set = set()
        # 接口一的全部条目(含 SQL 条目的 cmd,v1.7.1 白名单取数用)与取到它的时刻(Unix 秒;磁盘缓存取文件时刻)
        self._details: Tuple[Dict[str, Any], ...] = ()
        self._details_at: float = 0.0

    @property
    def signer(self) -> Optional[Any]:
        return self._signer

    def cap_timeout(self, seconds: int) -> None:
        """把这个对象每次请求中间件的超时压到 seconds 以内。登录时顺手做的探测(认白名单正文新旧,v1.5.9)用:
        中间件慢或卡住时不能把登录拖住。只影响这一个对象。"""
        self._timeout = min(self._timeout, max(1, int(seconds)))

    def _call_timeout(self) -> float:
        """这次请求的超时:本线程正在调管控 API 时用它登记的值(invoke_api 设),否则用对象的超时。"""
        override = getattr(getattr(self, "_tls", None), "timeout", None)
        return override if override else self._timeout

    # -- 传输 -------------------------------------------------------------

    def _headers(self, path: str) -> Dict[str, str]:
        if self._proxy:
            return {"Content-Type": "application/json"}      # 凭据由代理加,这里一样都不带
        # 头名是 auth，不是 Authorization，且无 Bearer 前缀
        headers = {"auth": self._token, "Content-Type": "application/json"}
        if self._signer is not None:
            # 2026-09-18 起中间件还校验 Appkey / Timestamp / Signature(认应用、防重放、防改路径),每次请求现算
            headers.update(self._signer.headers(path))
        # 2026-09-20 本行确认中间件要显式收调用人工号;头名由本行给,没配就不加
        return userid.apply_headers(self._user_id, headers)

    def with_user_id(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """按配置把工号加进报文顶层,返回新字典;没配就原样返回。"""
        return userid.apply_payload(self._user_id, payload)

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self._proxy:
            return self._post_via_proxy(path, payload)
        payload = self.with_user_id(payload)
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(path),
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._call_timeout()) as resp:
                body = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            # HTTPError 是 URLError 的子类,必须先接:4xx/5xx 的响应体里才有中间件说的失败原因。
            # 现场 SQL 在备机上执行失败被包成 HTTP 400,只 catch URLError 时用户看到的是
            # 「HTTP Error 400: 」后面一片空白,排查被带到参数名方向去了两天。
            detail = _error_body(exc)
            raise GrmpError(user_error(
                "调用中间件失败：HTTP %s %s%s" % (exc.code, exc.reason, detail),
                "请求 %s 失败：HTTP %s %s%s（中间件 %s）" % (path, exc.code, exc.reason, detail, self.base_url),
            )) from exc
        except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            # 连不上、被对端断开、超时、DNS 解析失败。地址照旧要能查到(中间件换地址后老会话打旧地址,
            # 09-14 现场),但只进本机诊断日志,给用户看的那句不带(见 user_error)。
            raise GrmpError(user_error(
                "调用中间件失败：%s" % exc, "请求 %s 失败：%s（中间件 %s）" % (path, exc, self.base_url),
            )) from exc
        return self._parse(body)

    @staticmethod
    def _parse(body: str) -> Dict[str, Any]:
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise GrmpError("响应不是合法 JSON：%s" % body[:200]) from exc
        if not isinstance(parsed, dict):
            raise GrmpError("响应不是 JSON 对象：%s" % body[:200])
        return parsed

    def _post_via_proxy(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """工号也不在这里加:代理按本 Pod / 槽位绑定的人强制写入,模型改不了。"""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            status, reason, raw = proxy.post(self._proxy, path, data, self._headers(path), self._call_timeout())
        except (OSError, http.client.HTTPException) as exc:
            raise GrmpError(user_error(
                "调用中间件失败：凭据代理不可用（%s）。容器刚启动时稍等几秒重试；一直这样请联系管理员" % exc,
                "请求 %s 失败：凭据代理不可用（%s：%s）" % (path, self._proxy, exc),
            )) from exc
        body = raw.decode("utf-8", errors="replace")
        if status >= 400:
            detail = _error_detail(body[:_ERROR_BODY_MAX])
            raise GrmpError(user_error(
                "调用中间件失败（经凭据代理）：HTTP %s %s%s" % (status, reason, detail),
                "请求 %s 失败：HTTP %s %s%s（经凭据代理）" % (path, status, reason, detail),
            ))
        return self._parse(body)

    # -- 接口一 -----------------------------------------------------------

    def _apply_operations(self, details: List[Dict[str, Any]]) -> Dict[str, str]:
        valid = [d for d in details if isinstance(d, dict) and d.get("cmd_name")]
        self._ids = {d.get("cmd_name"): d.get("id") for d in valid}
        self._declared = {
            d.get("cmd_name"): {str(p.get("param_name")) for p in (d.get("param") or []) if isinstance(p, dict)}
            for d in valid
        }
        # 各参数的登记类型(接口一 data_type),下发时给 DateTime 参数补秒用
        self._types = {
            d.get("cmd_name"): {str(p.get("param_name")): str(p.get("data_type") or "")
                                for p in (d.get("param") or []) if isinstance(p, dict)}
            for d in valid
        }
        self._cmds = {d.get("cmd_name"): d.get("cmd") for d in valid if _is_api_detail(d)}
        # 全部条目(同名的几条都留,SQL 条目的 cmd 也留):按 id 执行与白名单索引用;拷一份,不与调用方共享
        self._details = tuple(dict(d) for d in valid)
        return self._ids

    def list_operations(self) -> List[Dict[str, Any]]:
        """拉全量命令清单。翻页按原始分页走，不做客户端过滤后的计数；成功后刷新跨进程磁盘缓存。
        何时停见 has_next_page(hasNextPage 优先,没有时按 total);翻到 LIST_MAX_PAGES 页还没完就报错。
        按条目 id 去重:中间件不认 offset、每页都回同一批时,新的一页没有新条目就停,不把同一批重复收进清单。"""
        details: List[Dict[str, Any]] = []
        seen: frozenset = frozenset()
        for page in range(1, LIST_MAX_PAGES + 1):
            body = timing.call(lambda: self._post(
                self.list_path,
                {"dataIp": self.data_ip, "offset": page, "limit": LIST_PAGE_SIZE},
            ), timing.LIST, "接口一 · 取命令清单")
            if body.get("code") != "0":
                raise GrmpError(user_error("查询命令清单失败：%s" % body.get("msg", body)))
            result = body.get("result") or {}
            items = list(result.get("list") or [])
            fresh = new_items(items, seen)
            details = details + fresh
            seen = seen | frozenset(_item_id(d) for d in fresh if _item_id(d) is not None)
            repeated = bool(items) and not fresh
            if repeated or not has_next_page(result, len(items), len(details), LIST_PAGE_SIZE):
                ops_cache.save(self.base_url, self._proxy, self.list_path, self.data_ip, details)
                return details
        raise GrmpError(user_error(
            "查询命令清单翻了 %d 页（已取 %d 条）还没到最后一页，已停止：中间件返回的分页字段（hasNextPage / total）"
            "可能不对，请把这句话转给中间件维护方" % (LIST_MAX_PAGES, len(details))))

    def _id_map(self) -> Dict[str, str]:
        with self._lock:
            if self._ids is None:
                cached = ops_cache.load(self.base_url, self._proxy, self.list_path, self.data_ip)
                if cached is not None:
                    self._apply_operations(cached)
                    self._from_disk_cache = True
                    self._details_at = self._cache_time()
                else:
                    self._apply_operations(self.list_operations())
                    self._from_disk_cache = False
                    self._details_at = time.time()
            return self._ids

    def _cache_time(self) -> float:
        """磁盘缓存里的清单是什么时候取的(缓存文件的修改时刻);取不到按现在算。"""
        try:
            return os.path.getmtime(ops_cache.cache_path(self.base_url, self._proxy, self.list_path, self.data_ip))
        except OSError:
            return time.time()

    def names(self) -> set:
        """白名单(接口一)里登记的全部脚本名。"""
        return set(self._id_map())

    def registered(self, script_name: str) -> bool:
        """白名单(接口一)里有没有这条脚本。"""
        return script_name in self._id_map()

    def declares(self, script_name: str, param: str) -> bool:
        """登记的这条脚本是否声明了某个参数(接口一)。"""
        self._id_map()
        return param in self._declared.get(script_name, set())

    def routes(self, script_name: str) -> bool:
        """这次调用会不会带 dbName 切到业务库。三条同时满足才带:
        会话里有核实过的目标库;我们把这条脚本划为业务库类(只给读按库对象的脚本,读 SQL 历史 / WDR 快照的绝不切);
        接口一里这条脚本声明了 dbName(说明已配好,没配好时多传参数会被拒)。"""
        return bool(self.target_db) and routing.is_business(script_name) and self.declares(script_name, routing.PARAM)

    def db_name_for(self, script_name: str) -> str:
        """这次调用带的 dbName;空串 = 不带。"""
        if self.routes(script_name):
            return self.target_db
        if script_name in self._needs_db or self.declares(script_name, routing.PARAM):
            return routing.POSTGRES
        return ""

    def _lookup_id(self, script_name: str) -> Optional[str]:
        """按名字取 id;磁盘缓存里没有时失效重拉一次(脚本集随版本变化)。仍然没有返回 None。"""
        ids = self._id_map()
        if script_name not in ids and self._from_disk_cache:
            self.invalidate_cache()
            ids = self._id_map()
        return ids.get(script_name)

    def resolve_id(self, script_name: str) -> str:
        found = self._lookup_id(script_name)
        if found is None:
            raise GrmpError(
                "中间件未注册脚本 %s。已注册的有：%s"
                % (script_name, ", ".join(sorted(self._id_map())) or "（无）")
            )
        return found

    def invalidate_cache(self) -> None:
        """脚本集随版本变化，同时失效内存缓存与跨进程磁盘缓存。"""
        with self._lock:
            self._ids = None
            self._declared = {}
            self._types = {}
            self._cmds = {}
            self._details = ()
            self._details_at = 0.0
            self._from_disk_cache = False
            ops_cache.delete(self.base_url, self._proxy, self.list_path, self.data_ip)

    # -- 接口二 -----------------------------------------------------------

    def invoke(
        self, script_name: str, values: Mapping[str, Any] = None
    ) -> List[Dict[str, str]]:
        values = dict(values or {})
        if routing.PARAM not in values:
            db = self.db_name_for(script_name)
            if db:
                values = {routing.PARAM: db, **values}
        try:
            return self._invoke_once(script_name, values)
        except GrmpError as exc:
            if self._from_disk_cache and _STALE_SCRIPT_ERR.search(str(exc)):
                self.invalidate_cache()
                return self._invoke_once(script_name, values)
            # 兜底:接口一没列出 dbName(或清单是旧的),中间件却要库名 —— 按 postgres 重试一次并记住。
            # 只认「库名为空」这一种报错;带了库名还报不存在是真的库名错了,不重试
            if routing.PARAM in values or not routing.is_empty_db_error(str(exc)):
                raise
        self._needs_db.add(script_name)
        return self._invoke_once(script_name, {routing.PARAM: routing.POSTGRES, **values})

    def _invoke_once(self, script_name: str, values: Dict[str, Any]) -> List[Dict[str, str]]:
        payload: Dict[str, Any] = {
            "dataIp": self.data_ip,
            "id": self.resolve_id(script_name),
        }
        if values:
            types = self._types.get(script_name, {})
            payload["param"] = [
                {"param_name": key, "param_value": to_typed_param_value(val, types.get(key))}
                for key, val in values.items()
            ]

        body = timing.call(lambda: self._post(self.invoke_path, payload),   # 耗时进 logs/grmp-timing.log
                           timing.INVOKE, script_name, values.get(routing.PARAM))
        return self._rows_of(body, script_name)

    @staticmethod
    def _rows_of(body: Mapping[str, Any], label: str) -> List[Dict[str, str]]:
        """接口二响应 → 行。按名字执行与按 id 执行共用。"""
        # 两者缺一即按失败处理。只取 result.data 会把执行失败读成
        # 「查询结果为空」——「慢 SQL 返回 0 条」被读成「当前没有慢 SQL」。
        status = body.get("status")
        if status != "finished" or "result" not in body:
            raise GrmpError(user_error(
                "执行 %s 失败（status=%r，task_id=%s）：%s"
                % (label, status, body.get("task_id"), body.get("msg", ""))
            ))

        result = body["result"] or {}
        result_type = str(result.get("type", "")).lower()
        if result_type != "array":
            raise GrmpError(
                "脚本 %s 未返回结果集（type=%r）。诊断脚本应当是查询语句。"
                % (label, result.get("type"))
            )
        return list(result.get("data") or [])

    # -- 接口一 / 二 · 按 id(v1.7.1 白名单取数) ----------------------------

    def operations(self, refresh: bool = False) -> Tuple[Operation, ...]:
        """接口一的全部条目,结构化(含 SQL 条目的 cmd;同名的几条都在)。refresh=True 先失效内存与磁盘缓存再拉。"""
        if refresh:
            self.invalidate_cache()
        self._id_map()
        return tuple(to_operation(d) for d in self._details)

    def operations_fetched_at(self) -> float:
        """当前这份清单是什么时候从中间件取的(Unix 秒)。"""
        self._id_map()
        return self._details_at

    def _detail_by_id(self, op_id: str) -> Optional[Dict[str, Any]]:
        self._id_map()
        return next((d for d in self._details if str(d.get("id")) == op_id), None)

    def invoke_id(self, op_id: Any, values: Optional[Mapping[str, Any]] = None) -> List[Dict[str, str]]:
        """按 id 执行一条白名单条目,不经名字换算(同名条目可能不止一条)。

        与 invoke 同一条链路:凭据代理 / 签名 / 工号、超时、错误信封、计时、DateTime 补秒、「库名为空」按 postgres 重试一次。
        中间件说条目不存在(清单是旧的、或对这个实例不可见)时失效清单缓存后照实报错 —— 不按名字换成别的条目重试。"""
        op_id = str(op_id or "").strip()
        if not op_id:
            raise GrmpError("缺少条目编号")
        values = dict(values or {})
        try:
            return self._invoke_id_once(op_id, values)
        except GrmpError as exc:
            text = str(exc)
            if _STALE_SCRIPT_ERR.search(text):
                self.invalidate_cache()
                raise
            if routing.PARAM in values or not routing.is_empty_db_error(text):
                raise
        return self._invoke_id_once(op_id, {routing.PARAM: routing.POSTGRES, **values})

    def _invoke_id_once(self, op_id: str, values: Dict[str, Any]) -> List[Dict[str, str]]:
        detail = self._detail_by_id(op_id) or {}
        label = str(detail.get("cmd_name") or "") or ("id=%s" % op_id)
        types = {str(p.get("param_name")): str(p.get("data_type") or "")
                 for p in (detail.get("param") or []) if isinstance(p, dict)}
        payload: Dict[str, Any] = {"dataIp": self.data_ip, "id": op_id}
        if values:
            payload["param"] = [
                {"param_name": key, "param_value": to_typed_param_value(val, types.get(key))}
                for key, val in values.items()
            ]
        body = timing.call(lambda: self._post(self.invoke_path, payload),
                           timing.INVOKE, label, values.get(routing.PARAM))
        return self._rows_of(body, label)

    # -- 接口二 · 管控 API(v1.7.0) -----------------------------------------

    def api_enabled(self, api: str) -> bool:
        """接口一清单里有没有这条管控 API。没有 = 本环境未开通(不是错误;磁盘缓存里没有时会重拉一次再判)。"""
        return self._lookup_id(api) is not None

    def api_entry(self, api: str) -> Optional[ApiEntry]:
        """中间件那边这条的登记(接口一 cmd 还原);未开通、或清单不回 cmd 时为 None。"""
        if self._lookup_id(api) is None:
            return None
        return api_call.entry_from_cmd(api, self._cmds.get(api))

    def invoke_api(self, api: str, values: Optional[Mapping[str, Any]] = None) -> Any:
        """按名字调一条管控 API,返回 result.data(原生 JSON,已剔敏感字段)。

        取值可给原生值(列表、整数、布尔),一律转成字符串承载;失败按 errors.py 的四类抛出(都是 GrmpError)。
        id 与 SQL 脚本同样按名字从接口一清单解析,不硬编码;磁盘缓存里的 id 过期时失效重拉、重试一次。"""
        strings = api_call.to_api_values(api, values)
        return self._invoke_api_once(api, strings, retry=True)

    def _invoke_api_once(self, api: str, values: Dict[str, str], retry: bool) -> Any:
        api_id = self._lookup_id(api)
        if api_id is None:
            raise ApiNotEnabled(api, "管控接口 %s 本环境未开通(中间件白名单里没有登记)" % api)
        entry = api_call.entry_from_cmd(api, self._cmds.get(api))
        api_call.precheck(entry, values)
        payload: Dict[str, Any] = {"dataIp": self.data_ip, "id": api_id}
        if values:
            payload["param"] = [{"param_name": k, "param_value": v} for k, v in values.items()]
        wait = api_call.local_timeout(entry)
        try:
            body = self._post_api(api, payload, wait)
        except GrmpError as exc:
            if retry and self._stale_id(str(exc)):
                self.invalidate_cache()
                return self._invoke_api_once(api, values, retry=False)
            raise self._api_failure(api, exc, wait) from exc
        if retry and body.get("status") != "finished" and self._stale_id(str(body.get("msg") or "")):
            self.invalidate_cache()
            return self._invoke_api_once(api, values, retry=False)
        return api_call.unwrap(api, {**body, "msg": redact(str(body.get("msg") or ""))})

    def _post_api(self, api: str, payload: Dict[str, Any], wait: int) -> Dict[str, Any]:
        """占一个管控 API 并发名额、按登记的超时发一次接口二;名额在返回前释放(重试不会自己等自己)。"""
        with api_call.slots():
            self._tls.timeout = wait
            try:
                return timing.call(lambda: self._post(self.invoke_path, payload), timing.API, api)
            finally:
                self._tls.timeout = None

    def _stale_id(self, text: str) -> bool:
        """清单是从磁盘缓存来的、中间件说「脚本不存在 / 404」、又不是平台自己的报错 —— 多半是 id 过期了。"""
        return (self._from_disk_cache and api_call.classify("", text) is None
                and bool(_STALE_SCRIPT_ERR.search(text)))

    @staticmethod
    def _api_failure(api: str, exc: GrmpError, wait: int) -> ApiError:
        """中间件层面的失败(HTTP 4xx/5xx、连不上、本地超时)→ 四类之一。中间件转述的平台原因优先。"""
        text = str(exc)
        found = api_call.classify(api, text)
        if found is not None:
            return found
        if exc.__cause__ is not None and api_call.is_timeout(exc.__cause__):
            return ApiTimeout(api, "%s(%ds):本地等中间件回话超时" % (TIMEOUT_PREFIX, wait), wait)
        return api_call.platform_error(api, text)


class GrmpRunner:
    """driver 为 grmp 时使用。对外形状与 DirectRunner 一致。

    **不提供持久会话**：接口二每次调用都是独立连接。实测 —— 第一次调用
    set work_mem='63MB'，第二次调用 show 读回的是默认值 16MB。
    """

    provides_session = False
    # 只执行预注册脚本。与 provides_session 是**两根独立的轴**（见 access.py）：
    # 这条说「跑不了临时给的 SQL」，那条说「跨语句状态留不住」。skill 拿它决定
    # 降级时该怎么措辞 —— 白名单部署里没有可切换的直连选项，劝人换驱动是噪音。
    whitelist_only = True

    def __init__(self, client: GrmpClient):
        self._client = client

    @property
    def client(self) -> GrmpClient:
        """底层 HTTP 客户端。

        gaussdb-login 要用它做连通性验证 —— 调接口一（取命令清单）就能一次
        验掉端点可达、令牌有效、dataIp 被受理三件事，而且不依赖任何一条具体
        脚本是否注册过。留个公开访问器，好过让调用方去摸 _client。
        """
        return self._client

    @property
    def data_ip(self) -> str:
        return self._client.data_ip

    def run(
        self, script_name: str, values: Mapping[str, Any] = None
    ) -> List[Dict[str, str]]:
        return self._client.invoke(script_name, values)

    # 白名单取数(v1.7.1):按 id 执行、取结构化清单
    def run_id(self, op_id: Any, values: Optional[Mapping[str, Any]] = None) -> List[Dict[str, str]]:
        return self._client.invoke_id(op_id, values)

    def operations(self, refresh: bool = False) -> Tuple[Operation, ...]:
        return self._client.operations(refresh)

    # 管控 API(v1.7.0):与 run 并列,不混用 —— SQL 脚本回行,API 回原生 JSON
    def run_api(self, api: str, values: Optional[Mapping[str, Any]] = None) -> Any:
        return self._client.invoke_api(api, values)

    def api_enabled(self, api: str) -> bool:
        return self._client.api_enabled(api)

    def api_entry(self, api: str) -> Optional[ApiEntry]:
        return self._client.api_entry(api)
