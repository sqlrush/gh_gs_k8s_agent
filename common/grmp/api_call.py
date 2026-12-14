"""管控 API 经 GRMP 调用时客户端这一侧的规矩(v1.7.0,巡检镜像设计 §4.2–4.3):取值转字符串、超时、并发、失败归类。

GrmpClient.invoke_api 只管「查清单 → 取 id → 接口二」的链路;这里放链路两头的纯规则,便于单测、也便于直连路径
和适配层(common/mgmt)共用同一套转换:

- **取值一律字符串承载**(与 SQL 脚本同一协议):STRING_LIST 发 JSON 数组文本,EPOCH_MS 发 13 位数字串,
  布尔发 true / false。本地先按接口一清单里的登记(cmd,规范化 JSON)校验一遍 —— 和中间件用的是同一份登记,
  不合法的不发请求,直接报「管控接口参数不合法」,省一次往返也省一个并发名额。
- **超时取登记值**:limits.timeout_s(默认 10 秒)是中间件等平台的时间;本地再多等 TIMEOUT_GRACE_S,
  让中间件先把「管控接口调用超时(10s)」这句说出来 —— 两边同时到点时,本地超时会盖掉中间件那句更准的原因。
- **并发全进程上限**:管控平台对调用频率敏感(§11 风险表),默认同时最多 2 个,环境变量可调;与 SQL 脚本互不占用。
- **失败归类**:按 msg 开头分成平台报错 / 超时 / 参数不合法三类(errors.py),认不出的一律算平台报错 ——
  宁可多报「没查成」,不能把失败读成「平台说没有」。两个特例:「管控接口登记不合法」是中间件里的登记坏了,
  归平台报错(ApiRegistryInvalid);平台回 HTTP 501 且说「本环境未开通 / 未接入」,归未开通(ApiNotEnabled);
  标了「新版」的接口平台回 HTTP 404、且说的是「接口不存在」(不是查的实例 / 记录 / 任务不存在这类业务答复),
  也归未开通(ApiVersionUnsupported)。
"""
from __future__ import annotations

import functools
import json
import os
import pathlib
import re
import socket
import threading
import urllib.error
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple

from . import api_entry
from .errors import (BAD_PARAMS_PREFIX, PLATFORM_PREFIX, REGISTRY_PREFIX, TIMEOUT_PREFIX, ApiBadParams, ApiError,
                     ApiNotEnabled, ApiPlatformError, ApiRegistryInvalid, ApiTimeout, ApiVersionUnsupported)
from .registry import RegistryError, default_dir
from .serialize import TYPE_JSON
from .script import ScriptRecord

CONCURRENCY_ENV = "GRMP_API_CONCURRENCY"
DEFAULT_CONCURRENCY = 2
MAX_CONCURRENCY = 8          # 环境变量写错(如 100)时的上限:平台限流比中间件严,放开了只会换来一片 429
DEFAULT_TIMEOUT_S = 10
TIMEOUT_GRACE_S = 5
# 平台(或中间件)明说「本环境没有这个接口」:HTTP 501 且原因里有下列字样。这是没开通,不是故障 ——
# 归 ApiNotEnabled,巡检写进「查不了的部分」而不是「平台报错」;只有 501 不带这些字样时仍按平台报错。
NOT_ENABLED_HTTP = 501
NOT_ENABLED_MARKERS = ("未开通", "未接入")
# 标了「新版」的接口(登记 description 里写了这句)在现场版本上可能不存在:平台回 404、且是「接口不存在」,
# 同样归未开通(交付文档第六节第 5 点)。说明性字段不进白名单正文,所以按本地登记目录认 —— 镜像里装的是同一份。
NEW_VERSION_MARKER = "现场版本不支持时按未开通处理"
VERSION_MISSING_HTTP = 404
# 404 里的业务答复(查的东西不存在,接口本身在):不能读成「现场版本没有这个接口」,否则新版接口查无记录会被
# 当成未开通、从「没查成」里消失。认法:带平台业务错误码(DBS.<数字>,如 DBS.200002 实例不存在、回放的
# DBS.280011 资源不存在);或原因里说某样东西「不存在」而没说是接口 / API / 路径不存在。其余 404(网关的
# APIGW.0101、裸的 Not Found)才算接口不存在。两类 404 的现场形态待联调确认,认不准时宁可按平台报错。
BUSINESS_CODE_RE = re.compile(r"^DBS\.\d+$", re.IGNORECASE)
MISSING_MARKER = "不存在"
ROUTE_MISSING_MARKERS = ("接口不存在", "api不存在", "api 不存在", "路径不存在", "url不存在")     # 比较前转小写

