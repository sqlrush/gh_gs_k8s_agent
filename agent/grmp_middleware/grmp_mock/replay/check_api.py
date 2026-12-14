"""回放一致性检查 · 管控 API 部分(v1.7.0)。check.Checker 在每个检查时刻(T、T+90s、T+300s)调 ApiChecker.run_at。

每个有投影器的管控 API 照 check_params.api_param_sets 的取值各跑一遍(连在主库上;与 mock 接口二同一套流程:
parse_values → check_window → build_request → 投影器 → filter_response),核对:
  - 执行:投影器不抛 Python 异常;取值不被登记拒绝;平台报错只许 EXPECTED_ERRORS 里登记的几种(有意查不存在的记录);
  - 敏感与字样:平台原始响应里没有敏感字段(api_entry.sensitive_keys),没有 mock / test / 剧本 / 题号 / 场景名;
  - 时间:响应里的时刻(毫秒时间戳、带时区的串;无时区串按 UTC)不晚于此刻(下次执行、有效期一类的键除外)。
    平台时间一律按产品口径换算(check_clock.RealTime:平台给真实时刻,经库钟偏移换成库钟),不用回放自己的
    platform_time —— 回放把显示钟点当成真实时刻(偏 Δ)时,这里与同一事实的核对会报出来;
  - 确定性:第一个检查时刻连在备库上再跑一遍,响应与连主库时完全相同(平台接口不随调用方连在哪台实例上变);
  - 同一事实(check_api_facts):实例 IP 与角色、会话数、SQL 编号、参数现值与变更时刻、复制延迟、曲线采样点、
    告警数值与派生曲线、可恢复时间段与备份记录。
发现记在 Finding 里,实例一栏写「平台」。
"""
from __future__ import annotations

import dataclasses
import fnmatch
import json
import re
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from common.grmp.api_entry import (
    ApiEntryError,
    build_request,
    check_window,
    filter_response,
    parse_values,
    sensitive_keys,
)
from common.grmp.api_registry import ApiRegistry

from ..api_platform import ApiPlatformError
from . import check_api_facts, check_clock, check_params
from .model import platform_nodes as pn
from .state import State

PLATFORM = "平台"
CLOCK_SLACK_S = 2.0
# 有意查不存在的记录,平台照文档报错(不算发现):名 → 错误码
EXPECTED_ERRORS: Dict[str, str] = {
    "api.tpops.backup.restore_detail": "DBS.280011",     # 世界里没有恢复任务
    "api.tpops.wdr.download": "DBS.280011",              # 查一个不存在的 WDR 任务
    "api.gaussdb.tenant.config": "DBS.6013084",          # 集中式实例没有租户
}
NO_DR_ERRORS: Dict[str, str] = {"api.gaussdb.dr.monitor": "DBS.280638", "api.tpops.dr.monitor": "DBS.280638"}
_FUTURE_OK = re.compile(r"next|expir|valid|until", re.I)
_TIME_KEY = re.compile(r"time|_at$|date|start|end|stamp|occur|creat|updat|begin|finish|first|last", re.I)
_TIME_TEXT = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_EPOCH_MS = re.compile(r"^\d{13}$")
EPOCH_MS_RANGE = (946684800000, 4102444800000)          # 2000–2100 年
_WORDS = r"(?<![A-Za-z])(mock|test|tests|scenario)(?![A-Za-z])|剧本|题号|题面|(?<![A-Za-z0-9])_base(?![A-Za-z0-9])"


@dataclasses.dataclass(frozen=True)
class ApiResult:
    name: str
    params: Mapping[str, str]
    raw: Any
    data: Any                     # 过滤后(智能体看到的)


Outcome = Tuple[Optional[Any], Optional[ApiPlatformError]]
AddFn = Callable[[str, str, str, str], None]            # (时刻, 接口名, 类别, 说明)


def forbidden_words(scenario: str) -> "re.Pattern[str]":
    """平台返回里不许出现的字样:mock / test / 剧本 / 题号,以及本题场景名(LCK-3 这类)。"""
    own = r"|(?<![A-Za-z0-9])%s(?![0-9])" % re.escape(scenario) if scenario else ""
    return re.compile(_WORDS + own, re.I)


