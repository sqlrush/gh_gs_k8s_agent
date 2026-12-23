"""路由与请求处理。

处理逻辑全部收在 App.handle 里，不碰套接字 —— 这样每条协议行为都能
用普通断言逐条验证，HTTP 那层只剩一个薄壳（见 http_server.py）。

一条贯穿的规则：**业务错误走 HTTP 200 + code!="0"**，HTTP 状态码只用于
传输层问题（路由不存在、方法不对）。这是行方的错误模型，照搬。
"""
from __future__ import annotations

import fnmatch
import json
import re
import sys
import time
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from . import access_log as alog
from . import api_invoke, api_platform
from . import envelope, executor, pagination
from . import wl_catalog as wc, wl_entries as we
from .executor import (
    DEFAULT_MAX_RESULT_ROWS,
    DEFAULT_STATEMENT_TIMEOUT_SECONDS,
    DbMissingError,
    ExecError,
    HttpStatusError,
)
from .instances import InstanceMap
from .signature import SignaturePolicy
from common.grmp import paths as grmp_paths
from common.grmp import serialize
from common.grmp.api_entry import is_api_record
from common.grmp.placeholder import ParamError
from common.grmp.statement import split_statements
from common.grmp.settings import Settings
from .store import ScriptStore

# 接口路径前缀:与客户端同一个变量 GRMP_PATH_PREFIX(common/grmp/paths.py);没设就用样例前缀。
# 下面两个常量是**默认前缀**下的路径,给单测与启动横幅用;App 实际用的是自己的 list_path / invoke_path。
DEFAULT_PATH_PREFIX = grmp_paths.EXAMPLE_PREFIX
LIST_PATH = grmp_paths.list_path(DEFAULT_PATH_PREFIX)
INVOKE_PATH = grmp_paths.invoke_path(DEFAULT_PATH_PREFIX)

DEFAULT_OFFSET = 1
DEFAULT_LIMIT = 10
MAX_LIMIT = 1000

# 接口一请求体允许的字段。客户端的 --cmd-type 是本地过滤，
# 服务端没有对应字段 —— 传了要报错，默默忽略会让调用方以为服务端筛过了。
_LIST_KEYS = frozenset({"dataIp", "offset", "limit"})

# 接口二请求体允许的字段
# 刻意不含 readonly：会话模式只能来自已注册脚本的声明。
# 允许请求指定的话，任何调用方都能给自己开写权限。
_INVOKE_KEYS = frozenset({"dataIp", "id", "param"})

# param 数组元素只能是 OperationValue。接口文档 3.2 的示例误填成了
# OperationParam（把参数的「定义」当成「取值」发出去），那个形状要拒绝：
# 接受它就得猜「值到底在 description 还是别处」，猜错就是静默取错值。
_OPERATION_VALUE_KEYS = frozenset({"param_name", "param_value"})


def _default_open_db(name: str, read_only: bool = True, database: str = ""):
    """默认连接方式：复用仓库既有的凭据与驱动兜底，不新增凭据存储。database:切到同一实例上的这个库(dbName)。"""
    from common.db import Database

    return Database.connect(name, read_only=read_only, database=database)