_PLATFORM_RE = re.compile(re.escape(PLATFORM_PREFIX) + r"\s*[:：]?\s*(?:HTTP\s*(\d{3}))?\s*([A-Za-z0-9_.\-]*)\s*(.*)")
_TIMEOUT_RE = re.compile(re.escape(TIMEOUT_PREFIX) + r"\s*[(（]?\s*(\d+(?:\.\d+)?)?\s*s?")
_BAD_PARAMS_RE = re.compile(re.escape(BAD_PARAMS_PREFIX) + r"\s*[:：]?\s*(.*)")
_REGISTRY_RE = re.compile(re.escape(REGISTRY_PREFIX))

_slots_lock = threading.Lock()
_slots: Dict[int, threading.BoundedSemaphore] = {}


# -- 并发 -------------------------------------------------------------------------

def concurrency() -> int:
    """全进程同时在途的管控 API 调用上限:环境变量 GRMP_API_CONCURRENCY,缺省 2;写错(非正整数)按缺省。"""
    raw = str(os.environ.get(CONCURRENCY_ENV) or "").strip()
    if not raw.isdigit() or int(raw) < 1:
        return DEFAULT_CONCURRENCY
    return min(int(raw), MAX_CONCURRENCY)


def slots() -> threading.BoundedSemaphore:
    """当前上限对应的那个信号量。同一上限全进程共用一个;上限改了(单测改环境变量)换一个新的。"""
    limit = concurrency()
    with _slots_lock:
        if limit not in _slots:
            _slots[limit] = threading.BoundedSemaphore(limit)
        return _slots[limit]


# -- 取值 -------------------------------------------------------------------------

def to_api_value(value: Any) -> str:
    """原生取值 → 协议的字符串。列表 / 元组按 JSON 数组文本(STRING_LIST);布尔 true / false;整数十进制。

    浮点、None、字典一律拒绝:浮点多半是把秒当毫秒传错了,None 说明调用方漏了值 —— 在入口说清,
    比让中间件回一句「不是 EPOCH_MS」好查。"""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (list, tuple)):
        if not all(isinstance(x, str) for x in value):
            raise TypeError("列表参数只收字符串元素(STRING_LIST)")
        return json.dumps(list(value), ensure_ascii=False)
    raise TypeError("参数取值类型 %s 不受支持(只收 str / int / bool / 字符串列表)" % type(value).__name__)


