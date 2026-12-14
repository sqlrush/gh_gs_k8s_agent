"""接口一 / 接口二里的管控 API 条目(script_type = API,v1.7.0)。

接口一:清单照常分页,API 条目 cmd_type = "API"、cmd = 规范化 JSON(白名单正文);param 的 required 取登记 ——
公共的 ScriptRecord.to_api_detail 对所有参数写 required=True(SQL 脚本的约定),API 条目在这里按登记单独生成。

接口二(一次调用的全过程,纯协议逻辑,不碰套接字):
  entry_from_record → parse_values(未声明 / 缺必填 / 类型不符)→ check_window(时间窗上限)→ build_request
  → 失败注入(--fail-api)→ 平台(回放后端 / 静态响应 / 未接入)→ 时延(--api-latency,登记的 timeout_s 到了回超时)
  → filter_response(keep / drop / 一律敏感的字段)→ {"type": "json", "data": …}
失败 msg 只有 api_platform 里的三种形态。SQL 的 --fail-all / --fail-script 对 API 不生效,API 用自己的 --fail-api。
"""
from __future__ import annotations

import dataclasses
import fnmatch
import pathlib
import sys
import time
import traceback
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from common.grmp.api_entry import (
    ApiEntry,
    ApiEntryError,
    build_request,
    check_window,
    entry_from_record,
    filter_response,
    parse_values,
)
from common.grmp.script import ScriptRecord

from . import api_platform as ap
from . import envelope
from .replay.model import platform_ids

# 第四种:白名单库里的条目正文解析不了。errors.py 还没有这个前缀常量,补上之前先在这里定义
MSG_REGISTRY = "管控接口登记不合法:%s"


def default_project_id(backend=None) -> str:
    """没给 --project-id 时的项目 ID:回放按世界种子(与世界里其他平台 ID 同源),连真库用固定种子。"""
    if backend is not None and hasattr(backend, "project_id"):
        return backend.project_id()
    return platform_ids.project_id(platform_ids.SQL_BACKEND_SEED)


def make_platform(backend, fixtures_dir: Optional[pathlib.Path], log=None):
    """平台一侧:回放后端自带 execute_api;连真库没有平台(NoPlatform)。给了静态响应目录就先查目录、没有再交给它们。"""
    base = backend if backend is not None and hasattr(backend, "execute_api") else ap.NoPlatform()
    return ap.FixturePlatform(fixtures_dir, base, log=log) if fixtures_dir is not None else base


@dataclasses.dataclass(frozen=True)
class ApiOptions:
    """管控 API 的开关(__main__ 的 --fail-api / --api-latency / --project-id / --api-fixtures)。"""

    project_id: str
    fail_patterns: Tuple[str, ...] = ()
    fail_status: int = ap.DEFAULT_FAIL_STATUS
    fail_code: str = ""            # 空 = 按状态码取 api_platform.FAIL_DEFAULTS
    fail_msg: str = ""
    latency_s: float = 0.0
    fixtures_dir: Optional[pathlib.Path] = None

    def __post_init__(self) -> None:
        if not 400 <= int(self.fail_status) <= 599:
            raise ValueError("--fail-api-status 须为 400–599,收到 %r" % self.fail_status)
        if self.latency_s < 0:
            raise ValueError("--api-latency 不能是负数,收到 %r" % self.latency_s)
        if not self.project_id:
            raise ValueError("project_id 不能为空(GRMP 要拿它拼平台请求路径)")

    def injected_error(self) -> ap.ApiPlatformError:
        code, msg = ap.fail_defaults(self.fail_status)
        return ap.ApiPlatformError(self.fail_status, self.fail_code or code, self.fail_msg or msg)


@dataclasses.dataclass(frozen=True)
class ApiOutcome:
    """一次 API 调用的结果:成功给 result(接口二的 result 对象),失败给 msg(三种形态之一)。"""

    result: Optional[Dict[str, Any]] = None
    msg: str = ""

    @property
    def ok(self) -> bool:
        return self.result is not None


