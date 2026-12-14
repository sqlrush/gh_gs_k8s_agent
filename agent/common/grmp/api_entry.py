"""管控 API 的白名单登记(v1.7.0):一个接口一个 YAML(scripts/registry/api/),与 SQL 脚本走同一套 GRMP 白名单。

登记形态(巡检镜像设计 §4.2):

    name: api.tpops.monitor.metrics      # api.<gaussdb|tpops>.<域>.<名>,全小写
    kind: api
    product: tpops                       # GRMP 据此选用哪套平台凭据(GaussDB 的 X-Auth-Token / TPOPS 的 X-Mini-Token)
    method: POST                         # GET / POST
    path: /v3/monitor/metrics            # {project_id} 由 GRMP 按现场配置填;其余 {占位} 必须是 in: path 的参数
    readonly: true                       # 只登记只读接口;写 false 拒绝入库
    params:                              # 智能体能传的参数;没列的一律不收
      - {key: instance_id, type: STRING, in: body, path: "instances[0].instance_id"}
      - {key: start_time, type: EPOCH_MS, in: body, required: false}
    fixed: {is_latest_point_only: "false"}   # GRMP 固定填写;GET 进查询串、POST 进请求体;query.x / body.x 可显式指定
    response: {keep: [metric_infos], drop: []}   # 只回 keep 的字段(空 = 全回),再去掉 drop 与一律敏感的字段
    limits: {timeout_s: 10, max_window_hours: 24}   # 起止参数不叫 start_time/end_time 时加 window: [begin_time, end_time]
    versions: [TPOPS-24.7.30.10, TPOPS-25.1.32]
    # 说明性字段(进登记需求文档,不影响调用):core / category / title / purpose / source / description

在白名单里的样子(ScriptRecord):script_type = "API";script_content = 规范化 JSON(方法、路径、参数位置、固定值、
响应过滤、限制);parameter_config 的参数类型折成 GRMP 认的五种(STRING_LIST → STRING,承载 JSON 数组文本;
EPOCH_MS → TIMESTAMP)。接口二仍按名字调用,结果信封 result.type = "json",data 是过滤后的原始响应体。

本模块是纯函数 + 不可变数据:中间件侧按它拼平台请求、过滤响应;客户端按它解析参数与结果。
"""
from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import yaml

from .placeholder import ParamDef
from .script import ScriptRecord

KIND_API = "api"
SCRIPT_TYPE_API = "API"
PRODUCTS = ("gaussdb", "tpops")
METHODS = ("GET", "POST")
LOCATIONS = ("path", "query", "body")
# 参数类型 → 白名单 parameter_config 里的五种之一
PARAM_TYPES: Dict[str, str] = {
    "STRING": "STRING", "STRING_LIST": "STRING", "INTEGER": "INTEGER",
    "EPOCH_MS": "TIMESTAMP", "BOOLEAN": "BOOLEAN", "DATETIME": "DATETIME",
}
# 由 GRMP 托管、智能体既不能传也看不到的路径占位
GRMP_FILLED = frozenset({"project_id"})
MAX_TIMEOUT_S = 30
DEFAULT_WINDOW = ("start_time", "end_time")
MAX_STRING = 512
MAX_LIST = 100

# 任何层级上键名命中即丢弃(和登记里的 drop 互为兜底):下载地址、口令、令牌、密钥、证书
SENSITIVE_KEY = re.compile(
    r"(download|_url$|^url$|link$|password|passwd|pwd$|secret|token|private_?key|access_?key|"
    r"secret_?key|^ak$|^sk$|cert(ificate)?$)", re.I)