def to_api_values(api: str, values: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """整组取值转字符串;值为 None 的参数视为不传(可选参数的自然写法)。转不了的报 ApiBadParams。"""
    out: Dict[str, str] = {}
    for key, value in (values or {}).items():
        if value is None:
            continue
        try:
            out[str(key)] = to_api_value(value)
        except TypeError as exc:
            raise ApiBadParams(api, "%s:参数 %s %s" % (BAD_PARAMS_PREFIX, key, exc)) from None
    return out


# -- 登记 -------------------------------------------------------------------------

def entry_from_cmd(name: str, cmd: Any) -> Optional[api_entry.ApiEntry]:
    """接口一清单里那条的 cmd(规范化 JSON)→ 登记。cmd 缺失或认不出时返回 None —— 调用照常走,只是不做本地预校验、
    超时用缺省值;中间件那边照样按它自己的登记把关。"""
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    record = ScriptRecord(script_name=name, script_content=cmd, script_type=api_entry.SCRIPT_TYPE_API)
    try:
        return api_entry.entry_from_record(record)
    except api_entry.ApiEntryError:
        return None


def timeout_of(entry: Optional[api_entry.ApiEntry]) -> int:
    """这条接口中间件等平台的秒数(登记的 limits.timeout_s;没有登记按缺省)。"""
    return entry.timeout_s if entry is not None else DEFAULT_TIMEOUT_S


def local_timeout(entry: Optional[api_entry.ApiEntry]) -> int:
    """本地 HTTP 等待秒数 = 登记的超时 + 余量(见模块说明)。"""
    return timeout_of(entry) + TIMEOUT_GRACE_S


def precheck(entry: Optional[api_entry.ApiEntry], values: Mapping[str, str]) -> None:
    """按登记先校验一遍取值(未声明、缺必填、类型不符、时间窗超限);不合法抛 ApiBadParams,不发请求。"""
    if entry is None:
        return
    try:
        typed = api_entry.parse_values(entry, values)
        api_entry.check_window(entry, typed)
    except api_entry.ApiEntryError as exc:
        raise ApiBadParams(entry.name, "%s:%s" % (BAD_PARAMS_PREFIX, exc)) from None


# -- 失败归类 ----------------------------------------------------------------------

def classify(api: str, text: str) -> Optional[ApiError]:
    """中间件说的失败原因 → 对应的异常;认不出返回 None(由调用方按平台报错处理)。

    用 search 而不是 match:HTTP 4xx/5xx 时这句 msg 被包在「调用中间件失败:…;中间件返回:<msg>」里。"""
    text = str(text or "")
    if _REGISTRY_RE.search(text):
        return ApiRegistryInvalid(api, text)
    m = _BAD_PARAMS_RE.search(text)
    if m:
        return ApiBadParams(api, text)
    m = _TIMEOUT_RE.search(text)
    if m:
        return ApiTimeout(api, text, float(m.group(1)) if m.group(1) else None)
    m = _PLATFORM_RE.search(text)
    if m:
        return _platform_failure(api, text, int(m.group(1)) if m.group(1) else None, m.group(2) or "", m.group(3))
    return None


def _platform_failure(api: str, text: str, code: Optional[int], error_code: str, reason: str) -> ApiError:
    """「管控接口调用失败:HTTP …」再细分:平台明说没开通(501)、新版接口现场版本没有(404 且不是业务答复),
    其余按平台报错。"""
    if code == NOT_ENABLED_HTTP and any(k in reason for k in NOT_ENABLED_MARKERS):
        return ApiNotEnabled(api, text)
    if code == VERSION_MISSING_HTTP and not _business_404(error_code, reason):
        names, problem = _new_version_scan(str(default_dir()))
        if api in names:
            return ApiVersionUnsupported(api, text)
        if problem:                      # 判断不了是不是新版:按平台报错,但把原因带上,不吞
            return ApiPlatformError(api, "%s(%s)" % (text, problem), code, error_code)
    return ApiPlatformError(api, text, code, error_code)


def _business_404(error_code: str, reason: str) -> bool:
    """这个 404 是业务答复(实例 / 记录 / 任务等查无),不是接口不存在。见 BUSINESS_CODE_RE 处的说明。"""
    if BUSINESS_CODE_RE.match(error_code or ""):
        return True
    detail = ("%s %s" % (error_code or "", reason or "")).lower()
    return MISSING_MARKER in detail and not any(k in detail for k in ROUTE_MISSING_MARKERS)


@functools.lru_cache(maxsize=4)
def _new_version_scan(root: str) -> Tuple[FrozenSet[str], str]:
    """本地登记目录里标了「新版」的接口名;读不了时返回 (空集, 原因)。按目录缓存:进程内只读一次。"""
    from .api_registry import ApiRegistry      # 晚导入:只有平台回 404 时才用得到
    try:
        entries = ApiRegistry(pathlib.Path(root)).entries()
    except (RegistryError, api_entry.ApiEntryError, OSError) as exc:
        return frozenset(), "本地登记读不到,判断不了是否新版接口:%s" % exc
    return frozenset(e.name for e in entries if NEW_VERSION_MARKER in (e.description or "")), ""


def is_new_version(api: str) -> bool:
    """这条接口是否标了「新版」(现场版本不支持时按未开通处理)。"""
    return api in _new_version_scan(str(default_dir()))[0]


def is_timeout(exc: BaseException) -> bool:
    """本地等待超时(urllib 直连或凭据代理两条路都认):异常本身或它的 reason 是 socket.timeout / TimeoutError。"""
    probe = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(probe, (socket.timeout, TimeoutError))


def platform_error(api: str, text: str) -> ApiPlatformError:
    """认不出的失败:按平台报错处理,原因原样带上(不吞)。"""
    m = re.search(r"HTTP\s*(\d{3})", str(text or ""))
    return ApiPlatformError(api, str(text or "管控接口调用失败(原因未知)"), int(m.group(1)) if m else None)


def unwrap(api: str, body: Mapping[str, Any]) -> Any:
    """接口二成功信封 → result.data(原生 JSON)。status 不是 finished、没有 result、type 不是 json 都按失败处理:
    只取 result.data 会把「平台报错」读成「平台说没有」—— 与 SQL 脚本同一条校验(client.py 模块说明)。"""
    status = body.get("status")
    if status != "finished" or "result" not in body:
        msg = str(body.get("msg") or "")
        raise classify(api, msg) or platform_error(
            api, "%s:中间件未完成调用(status=%r,task_id=%s)%s" % (
                PLATFORM_PREFIX, status, body.get("task_id"), (":" + msg) if msg else ""))
    result = body.get("result") or {}
    if str(result.get("type", "")).lower() != TYPE_JSON:
        raise platform_error(api, "%s:返回的不是 JSON 结果(type=%r),中间件这条可能没按管控 API 登记"
                             % (PLATFORM_PREFIX, result.get("type")))
    return api_entry.filter_response(result.get("data"))
