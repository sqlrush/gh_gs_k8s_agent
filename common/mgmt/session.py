"""一次巡检里调管控 API 的会话:开通判断、调用、本次内缓存、覆盖账本(巡检镜像设计 §3.3、§3.7 第 10 条、§4.3)。

    s = MgmtSession(runner, data_ip, db_clock=profile)   # runner 来自 common.access;直连路径没有 run_api
    if s.enabled("api.tpops.alarm.records"): ...
    res = s.call("api.tpops.alarm.records", is_active=True, is_convergence=False, limit=100)
    for c in s.coverage(): ...                            # 「查不了的部分」

**为什么要有会话。** 一次巡检里实例 id、节点 id 要被十几个接口反复用(§4.2:先调实例列表按 dataIp 匹配,本次内缓存),
同一个接口同样参数也常被第 1 轮和第 3 轮各要一次;每次重查既慢又会撞平台限流(并发上限 2)。
覆盖账本要回答「哪些平台数据这次没查成、为什么」—— 没开通、报错、超时、参数不对、平台上找不到实例,一律写明,
不当作「正常」(§1 覆盖诚实 100%)。

**调用失败不抛异常**:call / 各家族函数一律回 MgmtResult(result.py 说明了为什么),并把结果记进账本。
本模块只缓存确定性的结果(取到了、未开通、参数不合法);平台报错和超时不缓存,下一次照常去取。
"""
from __future__ import annotations

import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from ..grmp import api_call, api_entry
from ..grmp.errors import (BAD_PARAMS, BAD_PARAMS_PREFIX, NOT_ENABLED, PLATFORM_ERROR, PLATFORM_PREFIX,
                           REGISTRY_INVALID_TEXT, REGISTRY_PREFIX, TIMEOUT_PREFIX, VERSION_UNSUPPORTED_TEXT,
                           ApiError, ApiNotEnabled, ApiRegistryInvalid, ApiVersionUnsupported, QueryError)
from . import apis, clock as _clock, flatten, window as _window
from .result import NO_INSTANCE, OK, STATUS_TEXT, Coverage, MgmtResult, failed

_CACHEABLE = frozenset({OK, NOT_ENABLED, BAD_PARAMS})
_PREFIXES = (PLATFORM_PREFIX, TIMEOUT_PREFIX, BAD_PARAMS_PREFIX, REGISTRY_PREFIX)
_EMPTY = object()


def describe(exc: BaseException) -> str:
    """异常 → 覆盖账本里的一句话:状态开头 + 去掉固定前缀后的原因。"""
    status = getattr(exc, "status", PLATFORM_ERROR)
    detail = str(exc).strip()
    said_by_platform = detail.startswith(PLATFORM_PREFIX)
    for prefix in _PREFIXES:
        if detail.startswith(prefix):
            detail = detail[len(prefix):].lstrip(":：").strip()
            break
    head = REGISTRY_INVALID_TEXT if isinstance(exc, ApiRegistryInvalid) else STATUS_TEXT.get(status, "调用失败")
    if isinstance(exc, ApiVersionUnsupported):
        return "%s(%s)" % (head, VERSION_UNSUPPORTED_TEXT)
    if status == NOT_ENABLED:            # 平台自己说的未开通(HTTP 501)把原话带上,本地判断的只写一句
        return "%s(平台答复:%s)" % (head, detail) if said_by_platform and detail else head
    if not detail:
        return head
    return head + detail if detail.startswith(("(", "（")) else "%s:%s" % (head, detail)


