"""管控 API 的「平台」一侧:失败的三种回法(与客户端、交付文档逐字统一)、平台报错、静态响应目录。

接口二调管控 API 失败时,一律 HTTP 200 + status=failed、没有 result 键(envelope.fail_invoke),msg 只有三种形态:
  平台报错:   管控接口调用失败:HTTP <状态码> <error_code> <error_msg>
  超时:       管控接口调用超时(<秒>s)
  参数不合法: 管控接口参数不合法:<原因>
客户端按这三个前缀分类记进覆盖账本(未登记 / 平台报错 / 超时);前缀取自 common/grmp/errors.py,两边同一份。

连真库的后端没有管控平台:调用回「HTTP 501 NotImplemented 本环境未接入管控平台」—— 不回空结果,
空结果会被读成「平台上什么都没有」。本地联调可以给 --api-fixtures <目录>,按 <api 名>.json 回静态响应体。
"""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any, Dict, Mapping, Optional, Tuple

from common.grmp.errors import BAD_PARAMS_PREFIX, PLATFORM_PREFIX, TIMEOUT_PREFIX

# 前缀只在 common/grmp/errors.py 定义一份(客户端按它分类),这里只拼后半段
MSG_PLATFORM = PLATFORM_PREFIX + ":HTTP %d %s %s"
MSG_TIMEOUT = TIMEOUT_PREFIX + "(%ds)"
MSG_PARAM = BAD_PARAMS_PREFIX + ":%s"

# 平台报错的 error_code / error_msg 默认值,照华为云 GaussDB / TPOPS API 参考错误码表里的写法;
# 表里没有的状态码(如默认的 503)用最后一项。--fail-api-code / --fail-api-msg 可以改。
FAIL_DEFAULTS: Dict[int, Tuple[str, str]] = {
    400: ("DBS.280001", "参数错误。"),
    404: ("DBS.200002", "实例不存在。"),
    500: ("DBS.280005", "服务器错误。"),
}
FAIL_FALLBACK = ("DBS.280005", "服务暂不可用。")
DEFAULT_FAIL_STATUS = 503

NOT_IMPLEMENTED = 501
NOT_IMPLEMENTED_CODE = "NotImplemented"
NO_PLATFORM_MSG = "本环境未接入管控平台"
SERVER_ERROR = (500, "DBS.280005", "服务器错误。")


class ApiPlatformError(Exception):
    """平台回了非 2xx(或按平台报错的形态回给调用方的失败)。投影器、静态响应、失败注入都抛它。"""

    def __init__(self, status: int, code: str, msg: str):
        super().__init__("HTTP %d %s %s" % (status, code, msg))
        self.status = int(status)
        self.code = str(code)
        self.msg = str(msg)

    def message(self) -> str:
        return platform_failed(self.status, self.code, self.msg)


def platform_failed(status: int, code: str, msg: str) -> str:
    return MSG_PLATFORM % (int(status), code, msg)


def timed_out(seconds: int) -> str:
    return MSG_TIMEOUT % int(seconds)


def param_invalid(reason: object) -> str:
    return MSG_PARAM % reason


def fail_defaults(status: int) -> Tuple[str, str]:
    return FAIL_DEFAULTS.get(int(status), FAIL_FALLBACK)


def param_error(detail: str = "") -> ApiPlatformError:
    """平台侧的「参数错误」(投影器校验 offset / limit 这类平台自己管的取值时用)。"""
    code, msg = FAIL_DEFAULTS[400]
    return ApiPlatformError(400, code, msg + (" [%s]" % detail if detail else ""))


class NoPlatform:
    """连真库的后端:本环境没有管控平台。每次调用都回 501,不回空。"""

    def execute_api(self, entry, typed, request, conn_name: str) -> Any:
        raise ApiPlatformError(NOT_IMPLEMENTED, NOT_IMPLEMENTED_CODE, NO_PLATFORM_MSG)


class FixturePlatform:
    """静态响应目录(--api-fixtures):<api 名>.json 是平台原始响应体(过滤由调用方统一做)。
    目录里没有这个接口的文件时交给 fallback(回放后端或 NoPlatform)。"""

    def __init__(self, directory: pathlib.Path, fallback, log=None):
        self._dir = pathlib.Path(directory).expanduser().resolve()
        if not self._dir.is_dir():
            raise ValueError("--api-fixtures 目录不存在:%s" % self._dir)
        self._fallback = fallback
        self._log = log         # None = 每次写当时的 sys.stderr(重定向、单测捕获都认)

    @property
    def directory(self) -> pathlib.Path:
        return self._dir

    def path_for(self, name: str) -> Optional[pathlib.Path]:
        path = (self._dir / ("%s.json" % name)).resolve()
        # 名字来自登记(api.<产品>.<域>.<名>,已校验过),这里再挡一次目录穿越
        if path.parent != self._dir:
            return None
        return path if path.is_file() else None

    def execute_api(self, entry, typed: Mapping[str, Any], request, conn_name: str) -> Any:
        path = self.path_for(entry.name)
        if path is None:
            return self._fallback.execute_api(entry, typed, request, conn_name)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            # 本地联调的配置问题:原因只记在本进程 stderr,调用方看到的是平台的「服务器错误」
            print("[GRMP] 静态响应 %s 读不了:%s" % (path, exc), file=self._log or sys.stderr, flush=True)
            raise ApiPlatformError(*SERVER_ERROR) from exc