_NAME_RE = re.compile(r"^api\.(gaussdb|tpops)(\.[a-z][a-z0-9_]*){2,3}$")
_PATH_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_DOTTED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[\d+\])?(\.[A-Za-z_][A-Za-z0-9_]*(\[\d+\])?)*$")
_DROP_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\[\])?(\.[A-Za-z_][A-Za-z0-9_]*(\[\])?)*$")
_INTEGER = re.compile(r"^-?[0-9]+$")
_EPOCH_MS = re.compile(r"^[0-9]{13}$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

_TOP_KEYS = frozenset({"name", "kind", "product", "method", "path", "readonly", "params", "fixed", "response",
                       "limits", "versions", "core", "category", "title", "purpose", "source", "description"})
_PARAM_KEYS = frozenset({"key", "type", "in", "path", "required", "description"})


class ApiEntryError(Exception):
    """登记不合法,或调用参数不合法。一律在发请求前抛出。"""


@dataclasses.dataclass(frozen=True)
class ApiParam:
    key: str
    type: str
    location: str
    path: str
    required: bool = True
    description: str = ""


@dataclasses.dataclass(frozen=True)
class ApiEntry:
    name: str
    product: str
    method: str
    path: str
    params: Tuple[ApiParam, ...] = ()
    fixed: Tuple[Tuple[str, str, Any], ...] = ()      # (位置, 字段路径, 值)
    keep: Tuple[str, ...] = ()
    drop: Tuple[str, ...] = ()
    timeout_s: int = 10
    max_window_hours: Optional[int] = None
    window: Tuple[str, str] = ("start_time", "end_time")   # 时间窗的起止参数名(DEFAULT_WINDOW)
    versions: Tuple[str, ...] = ()
    core: bool = False
    category: str = ""
    title: str = ""
    purpose: str = ""
    source: str = ""
    description: str = ""

    def param(self, key: str) -> Optional[ApiParam]:
        return next((p for p in self.params if p.key == key), None)

    def spec(self) -> Dict[str, Any]:
        """白名单里的 script_content:GRMP 照它拼平台请求。键序固定,便于比对与导出。"""
        return {
            "kind": KIND_API, "product": self.product, "method": self.method, "path": self.path,
            "params": [{"key": p.key, "type": p.type, "in": p.location, "path": p.path, "required": p.required}
                       for p in self.params],
            "fixed": [{"in": loc, "path": dotted, "value": value} for loc, dotted, value in self.fixed],
            "response": {"keep": list(self.keep), "drop": list(self.drop)},
            "limits": {"timeout_s": self.timeout_s, "max_window_hours": self.max_window_hours,
                       **({"window": list(self.window)} if self.window != DEFAULT_WINDOW else {})},
        }

    def to_record(self) -> ScriptRecord:
        return ScriptRecord(
            script_name=self.name,
            script_content=json.dumps(self.spec(), ensure_ascii=False, separators=(",", ":")),
            description=self.title or self.description,
            params=tuple(ParamDef(key=p.key, type=PARAM_TYPES[p.type], description=p.description)
                         for p in self.params),
            script_type=SCRIPT_TYPE_API,
            readonly=True,
        )


def is_api_record(record: ScriptRecord) -> bool:
    return str(record.script_type or "").upper() == SCRIPT_TYPE_API


def entry_from_record(record: ScriptRecord) -> ApiEntry:
    """从白名单记录(接口一清单、本地脚本库)还原登记。说明性字段在白名单里没有位置,还原后为空。"""
    try:
        spec = json.loads(record.script_content)
    except ValueError as exc:
        raise ApiEntryError("%s: 白名单正文不是合法 JSON:%s" % (record.script_name, exc)) from exc
    raw = {"name": record.script_name, "kind": KIND_API, "product": spec.get("product"),
           "method": spec.get("method"), "path": spec.get("path"), "readonly": True,
           "params": spec.get("params") or [],
           "fixed": {"%s.%s" % (f["in"], f["path"]): f["value"] for f in spec.get("fixed") or []},
           "response": spec.get("response") or {}, "limits": spec.get("limits") or {}}
    return parse_entry(raw, record.script_name)


# -- 加载与校验 -------------------------------------------------------------------

def load_api(path: pathlib.Path) -> ApiEntry:
    path = pathlib.Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ApiEntryError("%s: YAML 解析失败:%s" % (path, exc)) from exc
    return parse_entry(raw, str(path))


def parse_entry(raw: Any, where: str) -> ApiEntry:
    if not isinstance(raw, dict):
        raise ApiEntryError("%s: 顶层必须是映射" % where)
    unknown = set(raw) - _TOP_KEYS
    if unknown:
        raise ApiEntryError("%s: 含未知顶层键 %s" % (where, ", ".join(sorted(unknown))))
    if raw.get("kind") != KIND_API:
        raise ApiEntryError("%s: kind 必须是 api" % where)
    name = str(raw.get("name") or "")
    if not _NAME_RE.match(name):
        raise ApiEntryError("%s: name %r 须为 api.<gaussdb|tpops>.<域>.<名>,全小写" % (where, name))
    product = raw.get("product")
    if product not in PRODUCTS or name.split(".")[1] != product:
        raise ApiEntryError("%s: product 须为 %s 且与 name 第二段一致" % (where, "/".join(PRODUCTS)))
    if raw.get("readonly") is not True:
        raise ApiEntryError("%s: 只登记只读接口,readonly 必须显式写 true" % where)
    method = str(raw.get("method") or "").upper()
    if method not in METHODS:
        raise ApiEntryError("%s: method 只能是 %s" % (where, "/".join(METHODS)))
    url = str(raw.get("path") or "")
    if not url.startswith("/") or "?" in url:
        raise ApiEntryError("%s: path 须以 / 开头、不带查询串" % where)
    params = _parse_params(raw.get("params"), method, where)
    _check_path_vars(url, params, where)
    limits = raw.get("limits") or {}
    timeout = limits.get("timeout_s", 10)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= MAX_TIMEOUT_S:
        raise ApiEntryError("%s: limits.timeout_s 须为 1–%d 的整数" % (where, MAX_TIMEOUT_S))
    window = limits.get("max_window_hours")
    if window is not None and (not isinstance(window, int) or isinstance(window, bool) or window < 1):
        raise ApiEntryError("%s: limits.max_window_hours 须为正整数" % where)
    window_keys = _window_keys(limits, params, where)
    response = raw.get("response") or {}
    keep, drop = _str_list(response.get("keep"), where, "keep"), _str_list(response.get("drop"), where, "drop")
    for item in keep:
        if not _DROP_PATH.match(item):
            raise ApiEntryError("%s: response.keep 的 %r 不是合法字段路径" % (where, item))
    for item in drop:
        if not _DROP_PATH.match(item):
            raise ApiEntryError("%s: response.drop 的 %r 不是合法字段路径(数组写 a[].b)" % (where, item))
    return ApiEntry(
        name=name, product=product, method=method, path=url, params=params,
        fixed=_parse_fixed(raw.get("fixed"), method, params, where), keep=keep, drop=drop,
        timeout_s=timeout, max_window_hours=window, window=window_keys, versions=_str_list(raw.get("versions"), where, "versions"),
        core=bool(raw.get("core", False)), category=str(raw.get("category") or ""),
        title=str(raw.get("title") or ""), purpose=str(raw.get("purpose") or ""),
        source=str(raw.get("source") or ""), description=str(raw.get("description") or ""))


def _window_keys(limits: Mapping[str, Any], params: Sequence[ApiParam], where: str) -> Tuple[str, str]:
    """limits.window:时间窗的起止参数名。不写取 start_time/end_time;写了就必须是两个已声明的参数。"""
    raw = limits.get("window")
    if raw is None:
        return DEFAULT_WINDOW
    declared = {p.key for p in params}
    if (not isinstance(raw, list) or len(raw) != 2 or not all(isinstance(k, str) for k in raw)
            or raw[0] == raw[1] or not set(raw) <= declared):
        raise ApiEntryError("%s: limits.window 须为两个已声明参数名 [起, 止]" % where)
    return (raw[0], raw[1])


def _str_list(raw: Any, where: str, what: str) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise ApiEntryError("%s: %s 须为非空字符串列表" % (where, what))
    return tuple(raw)


def _parse_params(raw: Any, method: str, where: str) -> Tuple[ApiParam, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ApiEntryError("%s: params 必须是列表" % where)
    out: List[ApiParam] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ApiEntryError("%s: params 的每一项必须是映射" % where)
        unknown = set(item) - _PARAM_KEYS
        if unknown:
            raise ApiEntryError("%s: 参数含未知键 %s" % (where, ", ".join(sorted(unknown))))
        key = str(item.get("key") or "")
        if not re.match(r"^[a-z_][a-z0-9_]*$", key) or key in GRMP_FILLED:
            raise ApiEntryError("%s: 参数名 %r 不合法(小写标识符;project_id 由 GRMP 填,不能声明)" % (where, key))
        if any(p.key == key for p in out):
            raise ApiEntryError("%s: 参数 %s 重复声明" % (where, key))
        ptype = str(item.get("type") or "").upper()
        if ptype not in PARAM_TYPES:
            raise ApiEntryError("%s: 参数 %s 的类型须为 %s" % (where, key, "/".join(PARAM_TYPES)))
        loc = item.get("in")
        if loc not in LOCATIONS or (loc == "body" and method == "GET"):
            raise ApiEntryError("%s: 参数 %s 的 in 须为 path/query/body(GET 没有 body)" % (where, key))
        dotted = str(item.get("path") or key)
        if not _DOTTED.match(dotted) or (loc != "body" and dotted != key):
            raise ApiEntryError("%s: 参数 %s 的 path %r 不合法(只有 body 参数能写嵌套路径)" % (where, key, dotted))
        required = item.get("required", True)
        if not isinstance(required, bool) or (loc == "path" and not required):
            raise ApiEntryError("%s: 参数 %s 的 required 须为布尔值,路径参数必填" % (where, key))
        out.append(ApiParam(key, ptype, loc, dotted, required, str(item.get("description") or "")))
    return tuple(out)


def _check_path_vars(url: str, params: Sequence[ApiParam], where: str) -> None:
    used = set(_PATH_VAR.findall(url))
    declared = {p.key for p in params if p.location == "path"}
    if used - GRMP_FILLED != declared:
        raise ApiEntryError("%s: 路径占位 %s 与 in: path 的参数 %s 不一致" % (
            where, sorted(used - GRMP_FILLED), sorted(declared)))


def _parse_fixed(raw: Any, method: str, params: Sequence[ApiParam], where: str) -> Tuple[Tuple[str, str, Any], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        raise ApiEntryError("%s: fixed 必须是映射" % where)
    default = "query" if method == "GET" else "body"
    out = []
    for key, value in raw.items():
        loc, _, dotted = str(key).partition(".") if str(key).startswith(("query.", "body.")) else (default, "", str(key))
        if not _DOTTED.match(dotted) or (loc == "body" and method == "GET"):
            raise ApiEntryError("%s: fixed 的 %r 不合法" % (where, key))
        if any(p.location == loc and p.path == dotted for p in params):
            raise ApiEntryError("%s: fixed 的 %r 与参数重复;固定值智能体改不了,不能同时开放" % (where, key))
        if not isinstance(value, (str, int, bool, list)) or isinstance(value, float):
            raise ApiEntryError("%s: fixed 的 %r 取值须为字符串、整数、布尔或列表" % (where, key))
        out.append((loc, dotted, value))
    return tuple(out)


# -- 调用参数 ---------------------------------------------------------------------

def parse_values(entry: ApiEntry, values: Mapping[str, str]) -> Dict[str, Any]:
    """接口二 param 的字符串取值 → 按登记类型转好的取值。未声明、缺必填、类型不符一律拒绝。"""
    unknown = set(values) - {p.key for p in entry.params}
    if unknown:
        raise ApiEntryError("%s 未声明参数 %s" % (entry.name, ", ".join(sorted(unknown))))
    out: Dict[str, Any] = {}
    for p in entry.params:
        if p.key not in values:
            if p.required:
                raise ApiEntryError("%s 缺少必填参数 %s" % (entry.name, p.key))
            continue
        out[p.key] = _typed(entry.name, p, values[p.key])
    return out


def _typed(name: str, p: ApiParam, raw: Any) -> Any:
    if not isinstance(raw, str):
        raise ApiEntryError("%s 参数 %s 的取值必须以字符串承载" % (name, p.key))
    bad = "%s 参数 %s 的取值 %r 不是 %s" % (name, p.key, raw[:60], p.type)
    if p.type == "STRING":
        if len(raw) > MAX_STRING or _CONTROL.search(raw):
            raise ApiEntryError(bad)
        return raw
    if p.type == "STRING_LIST":
        try:
            items = json.loads(raw)
        except ValueError:
            raise ApiEntryError(bad + "(须为 JSON 字符串数组)") from None
        if (not isinstance(items, list) or len(items) > MAX_LIST
                or not all(isinstance(x, str) and len(x) <= MAX_STRING and not _CONTROL.search(x) for x in items)):
            raise ApiEntryError(bad + "(须为 JSON 字符串数组,最多 %d 项)" % MAX_LIST)
        return items
    if p.type == "INTEGER":
        if not _INTEGER.match(raw):
            raise ApiEntryError(bad)
        return int(raw)
    if p.type == "EPOCH_MS":
        if not _EPOCH_MS.match(raw):
            raise ApiEntryError(bad + "(13 位毫秒时间戳)")
        return int(raw)
    if p.type == "BOOLEAN":
        if raw not in ("true", "false"):
            raise ApiEntryError(bad)
        return raw == "true"
    try:
        datetime.datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise ApiEntryError(bad + "(yyyy-MM-dd HH:mm:ss)") from None
    return raw


def check_window(entry: ApiEntry, typed: Mapping[str, Any], start_key: Optional[str] = None,
                 end_key: Optional[str] = None) -> None:
    """登记了 max_window_hours 的接口:时间窗不能超过上限,起点不能晚于终点。
    起止参数名取登记的 limits.window(默认 start_time/end_time);取值可以是毫秒时间戳,也可以是时间串
    (yyyy-MM-dd HH:mm:ss、ISO 8601,带不带时区都行;一个带时区一个不带时比不了,交给平台判)。"""
    start_key = start_key or entry.window[0]
    end_key = end_key or entry.window[1]
    if entry.max_window_hours is None or start_key not in typed or end_key not in typed:
        return
    start, end = _epoch_ms(typed[start_key]), _epoch_ms(typed[end_key])
    if start is None or end is None or start[1] != end[1]:
        return
    if end[0] < start[0]:
        raise ApiEntryError("%s 时间窗终点早于起点" % entry.name)
    if end[0] - start[0] > entry.max_window_hours * 3600 * 1000:
        raise ApiEntryError("%s 时间窗超过 %d 小时上限" % (entry.name, entry.max_window_hours))


def _epoch_ms(value: Any) -> Optional[Tuple[int, bool]]:
    """取值 → (毫秒, 是否带时区)。认不出返回 None。整数当毫秒时间戳(带时区)。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value, True
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        when = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    aware = when.tzinfo is not None
    base = when if aware else when.replace(tzinfo=datetime.timezone.utc)
    return int(base.timestamp() * 1000), aware


@dataclasses.dataclass(frozen=True)
class PlatformRequest:
    method: str
    path: str
    query: Mapping[str, Any]
    body: Optional[Mapping[str, Any]]


def build_request(entry: ApiEntry, typed: Mapping[str, Any], grmp_ids: Mapping[str, str]) -> PlatformRequest:
    """GRMP 照登记拼平台请求:路径占位、查询串、请求体(嵌套路径)、固定值。grmp_ids 至少含 project_id。"""
    path_values = {**{k: grmp_ids[k] for k in GRMP_FILLED if k in grmp_ids},
                   **{p.key: str(typed[p.key]) for p in entry.params if p.location == "path"}}
    missing = set(_PATH_VAR.findall(entry.path)) - set(path_values)
    if missing:
        raise ApiEntryError("%s 拼路径缺 %s" % (entry.name, ", ".join(sorted(missing))))
    url = _PATH_VAR.sub(lambda m: path_values[m.group(1)], entry.path)
    query: Dict[str, Any] = {}
    body: Dict[str, Any] = {}
    for loc, dotted, value in entry.fixed:
        if loc == "query":
            query = {**query, dotted: value}
        else:
            body = _put(body, dotted, value)
    for p in entry.params:
        if p.key not in typed or p.location == "path":
            continue
        if p.location == "query":
            query = {**query, p.key: typed[p.key]}
        else:
            body = _put(body, p.path, typed[p.key])
    return PlatformRequest(entry.method, url, query, body if entry.method == "POST" else None)


_SEGMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[(\d+)\])?$")


def _put(doc: Mapping[str, Any], dotted: str, value: Any) -> Dict[str, Any]:
    """在嵌套字典(含 a[0].b 这样的数组下标)里按路径放值,返回新对象,不改入参。"""
    head, _, rest = dotted.partition(".")
    m = _SEGMENT.match(head)
    key, index = m.group(1), m.group(2)
    if index is None:
        inner = value if not rest else _put(doc.get(key) or {}, rest, value)
        return {**doc, key: inner}
    items = list(doc.get(key) or [])
    i = int(index)
    items.extend({} for _ in range(i + 1 - len(items)))
    items[i] = value if not rest else _put(items[i] or {}, rest, value)
    return {**doc, key: items}


# -- 响应过滤 ---------------------------------------------------------------------

def filter_response(payload: Any, keep: Sequence[str] = (), drop: Sequence[str] = ()) -> Any:
    """只留 keep 的顶层字段(空 = 全留),去掉 drop 的字段路径(a[].b 表示数组里每个元素的 b),
    再在任何层级去掉键名命中 SENSITIVE_KEY 的字段。返回新对象。"""
    out = payload
    if keep and isinstance(out, dict):
        tops = {k.split(".")[0].rstrip("[]") for k in keep}
        out = {k: v for k, v in out.items() if k in tops}
    for item in drop:
        out = _drop(out, item.split("."))
    return _scrub(out)


def _drop(doc: Any, parts: List[str]) -> Any:
    if not parts:
        return doc
    head, rest = parts[0], parts[1:]
    if isinstance(doc, list):
        return [_drop(x, parts) for x in doc]
    if not isinstance(doc, dict):
        return doc
    name = head[:-2] if head.endswith("[]") else head
    if name not in doc:
        return doc
    if not rest:
        return {k: v for k, v in doc.items() if k != name}
    return {**doc, name: _drop(doc[name], rest)}


def _scrub(doc: Any) -> Any:
    if isinstance(doc, dict):
        return {k: _scrub(v) for k, v in doc.items() if not SENSITIVE_KEY.search(str(k))}
    if isinstance(doc, list):
        return [_scrub(x) for x in doc]
    return doc


def sensitive_keys(doc: Any, prefix: str = "") -> List[str]:
    """列出 doc 里所有命中 SENSITIVE_KEY 的字段路径(一致性检查和单测用)。"""
    found: List[str] = []
    if isinstance(doc, dict):
        for k, v in doc.items():
            where = "%s.%s" % (prefix, k) if prefix else str(k)
            if SENSITIVE_KEY.search(str(k)):
                found.append(where)
            found.extend(sensitive_keys(v, where))
    elif isinstance(doc, list):
        for x in doc:
            found.extend(sensitive_keys(x, prefix + "[]"))
    return found