class MgmtSession:
    """一个实例(dataIp)一次巡检的管控 API 会话。线程安全:第 1 轮三路并行取证可以共用一个会话。"""

    def __init__(self, runner: Any, data_ip: str, db_clock: Any = None, registry: Any = None):
        self._runner = runner
        self.data_ip = str(data_ip or "").strip()
        self.clock = _clock.resolve(db_clock)
        self._registry = registry
        self._lock = threading.RLock()
        self._cache: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], MgmtResult] = {}
        self._outcomes: Dict[str, List[Tuple[str, str]]] = {}
        self._sources: Dict[str, str] = {}
        self._memo: Dict[str, Any] = {}
        # 清单里有、但调用时平台答复「本环境未开通」(HTTP 501)的接口:本次内按没开通对待,G/T 选择时换另一个平台
        self._off: Set[str] = set()

    # -- 能不能调 ---------------------------------------------------------------

    def _enabled(self, api: str) -> bool:
        """不记账的开通判断(G / T 选择时用:G 没开通但 T 取到了,G 不该出现在「查不了的部分」)。"""
        if getattr(self._runner, "run_api", None) is None:
            return False
        with self._lock:
            if api in self._off:
                return False
        check = getattr(self._runner, "api_enabled", None)
        if check is None:
            return True
        try:
            return bool(check(api))
        except QueryError:                  # 清单取不到:让真正的调用去报真正的错
            return True

    def enabled(self, api: str) -> bool:
        """这条接口本环境开通了没有。没开通记进账本(想调而调不了,也是「查不了的部分」)。"""
        found = self._enabled(api)
        if not found:
            self.settle(failed(api, NOT_ENABLED, STATUS_TEXT[NOT_ENABLED], self.source(api), self.now()))
        return found

    def pick(self, *candidates: str) -> Optional[str]:
        """按顺序取第一个开通了的(§4.4:先 GaussDB 后 TPOPS)。都没开通返回 None,由调用方记账。"""
        return next((api for api in candidates if self._enabled(api)), None)

    def not_enabled(self, *candidates: str) -> MgmtResult:
        """候选都没开通:记一条在首选接口名下,note 里点出其余候选。"""
        others = "、".join(candidates[1:])
        note = STATUS_TEXT[NOT_ENABLED] + ("(同类接口 %s 也未开通)" % others if others else "")
        return self.settle(failed(candidates[0], NOT_ENABLED, note, self.source(candidates[0]), self.now()))

    # -- 登记 ---------------------------------------------------------------------

    def entry(self, api: str) -> Any:
        """这条接口的登记:优先用中间件那边的(接口一 cmd,和它实际把关的是同一份),没有再用本地登记目录。"""
        getter = getattr(self._runner, "api_entry", None)
        try:
            found = getter(api) if getter is not None else None
        except QueryError:
            found = None
        return found if found is not None else self._local_entry(api)

    def _local_entry(self, api: str) -> Any:
        try:
            if self._registry is None:
                from ..grmp.api_registry import ApiRegistry
                self._registry = ApiRegistry()
            return self._registry.find(api)
        except Exception:                   # noqa: BLE001 —— 本地登记读不到:不截时间窗,来源用登记名
            return None

    def max_window(self, api: str) -> Optional[int]:
        return getattr(self.entry(api), "max_window_hours", None)

    def source(self, api: str) -> str:
        if api not in self._sources:
            self._sources[api] = apis.source(api, getattr(self._local_entry(api), "title", "") or "")
        return self._sources[api]

    def now(self) -> str:
        return self.clock.now_text()

    def window(self, api: str, start: Optional[str], end: Optional[str], default_hours: float) -> _window.Window:
        """数据库时钟的时间窗:补缺省、按登记的 max_window_hours 截断。写法不对抛 WindowError。"""
        return _window.make(self.clock, start, end, default_hours, self.max_window(api))

    def window_or_fail(self, api: str, start: Optional[str], end: Optional[str],
                       default_hours: float) -> Tuple[Optional[_window.Window], Optional[MgmtResult]]:
        """同 window,写法不对时不抛,回 (None, 记了 bad_params 的结果)。"""
        try:
            return self.window(api, start, end, default_hours), None
        except _window.WindowError as exc:
            return None, self.fail(api, BAD_PARAMS, "%s:%s" % (STATUS_TEXT[BAD_PARAMS], exc))

    def adapt(self, api: str, params: Mapping[str, Any]) -> Dict[str, Any]:
        """按登记的参数类型微调取值形状:登记成 STRING 的收到列表就用逗号拼,登记成 STRING_LIST 的收到单个串就包成列表。
        平台文档对「数组」参数的写法前后不一(Array / String),登记以现场核对为准,适配层跟着登记走。"""
        entry = self.entry(api)
        out: Dict[str, Any] = {}
        for key, value in params.items():
            param = entry.param(key) if entry is not None else None
            ptype = param.type if param is not None else ""
            if ptype == "STRING" and isinstance(value, (list, tuple)):
                value = ",".join(str(x) for x in value)
            elif ptype == "STRING_LIST" and isinstance(value, str):
                value = [value]
            out[key] = value
        return out

    # -- 调用 ---------------------------------------------------------------------

    def fetch(self, api: str, params: Optional[Mapping[str, Any]] = None) -> MgmtResult:
        """调一次(同参数本次内只真调一次),**不记账** —— 家族函数拿到后自己判定成败再 settle。"""
        params = self.adapt(api, {k: v for k, v in (params or {}).items() if v is not None})
        key = (api, tuple(sorted((str(k), repr(v)) for k, v in params.items())))
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit
        result = self._invoke(api, params)
        if result.status in _CACHEABLE:
            with self._lock:
                self._cache[key] = result
        return result

    def _invoke(self, api: str, params: Mapping[str, Any]) -> MgmtResult:
        src, at = self.source(api), self.now()
        if not self._enabled(api):
            return failed(api, NOT_ENABLED, STATUS_TEXT[NOT_ENABLED], src, at)
        try:
            values = api_call.to_api_values(api, params)
            data = self._runner.run_api(api, values)
        except ApiNotEnabled as exc:
            with self._lock:
                self._off.add(api)
            return failed(api, NOT_ENABLED, describe(exc), src, at)
        except ApiError as exc:
            return failed(api, exc.status, describe(exc), src, at)
        except QueryError as exc:           # 中间件层面的失败(连不上等),归到平台报错,原因原样带上
            return failed(api, PLATFORM_ERROR, "%s:%s" % (STATUS_TEXT[PLATFORM_ERROR], exc), src, at)
        clean = api_entry.filter_response(data)     # 先剔敏感字段:raw 进证据台账,扁平化也不会把它压进文本格
        return MgmtResult(api=api, status=OK, rows=flatten.generic_rows(clean, self.clock), source=src,
                          fetched_at=at, raw=clean)

    def call(self, api: str, **params: Any) -> MgmtResult:
        """调一条接口并记账。params 是原生值(列表、整数、布尔),内部转字符串;rows 是通用扁平化的结果。"""
        return self.settle(self.fetch(api, params))

    def settle(self, result: MgmtResult) -> MgmtResult:
        """把一次结果记进账本(家族函数判定完成败后调),原样返回,便于 return s.settle(...)。"""
        with self._lock:
            self._outcomes.setdefault(result.api, []).append((result.status, result.note))
            if result.source:
                self._sources.setdefault(result.api, result.source)
        return result

    def fail(self, api: str, status: str, note: str) -> MgmtResult:
        """没调成(平台上找不到实例、参数不对、时间窗写错)的结果,记账后返回。"""
        return self.settle(failed(api, status, note, self.source(api), self.now()))

    def blocked(self, api: str, upstream: MgmtResult) -> MgmtResult:
        """前置的实例定位没成,这条就没法调:记 no_instance,note 说清卡在哪。"""
        return self.fail(api, NO_INSTANCE, "定位不到本实例,这条没调(%s)" % (upstream.note or upstream.status))

    def finish(self, result: MgmtResult, rows: Any, note: str = "") -> MgmtResult:
        """取到的数换成适配后的行(再剔一遍敏感字段)并记账。"""
        return self.settle(result.with_rows(flatten.scrub(rows), note))

    def memo(self, key: str, compute: Callable[[], Any]) -> Any:
        """本次会话内只算一次(实例定位等)。并发首调时可能算两次,结果相同,取先存进去的那个。"""
        with self._lock:
            value = self._memo.get(key, _EMPTY)
        if value is not _EMPTY:
            return value
        value = compute()
        with self._lock:
            return self._memo.setdefault(key, value)

    # -- 覆盖账本 -----------------------------------------------------------------

    def coverage(self) -> List[Coverage]:
        """每个调过或想调的接口一条(按首次出现的顺序)。有一次失败就按最近那次失败记,并注明成功了几次。"""
        with self._lock:
            items = [(api, list(outcomes)) for api, outcomes in self._outcomes.items()]
        return [self._cover(api, outcomes) for api, outcomes in items]

    def _cover(self, api: str, outcomes: List[Tuple[str, str]]) -> Coverage:
        bad = [o for o in outcomes if o[0] != OK]
        src = self._sources.get(api, "")
        if not bad:
            return Coverage(api, OK, STATUS_TEXT[OK], src, len(outcomes), 0)
        status, note = bad[-1]
        good = len(outcomes) - len(bad)
        if good:
            note = "%s(本次调了 %d 次,%d 次取到)" % (note, len(outcomes), good)
        return Coverage(api, status, note or STATUS_TEXT.get(status, status), src, len(outcomes), len(bad))

    def unchecked(self) -> List[Coverage]:
        """没查成的那些(写进「查不了的部分」)。"""
        return [c for c in self.coverage() if not c.ok]