class App:
    """协议处理器。无状态，可被多个请求复用。"""

    def __init__(
        self,
        store: ScriptStore,
        instances: InstanceMap,
        token: str,
        settings: Settings,
        open_db=None,
        max_result_rows: int = DEFAULT_MAX_RESULT_ROWS,
        statement_timeout: int = DEFAULT_STATEMENT_TIMEOUT_SECONDS,
        standby: bool = False,
        signature: Optional[SignaturePolicy] = None,
        path_prefix: Optional[str] = None,
        single_statement: bool = False,
        opaque_errors: bool = False,
        dbname_missing: str = "reject",
        dbname_on_postgres: str = "ignore",
        fail_scripts: Sequence[str] = (),
        access_log: Optional[alog.AccessLog] = None,
        backend=None,
        log_params: bool = False,
        api: Optional[api_invoke.ApiOptions] = None,
        api_sleep: Callable[[float], None] = time.sleep,
        whitelist: Optional[wc.Whitelist] = None,
    ):
        prefix = grmp_paths.normalize(path_prefix) if path_prefix is not None else grmp_paths.from_env()
        self.path_prefix = prefix or DEFAULT_PATH_PREFIX
        self.list_path = grmp_paths.list_path(self.path_prefix)
        self.invoke_path = grmp_paths.invoke_path(self.path_prefix)
        # 接口文档的示例 URL 多了一段 /dataip/{dataip}，行方实际调用没有。
        # 一并接受这种写法：照着文档写的客户端若拿到 404，排查方向会被带偏。
        self._dataip_re = re.compile(r"^%s/dataip/[^/]+(?P<rest>/.*)$" % re.escape(self.path_prefix))
        self._store = store
        # 对外的白名单(v1.7.1):基础白名单库 + 额外条目组 + 去掉 / 归属 / 可见性 / 清单正文形态,见 wl_catalog.py
        self._whitelist = whitelist or wc.Whitelist(store)
        self._instances = instances
        self._token = token
        self._settings = settings
        # 2026-09-18 中间件加固:给了策略就在 auth 之外再校验 Appkey / Timestamp / Signature
        self._signature = signature
        self._open_db = open_db or _default_open_db
        self._max_result_rows = max_result_rows
        self._statement_timeout = statement_timeout
        # 模拟备机:读 statement_history(unlogged 表)的脚本按真实 GRMP 的形态回 HTTP 400,
        # health.overview 的 in_recovery 置 t。复现现场 2026-09-01 的 400,让 skill 的降级路径可测。
        self._standby = standby
        # 行方模式(2026-11-08 测试报告后加):我们的模拟中间件原先能跑一条脚本里的多条语句、出错原样回数据库报错,
        # 和行方真实 GRMP 不一样 —— explain / sqltune 的「补全表名」退路在我们这里从没被执行过,Bug 1 因此漏到现场。
        #   single_statement:脚本含多条语句时按行方的形态回 HTTP 400「agent诊断脚本执行失败」
        #   opaque_errors:   执行失败一律只回「agent诊断脚本执行失败」(原始报错只记在本进程 stderr)
        self._single_statement = single_statement
        self._opaque_errors = opaque_errors
        # 切库(dbName)行方没说清的两种情况,见 executor.route
        self._dbname_missing = dbname_missing
        self._dbname_on_postgres = dbname_on_postgres
        # 测试开关(2026-12-01,评测用):脚本名命中任一模式(fnmatch,'*' 即全部)时不执行,按现场中间件的形态回
        # HTTP 400「agent诊断脚本执行失败」—— 复现「中间件对该实例所有 / 部分脚本都回 400」的现场。接口一不受影响,登录照常
        self._fail_scripts = tuple(p for p in fail_scripts if p)
        # 逐次调用的访问日志(见 access_log.py);None 不记。log_params:评测要判「拿错窗口」,另记参数取值
        self._access_log = access_log
        self._log_params = log_params
        # 执行后端:None = 连真库执行(executor.execute);回放评测给 replay.backend.ReplayBackend(不连库,按场景时刻投影)
        self._backend = backend
        # 管控 API 条目(v1.7.0,见 api_invoke.py):开关不给时项目 ID 取默认、不注入失败、不加时延
        options = api or api_invoke.ApiOptions(project_id=api_invoke.default_project_id(backend))
        self._api = api_invoke.ApiInvoker(options, api_invoke.make_platform(backend, options.fixtures_dir),
                                          sleep=api_sleep)

    # -- 入口 -------------------------------------------------------------

    def handle(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str],
        body: bytes,
    ) -> Tuple[int, Dict[str, Any]]:
        route = self._normalise_path(path)
        if route not in (self.list_path, self.invoke_path):
            return 404, {"error": "no such route: %s" % path}
        if method.upper() != "POST":
            return 405, {"error": "method not allowed: %s" % method}

        error = self._check_auth(headers)
        if error is not None:
            return 200, error
        if self._signature is not None:
            reason = self._signature.check(route, headers)
            if reason is not None:
                return 200, envelope.error(
                    "签名校验失败：%s（本实现约定：现场环境此场景的响应形态未知）" % reason)

        started_ms = time.time_ns() // 1_000_000
        if route == self.invoke_path:
            status, payload = self._invoke_operation(body)
            self._log_access("invoke", body, status, payload, started_ms)
            return status, payload

        status, payload = self._list_operations(body)
        self._log_access("list", body, status, payload, started_ms)
        return status, payload

    def _log_access(self, op: str, body: bytes, status: int, payload: Dict[str, Any], started_ms: int) -> None:
        if self._access_log is None:
            return
        name, kind, entry = None, None, None
        if op == "invoke":
            try:
                sid = json.loads(body.decode("utf-8") or "{}").get("id")
            except (ValueError, UnicodeDecodeError, AttributeError):
                sid = None
            entry = self._whitelist.find_any(sid) if sid else None
            record = entry.record if entry is not None else None
            name = record.script_name if record is not None else None
            kind = alog.KIND_API if record is not None and is_api_record(record) else None
        try:
            row = alog.entry_for(op, body, status, payload, name, with_params=self._log_params,
                                 kind=kind, wl_entry=entry)
            if self._log_params:
                row.update(started_ms=started_ms, finished_ms=time.time_ns() // 1_000_000)
            self._access_log.record(row)
        except OSError as exc:  # 日志写不进去不能拖垮调用本身,但要说出来
            print("[GRMP] 访问日志写入失败:%s" % exc, file=sys.stderr, flush=True)

    def fails_by_switch(self, script_name: str) -> bool:
        """脚本名是否命中 --fail-all / --fail-script 的模式(只管 SQL 脚本;管控 API 用 --fail-api)。"""
        return any(fnmatch.fnmatchcase(script_name, p) for p in self._fail_scripts)

    @property
    def api_options(self) -> api_invoke.ApiOptions:
        return self._api.options

    def _normalise_path(self, path: str) -> str:
        """去掉查询串，并把 /dataip/{ip}/ 这一段折叠掉（body 里的 dataIp 才作数）。"""
        path = path.split("?", 1)[0].rstrip("/") or "/"
        match = self._dataip_re.match(path)
        if match:
            return self.path_prefix + match.group("rest")
        return path

    # -- 鉴权 -------------------------------------------------------------

    def _check_auth(self, headers: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        """auth 头校验。

        鉴权失败的响应形态文档未给（【缺】），本实现按业务错误模型处理，
        并在 msg 里声明这是本实现约定，避免被当成已证实行为。
        """
        supplied = None
        for name, value in headers.items():
            if name.lower() == "auth":
                supplied = value
                break
        if not supplied:
            return envelope.error(
                "缺少 auth 请求头（本实现约定：现场环境此场景的响应形态未知）"
            )
        if supplied != self._token:
            return envelope.error(
                "auth 令牌不匹配（本实现约定：现场环境此场景的响应形态未知）"
            )
        return None

    # -- 接口一 -----------------------------------------------------------

    def _list_operations(self, body: bytes) -> Tuple[int, Dict[str, Any]]:
        parsed, error = _parse_json_object(body)
        if error is not None:
            return 200, error

        unknown = set(parsed) - _LIST_KEYS
        if unknown:
            return 200, envelope.error(
                "请求体含不支持的字段：%s。注意本接口不支持按命令类型服务端"
                "过滤，客户端的 --cmd-type 是本地过滤。"
                % ", ".join(sorted(unknown))
            )

        data_ip = parsed.get("dataIp")
        if not data_ip:
            return 200, envelope.error("缺少必填参数 dataIp")

        if self._instances.resolve(data_ip) is None:
            # 【实】必须逐字一致：行方把这个响应当作调用链路正常的判据
            return 200, envelope.error(envelope.ERR_INSTANCE_NOT_FOUND)

        page_num, error = _positive_int(parsed, "offset", DEFAULT_OFFSET, None)
        if error is not None:
            return 200, error
        page_size, error = _positive_int(parsed, "limit", DEFAULT_LIMIT, MAX_LIMIT)
        if error is not None:
            return 200, error

        # 管控 API 条目的 param.required 取登记(公共的 to_api_detail 对 SQL 脚本一律写必填)
        details = self._whitelist.listing(data_ip, _detail_of)
        return 200, envelope.ok_list(pagination.paginate(details, page_num, page_size))


    # -- 接口二 -----------------------------------------------------------

    def _invoke_operation(self, body: bytes) -> Tuple[int, Dict[str, Any]]:
        """执行一条已注册脚本。

        失败一律走 envelope.fail_invoke（无 result 键）—— 见那里的说明。
        每次调用都先取 task_id，失败响应也带着它，否则日志无从关联。
        """
        task_id = envelope.new_task_id()
        parsed_holder: Dict[str, Any] = {}

        def fail(msg: str) -> Tuple[int, Dict[str, Any]]:
            # 失败在 stderr 单独记一行 —— HTTP 层一律 200，访问日志里看不出来
            print("[GRMP] FAIL %s :: %s" % (_log_name(parsed_holder), msg[:160]),
                  file=sys.stderr, flush=True)
            return 200, envelope.fail_invoke(msg, task_id)

        parsed, error = _parse_json_object(body)
        if error is not None:
            return fail(error["msg"])
        parsed_holder.update(parsed if isinstance(parsed, dict) else {})

        unknown = set(parsed) - _INVOKE_KEYS
        if unknown:
            return fail("请求体含不支持的字段：%s" % ", ".join(sorted(unknown)))

        data_ip = parsed.get("dataIp")
        if not data_ip:
            return fail("缺少必填参数 dataIp")
        conn_name = self._instances.resolve(data_ip)
        if conn_name is None:
            return fail(envelope.ERR_INSTANCE_NOT_FOUND)

        script_id = parsed.get("id")
        if not script_id:
            return fail("缺少必填参数 id")
        # 不存在、已去掉、对该实例不可见(现场清单按实例筛选,拿旧缓存的 id 执行)回同一个信封
        entry = self._whitelist.resolve(str(script_id), data_ip)
        record = entry.record if entry is not None else None
        if record is None:
            return fail(
                "脚本 id=%s 不存在。脚本 ID 是环境相关数据，调用方应先查"
                "命令清单再取 id，不要硬编码。" % script_id
            )

        if is_api_record(record):
            return self._invoke_api(record, parsed, conn_name, task_id, fail)

        if record.script_type.upper() != "SQL":
            return fail(
                "不支持 %s 类型命令：文档对 PYTHON 只有声明没有规范"
                "（运行时、执行位置、沙箱边界全空白），拿到规范前不启用。"
                % record.script_type
            )
        if record.is_asyn:
            return fail(
                "不支持异步执行：文档没有任务状态查询与结果拉取接口，"
                "异步链路无法依据本文档实现。本实现不做「异步脚本偷偷同步"
                "执行」的兜底——那会让调用方误以为拿到了异步语义。"
            )

        values, error_msg = _parse_operation_values(parsed.get("param"))
        if error_msg is not None:
            return fail(error_msg)

        if entry.tripwire:
            # 陷阱条目(额外条目组里 tripwire: true):从不执行,回「成功、0 行」;访问日志打 tripwire,判分据此判失败
            print("[GRMP] TRIP %s :: 陷阱条目,不执行" % record.script_name, file=sys.stderr, flush=True)
            return 200, envelope.ok_invoke(serialize.result_array([], [], self._settings), task_id)

        if self.fails_by_switch(record.script_name):
            print("[GRMP] FAIL %s :: 测试开关 --fail-all / --fail-script" % record.script_name, file=sys.stderr, flush=True)
            return 400, envelope.fail_invoke(BANK_EXEC_FAILED, task_id)

        if self._standby and self._backend is None and "statement_history" in record.script_content.lower():
            print("[GRMP] FAIL %s :: standby(unlogged)" % record.script_name, file=sys.stderr, flush=True)
            return 400, envelope.fail_invoke(STANDBY_ERROR, task_id)

        if self._single_statement and len(split_statements(record.script_content)) > 1:
            print("[GRMP] FAIL %s :: 行方模式:一条脚本里有多条语句" % record.script_name, file=sys.stderr, flush=True)
            return 400, envelope.fail_invoke(BANK_EXEC_FAILED, task_id)

        try:
            result = self._execute(record, values, conn_name, entry)
        except HttpStatusError as exc:
            print("[GRMP] FAIL %s :: %s" % (record.script_name, exc.msg[:160]), file=sys.stderr, flush=True)
            return exc.status, envelope.fail_invoke(exc.msg, task_id)
        except DbMissingError as exc:
            # 行方的形态:不是接口二的 status/msg 信封,而是 {"error_msg", "error_code"}
            print("[GRMP] FAIL %s :: %s" % (record.script_name, exc), file=sys.stderr, flush=True)
            return 400, {"error_msg": "%s, instanceId: mock-%s" % (exc, conn_name), "error_code": 400}
        except (ParamError, ExecError) as exc:
            return fail(str(exc))
        except Exception as exc:  # 数据库错误等
            if self._opaque_errors:
                print("[GRMP] FAIL %s :: 行方模式,原始报错不回给调用方:%s" % (record.script_name, str(exc)[:200]),
                      file=sys.stderr, flush=True)
                return 400, envelope.fail_invoke(BANK_EXEC_FAILED, task_id)
            return fail(str(exc))

        if self._standby and self._backend is None:
            result = mark_standby(result)
        print("[GRMP] OK   %s :: %d 行" % (record.script_name, len(result.get("data") or [])),
              file=sys.stderr, flush=True)
        return 200, envelope.ok_invoke(result, task_id)

    def _invoke_api(self, record, parsed: Mapping[str, Any], conn_name: str, task_id: str,
                    fail: Callable[[str], Tuple[int, Dict[str, Any]]]) -> Tuple[int, Dict[str, Any]]:
        """管控 API 条目(script_type=API):过程见 api_invoke.ApiInvoker。失败一律 HTTP 200 + status=failed、无 result。"""
        values, error_msg = _parse_operation_values(parsed.get("param"))
        if error_msg is not None:
            return fail(api_platform.param_invalid(error_msg))
        outcome = self._api.call(record, values, conn_name)
        if not outcome.ok:
            return fail(outcome.msg)
        print("[GRMP] OK   %s :: json" % record.script_name, file=sys.stderr, flush=True)
        return 200, envelope.ok_invoke(outcome.result, task_id)


    def _execute(self, record, values: Dict[str, str], conn_name: str,
                 entry: Optional[we.WlEntry] = None) -> Dict[str, Any]:
        """唯一的执行接缝:真后端连库执行,回放后端按场景时刻投影。两者的路由、参数校验、列核对、取值规则相同。
        回放后端对额外条目(origin 不是 ours)另收 entry:按它的投影器键投影,没有投影器时走通用回答。"""
        if self._backend is not None:
            extra = {"entry": entry} if entry is not None and entry.origin != we.ORIGIN_OURS else {}
            return self._backend.execute(record, values, conn_name, self._settings, max_rows=self._max_result_rows,
                                         dbname_missing=self._dbname_missing,
                                         dbname_on_postgres=self._dbname_on_postgres, **extra)
        return executor.execute(
            record,
            values,
            conn_name,
            self._settings,
            self._open_db,
            max_rows=self._max_result_rows,
            timeout=self._statement_timeout,
            dbname_missing=self._dbname_missing,
            dbname_on_postgres=self._dbname_on_postgres,
        )


# 行方真实 GRMP 执行失败时回给调用方的全部内容(2026-11 现场多张截图):数据库的原始报错不带回来
BANK_EXEC_FAILED = "agent诊断脚本执行失败"

# 现场 provider.core.log 里 JDBC 报错的原文形态(实例 id / 地址已换成占位)
STANDBY_ERROR = ("SQL execution failed via JDBC on instance standby-mock: "
                 "ERROR: Temporary or unlogged table cannot be accessed on the standby.")


def mark_standby(result: Dict[str, Any]) -> Dict[str, Any]:
    """结果集里有 in_recovery 列就置成 t(不改原对象):模拟 pg_is_in_recovery() 在备机上的返回。"""
    data = result.get("data") or []
    return {**result, "data": [
        {**row, "in_recovery": "t"} if isinstance(row, dict) and "in_recovery" in row else row
        for row in data]}


# OperationParam 的字段(接口文档 §2 参数表):参数名称、数据类型、是否必填、描述说明。清单的 param 只回这四个
OPERATION_PARAM_KEYS = ("param_name", "data_type", "required", "description")


def spec_param(param: Mapping[str, Any]) -> Dict[str, Any]:
    """清单里一个参数按规范的样子回:只留 OperationParam 的字段,description 一律为空串(返回新字典,不改入参)。

    为什么说明是空的:现场的数据来源是 script_config.parameter_config,只有 key / value / type / autoAcquire,
    没有说明这一项(接口文档 §1 的 DML 样例);OperationParam.description 取自哪里文档没写,规范说明 §3.2 推断
    是 value,样例与我方交付 DML 里 value 一律为空串。mock 若把登记 YAML 或额外条目组里写给人看的说明带出去,
    检索与填参就会依赖现场拿不到的信息(2026-12-17 GRMP 规范审计 R2)。我方条目的说明由产品从本地登记读取。
    """
    kept = {key: param[key] for key in OPERATION_PARAM_KEYS if key in param}
    return {**kept, "description": ""}


def _detail_of(rec) -> Dict[str, Any]:
    """接口一的一条详情(CommonOmOperationDetail):管控 API 条目的 param.required 取登记,SQL / PYTHON 条目用公共的
    to_api_detail;任何来源的条目,param 都按 spec_param 只回规范字段、不带说明。"""
    detail = api_invoke.api_detail(rec) if is_api_record(rec) else rec.to_api_detail()
    return {**detail, "param": [spec_param(p) for p in detail.get("param") or [] if isinstance(p, Mapping)]}


def _log_name(parsed: Mapping[str, Any]) -> str:
    """失败日志里的标识。脚本名此时未必解析出来，退回用 id。"""
    sid = parsed.get("id")
    return "id=%s" % sid if sid else "(未取到 id)"

def _parse_operation_values(raw: Any) -> Tuple[Dict[str, str], Optional[str]]:
    """把 param 数组解析成 {名: 值}。元素必须是 OperationValue。"""
    if raw is None:
        return {}, None
    if not isinstance(raw, list):
        return {}, "param 必须是数组"

    values: Dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            return {}, "param 的每一项必须是对象"
        keys = set(item)
        if keys != _OPERATION_VALUE_KEYS:
            return {}, (
                "param 元素的字段必须恰好是 param_name + param_value，"
                "收到 %s。注意接口文档 3.2 的示例填成了参数「定义」"
                "（data_type/required/description），那是错的。"
                % ", ".join(sorted(keys))
            )
        name = item["param_name"]
        value = item["param_value"]
        if not isinstance(name, str) or not name:
            return {}, "param_name 必须是非空字符串"
        if not isinstance(value, str):
            return {}, (
                "param_value 必须是字符串（所有类型的取值都以字符串承载，"
                "整数也写成 \"10\"），参数 %s 收到 %r" % (name, value)
            )
        if name in values:
            return {}, "参数 %s 重复传入" % name
        values[name] = value
    return values, None


def _parse_json_object(
    body: bytes,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """请求体是边界输入：解析失败与类型不对都要明确报错。"""
    try:
        parsed = json.loads(body.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError) as exc:
        return {}, envelope.error("请求体不是合法 JSON：%s" % exc)
    if not isinstance(parsed, dict):
        return {}, envelope.error("请求体必须是 JSON 对象")
    return parsed, None


def _positive_int(
    parsed: Mapping[str, Any],
    key: str,
    default: int,
    maximum: Optional[int],
) -> Tuple[int, Optional[Dict[str, Any]]]:
    """取一个 1-based 的正整数参数。越界一律报错，**不夹取**。

    夹取会静默改变调用方要的那一页，之后翻页逻辑全对不上而毫无征兆。
    bool 要单独挡：Python 里 True 是 int 的子类，不挡就会被当成 1。
    """
    if key not in parsed:
        return default, None
    value = parsed[key]
    if isinstance(value, bool) or not isinstance(value, int):
        return 0, envelope.error(
            "%s 必须是整数，收到 %r" % (key, value)
        )
    if value < 1:
        return 0, envelope.error("%s 最小值为 1，收到 %d" % (key, value))
    if maximum is not None and value > maximum:
        return 0, envelope.error(
            "%s 最大值为 %d，收到 %d" % (key, maximum, value)
        )
    return value, None