def api_detail(record: ScriptRecord, log=None) -> Dict[str, Any]:
    """接口一里一条 API 条目的命令详情:与 SQL 同形,param 的 required 按登记。

    白名单正文还原不出登记时(库被手改坏了)退回公共写法(全部必填)并在 stderr 说出来 ——
    清单不能因为一条坏记录整页报错,调用这一条时再明确失败。
    """
    detail = record.to_api_detail()
    try:
        entry = entry_from_record(record)
    except ApiEntryError as exc:
        print("[GRMP] 管控 API %s 的白名单正文还原不出登记:%s" % (record.script_name, exc), file=log or sys.stderr,
              flush=True)
        return detail
    params = []
    for item in detail["param"]:
        declared = entry.param(item["param_name"])
        params.append({**item, "required": declared.required if declared is not None else True})
    return {**detail, "param": params}


class ApiInvoker:
    """接口二的 API 分支。platform 是有 execute_api(entry, typed, request, conn_name) 的对象:
    回放后端(ReplayBackend)、静态响应(FixturePlatform)或未接入(NoPlatform)。"""

    def __init__(self, options: ApiOptions, platform, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, log=None):
        self._opts = options
        self._platform = platform
        self._sleep = sleep
        self._clock = clock
        self._log = log         # None = 每次写当时的 sys.stderr

    @property
    def options(self) -> ApiOptions:
        return self._opts

    def fails_by_switch(self, name: str) -> bool:
        """API 名是否命中 --fail-api 的模式(fnmatch,'api.tpops.*' 这类)。"""
        return any(fnmatch.fnmatchcase(name, p) for p in self._opts.fail_patterns)

    def call(self, record: ScriptRecord, values: Mapping[str, str], conn_name: str) -> ApiOutcome:
        try:
            entry = entry_from_record(record)
        except ApiEntryError as exc:
            return ApiOutcome(msg=MSG_REGISTRY % exc)
        try:
            typed = parse_values(entry, values)
            check_window(entry, typed)
            request = build_request(entry, typed, {"project_id": self._opts.project_id})
        except ApiEntryError as exc:
            return ApiOutcome(msg=ap.param_invalid(exc))
        started = self._clock()
        payload, error = self._platform_call(entry, typed, request, conn_name)
        if self._delay(entry, started):
            return ApiOutcome(msg=ap.timed_out(entry.timeout_s))
        if error is not None:
            return ApiOutcome(msg=error.message())
        return ApiOutcome(result=envelope.result_json(filter_response(payload, entry.keep, entry.drop)))

    def _platform_call(self, entry: ApiEntry, typed: Mapping[str, Any], request,
                       conn_name: str) -> Tuple[Any, Optional[ap.ApiPlatformError]]:
        if self.fails_by_switch(entry.name):
            print("[GRMP] FAIL %s :: 测试开关 --fail-api" % entry.name, file=self._log or sys.stderr, flush=True)
            return None, self._opts.injected_error()
        try:
            return self._platform.execute_api(entry, typed, request, conn_name), None
        except ap.ApiPlatformError as exc:
            return None, exc
        except Exception:  # noqa: BLE001 —— 投影器 / 静态响应的程序错误:详情进 stderr,调用方看到平台的「服务器错误」
            print("[GRMP] 管控 API %s 执行出错:\n%s" % (entry.name, traceback.format_exc()),
                  file=self._log or sys.stderr, flush=True)
            return None, ap.ApiPlatformError(*ap.SERVER_ERROR)

    def _delay(self, entry: ApiEntry, started: float) -> bool:
        """加 --api-latency 的固定时延。登记的 timeout_s 先到就只等到 timeout_s,返回 True(超时)。"""
        elapsed = self._clock() - started
        if elapsed + self._opts.latency_s >= entry.timeout_s:
            self._sleep(max(0.0, entry.timeout_s - elapsed))
            return True
        if self._opts.latency_s > 0:
            self._sleep(self._opts.latency_s)
        return False
