"""统一入口的异常契约。

**换一种数据库访问方式时，只应改「访问模块」本身，skill 一行不改。**
要做到这点，跨过门面的东西必须收敛。异常类型是最容易漏的一样：
如果 skill 里写着

    _QUERY_ERRORS = (common.DBError, GrmpError, RunError)

那么每加一种访问方式，这一行就要在每个 skill 里改一遍 —— 门面白做。

所以取数失败一律归一到 QueryError：skill 只认这一个类型。
新增访问方式时，新 Runner 抛 QueryError（或其子类）即可。

**哪些错误不归一**（同样重要）：

    ColumnError        列名重名/无名 —— 脚本定义缺陷
    ParamError         参数类型不对/缺参 —— 调用方写错了
    SessionUnavailable 该路径不提供持久会话 —— 能力缺口

这三类被降级逻辑接住就等于永远发现不了：列悄悄少几个、参数悄悄不生效、
hypopg 悄悄给出错误结论。它们必须穿透降级、直接炸出来。
"""
from __future__ import annotations


class QueryError(Exception):
    """一次取数失败 —— 网络不通、SQL 执行报错、目标实例查不到等。

    这类失败是「可预期的运行时状况」，skill 的降级逻辑应当接住它，
    把对应维度标为不可用，而不是让整个命令崩掉。
    """


class GrmpError(QueryError):
    """中间件返回的业务错误，或响应结构不符合协议。

    继承 QueryError，使 skill 只需 catch 一个类型 ——
    换一种访问方式时，skill 的降级逻辑不用动。

    定义放在这里(v1.7.0 前在 client.py):管控 API 的几类失败要继承它,而直连路径(runner.py)也要抛
    「本环境未开通」—— 两边都从这里取,免得 runner 反过来依赖 client。client.GrmpError 仍可照旧导入。
    """


# -- 管控 API(v1.7.0,巡检镜像设计 §4.3)------------------------------------------------
# 中间件转发平台失败时 msg 的三种开头(与中间件实现、交付文档同一口径,照抄,不改字):
#   管控接口调用失败:HTTP <状态码> <error_code> <error_msg>
#   管控接口调用超时(<秒>s)
#   管控接口参数不合法:<原因>
# 另有极少见的第四种「管控接口登记不合法:<原因>」:白名单库里这条接口的登记正文被改坏、中间件解析不了时才出现。
# 它是平台侧(中间件)的配置问题,不是调用方传错参数 —— 归 platform_error,别和参数不合法混在一起。
PLATFORM_PREFIX = "管控接口调用失败"
TIMEOUT_PREFIX = "管控接口调用超时"
BAD_PARAMS_PREFIX = "管控接口参数不合法"
REGISTRY_PREFIX = "管控接口登记不合法"
REGISTRY_INVALID_TEXT = "中间件里这条接口的登记不合法"
VERSION_UNSUPPORTED_TEXT = "现场版本不支持该接口"

# 覆盖账本里的状态名(common/mgmt 的 Coverage 用同一组字)
NOT_ENABLED = "not_enabled"
PLATFORM_ERROR = "platform_error"
TIMEOUT = "timeout"
BAD_PARAMS = "bad_params"


class ApiError(GrmpError):
    """一次管控 API 调用没拿到数据。四个子类对应覆盖账本的四种状态(status),技能只 catch GrmpError 也接得住。

    api 是登记名(api.<gaussdb|tpops>.<域>.<名>);status 见上面四个常量。"""

    status = PLATFORM_ERROR

    def __init__(self, api: str, message: str):
        super().__init__(message)
        self.api = api


class ApiNotEnabled(ApiError):
    """接口一清单里没有这条(或走的是直连路径):本环境未开通。**不是故障** —— 巡检跳过它,写进「查不了的部分」。"""

    status = NOT_ENABLED


class ApiVersionUnsupported(ApiNotEnabled):
    """标了「新版」的接口(只在较新的产品文档里有),平台回 HTTP 404 且不是实例不存在一类:现场版本没有这个接口。
    与清单里没有同等对待 —— 记 not_enabled,说明写 VERSION_UNSUPPORTED_TEXT(交付文档第六节第 5 点)。"""


class ApiPlatformError(ApiError):
    """平台返回 4xx/5xx(经中间件转述),或中间件本身没把调用办成。status_code 是平台的 HTTP 状态码,解析不出时为 None。"""

    status = PLATFORM_ERROR

    def __init__(self, api: str, message: str, status_code=None, error_code: str = ""):
        super().__init__(api, message)
        self.status_code = status_code
        self.error_code = error_code


class ApiRegistryInvalid(ApiPlatformError):
    """中间件里这条接口的登记正文解析不了(msg 以 REGISTRY_PREFIX 开头)。按平台侧故障记 platform_error;
    重试没用,要现场核对白名单库里的这条登记。"""

    status = PLATFORM_ERROR


class ApiTimeout(ApiError):
    """平台或本地等待超时。seconds 是超时秒数(中间件 msg 里给的,或本地用的那个值)。"""

    status = TIMEOUT

    def __init__(self, api: str, message: str, seconds=None):
        super().__init__(api, message)
        self.seconds = seconds


class ApiBadParams(ApiError):
    """参数不合法:中间件按登记校验没过,或本地按同一份登记先校验没过(没发请求)。是调用方的问题,重试没用。"""

    status = BAD_PARAMS