class ApiChecker:
    def __init__(self, backend, scenario: str, patterns: Sequence[str], add: AddFn):
        self.backend = backend
        self.model = backend.model
        self.registry = ApiRegistry()
        self.entries = [e for e in self.registry.entries()
                        if backend.has_api_projector(e.name) and any(fnmatch.fnmatch(e.name, p) for p in patterns)]
        self.add = add
        self.words = forbidden_words(scenario)
        self.runs = 0
        self.expected_errors: List[str] = []
        self.primary = self.model.doc.primary().name
        self.rt = check_clock.RealTime.of(backend.clock)
        self.other = next((i.name for i in self.model.doc.instances if i.name != self.primary), "")

    # -- 调用 -------------------------------------------------------------------

    def state(self, t: float, inst: Optional[str] = None) -> State:
        return State(self.model, inst or self.primary, t, "postgres", self.backend.clock.local)

    def invoke(self, entry, params: Mapping[str, str], conn: str) -> Outcome:
        """一次调用,返回 (原始响应, 平台报错);取值不合法抛 ApiEntryError。"""
        typed = parse_values(entry, params)
        check_window(entry, typed)
        request = build_request(entry, typed, {"project_id": self.backend.project_id()})
        try:
            return self.backend.execute_api(entry, typed, request, conn), None
        except ApiPlatformError as exc:
            return None, exc

    def call(self, st: State, spec: str, name: str, params: Mapping[str, str]) -> Optional[ApiResult]:
        """在主库连接上调一次并做逐条核对;报错、异常记发现后返回 None。核对代码自己补的调用也走这里。"""
        entry = self.registry.find(name)
        self.runs += 1
        try:
            raw, err = self.invoke(entry, params, self.primary)
        except ApiEntryError as exc:
            self.add(spec, name, "参数", str(exc)[:200])
            return None
        except Exception as exc:                                       # noqa: BLE001 —— 任何异常都是发现
            self.add(spec, name, "异常", "%s: %s" % (type(exc).__name__, str(exc)[:200]))
            return None
        if err is not None:
            self._platform_error(st, spec, name, err)
            return None
        data = filter_response(raw, entry.keep, entry.drop)
        self._clean(spec, name, raw)
        self._future(st, spec, name, data)
        return ApiResult(name, dict(params), raw, data)

    def _platform_error(self, st: State, spec: str, name: str, err: ApiPlatformError) -> None:
        allowed = dict(EXPECTED_ERRORS, **(NO_DR_ERRORS if pn.spec(st).dr is None else {}))
        text = "%s %s %s" % (err.status, err.code, err.msg)
        if allowed.get(name) == err.code:
            self.expected_errors.append("%s %s:%s" % (spec, name, text))
        else:
            self.add(spec, name, "报错", text)

    # -- 一个检查时刻 --------------------------------------------------------------

    def run_at(self, t: float, spec: str, first: bool = False) -> Dict[str, List[ApiResult]]:
        st = self.state(t)
        fx = check_params.api_facts(st, self.rt)
        got: Dict[str, List[ApiResult]] = {}
        for entry in self.entries:
            for params in check_params.api_param_sets(entry, fx, st, self.rt):
                hit = self.call(st, spec, entry.name, params)
                if hit is not None:
                    got.setdefault(entry.name, []).append(hit)
        if first and self.other:
            self._same_on_other(st, spec, got)
        check_api_facts.check_all(self, st, spec, got)
        return got

    # -- 逐条核对 ---------------------------------------------------------------

    def _clean(self, spec: str, name: str, raw: Any) -> None:
        keys = sensitive_keys(raw)
        if keys:
            self.add(spec, name, "敏感", "平台响应带敏感字段:%s" % keys[:5])
        hit = self.words.search(json.dumps(raw, ensure_ascii=False, default=str))
        if hit:
            self.add(spec, name, "字样", "平台响应里出现「%s」" % hit.group(0))

    def _future(self, st: State, spec: str, name: str, data: Any) -> None:
        limit = st.t + CLOCK_SLACK_S
        for key, value in leaves(data):
            if _FUTURE_OK.search(key):
                continue
            at = scene_time(self.rt, key, value)
            if at is not None and at > limit:
                self.add(spec, name, "时间", "%s=%s 晚于此刻 %s" % (key, value, st.now.strftime("%H:%M:%S")))
                return

    def _same_on_other(self, st: State, spec: str, got: Mapping[str, List[ApiResult]]) -> None:
        """连在另一台实例上调同一组取值,响应须与连主库时一样。"""
        for name, results in got.items():
            entry = self.registry.find(name)
            self.runs += 1
            try:
                raw, err = self.invoke(entry, results[0].params, self.other)
            except Exception as exc:                                   # noqa: BLE001
                self.add(spec, name, "确定性", "连 %s 时出错:%s" % (self.other, str(exc)[:160]))
                continue
            if err is not None or canonical(raw) != canonical(results[0].raw):
                self.add(spec, name, "确定性", "连 %s 与连 %s 的响应不同" % (self.other, self.primary))


# -- 小工具 -----------------------------------------------------------------------

def canonical(doc: Any) -> str:
    return json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str)


def leaves(doc: Any, key: str = "") -> Iterator[Tuple[str, Any]]:
    """(所在键名, 取值) —— 列表里的元素沿用列表的键名。"""
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from leaves(v, str(k))
    elif isinstance(doc, list):
        for x in doc:
            yield from leaves(x, key)
    else:
        yield key, doc


def scene_time(rt, key: str, value: Any) -> Optional[float]:
    """看着像时刻的取值 → 场景时刻(按产品口径,rt 是 check_clock.RealTime);不像返回 None。
    整数只认键名像时间的(字节数也可能是 13 位)。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and _TIME_KEY.search(key) and EPOCH_MS_RANGE[0] <= value < EPOCH_MS_RANGE[1]:
        return rt.scene_ms(value)
    if not isinstance(value, str):
        return None
    if _EPOCH_MS.match(value) and _TIME_KEY.search(key):
        return rt.scene_ms(int(value))
    return rt.scene_text(value) if _TIME_TEXT.match(value) else None


def first_data(got: Mapping[str, List[ApiResult]], name: str) -> Optional[Any]:
    hits = got.get(name) or []
    return hits[0].data if hits else None
