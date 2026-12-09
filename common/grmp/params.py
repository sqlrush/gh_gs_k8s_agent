"""skill 传原生取值 → 协议要求的字符串取值。

协议规定所有类型的 param_value 都以字符串承载（整数写成 "10"）。
skill 里自然拿到的是 int/bool，转换放在入口做一次，两条路径共用。
"""
from __future__ import annotations

import re
from typing import Any

# 整串恰好是「YYYY-MM-DD HH:MM」(日期与时间之间可用 T)的时间串。中间件的 DateTime 只认 yyyy-MM-dd HH:mm:ss,
# 用户和模型给的时间常常只到分钟,原样下发整条脚本会被拒。只对登记类型为 DateTime 的参数补 :00(to_typed_param_value)。
_MINUTE_TIME_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})[ T]([0-9]{2}:[0-9]{2})$")
_DATETIME_TYPE = "DATETIME"


class ParamValueError(TypeError):
    """取值类型不受支持。"""


def to_param_value(value: Any) -> str:
    """把原生取值转成协议的字符串形式。

    刻意**不用 str() 兜底**：str(None) 会得到 "None"，作为 String 参数
    是合法字符串，会被原样贴进 SQL；str(1.5) 虽然会被 INTEGER 校验拒掉，
    但错误信息指向「取值不是十进制串」，而真正的问题是 skill 传了浮点数。
    在入口拒绝，错误信息才指得准。

    bool 必须在 int 之前判断：Python 的 bool 是 int 的子类，
    顺序反了 True 会变成 "1"，协议只认 "true"/"false"。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    raise ParamValueError(
        "参数取值类型 %s 不受支持（只接受 str/int/bool）。"
        "时间类参数请自行格式化成 'yyyy-MM-dd HH:mm:ss' 字符串。"
        % type(value).__name__
    )


def to_typed_param_value(value: Any, param_type: Any) -> str:
    """按登记类型转字符串:DateTime 参数只到分钟时补 :00(见 minute_to_second),其余同 to_param_value。

    param_type 取登记里的类型名(接口一的 data_type「DateTime」,或直连登记的规范形式「DATETIME」),大小写不论;
    取不到类型(None / 空串)时不补,原样下发。"""
    text = to_param_value(value)
    if str(param_type or "").upper() == _DATETIME_TYPE:
        return minute_to_second(text)
    return text


def minute_to_second(text: str) -> str:
    """「YYYY-MM-DD HH:MM」/「YYYY-MM-DDTHH:MM」→「YYYY-MM-DD HH:MM:00」;其余一律原样返回。

    已带秒、带毫秒、带时区、前后有空白、只有日期或只有时刻的都不碰;不判断日期是否合法(交给 DateTime 校验去拒)。"""
    m = _MINUTE_TIME_RE.match(text)
    return "%s %s:00" % (m.group(1), m.group(2)) if m else text
