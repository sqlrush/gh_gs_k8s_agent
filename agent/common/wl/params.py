"""白名单条目的参数:按登记类型严格校验后才发给 GRMP。

GRMP 把参数值文本替换进正文,参数值就是注入面。所以:
  - Integer:可带负号的整数,在 int64 范围内;
  - Boolean:true / false(大小写不论,统一成小写);
  - DateTime:YYYY-MM-DD HH:MM:SS,只到分钟的补 :00(与 1.7.0 同一规则),日期须合法;
  - Timestamp:10 位(秒)或 13 位(毫秒)数字;
  - String:默认只允许字母、数字、下划线、点、减号、冒号、空格和中文,长度不超过 128;
    参数说明里写了「允许字符：xyz」的按它放宽,但单引号、分号、反斜杠、换行与控制字符、`--`、`/*` 一律不放行。
dbName 路由参数由技能按会话自动填,不接受手工传;缺必填参数、多给未登记参数都在发出前报错。
宽口径条目(origin=adhoc)的 limit 不填按 200、上限 1000;带 begin_time / end_time 的窗口不超过 2 小时。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import re
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..grmp import routing
from ..grmp.params import minute_to_second

INT64_MIN, INT64_MAX = -(1 << 63), (1 << 63) - 1
STRING_MAX = 128
LIMIT_PARAM = "limit"
ADHOC_LIMIT_DEFAULT, ADHOC_LIMIT_MAX = 200, 1000
WINDOW_MAX = _dt.timedelta(hours=2)
_STRING_OK = re.compile(r"^[A-Za-z0-9_.\-: \u4e00-\u9fff]*$")
_NEVER = ("'", ";", "\\", "--", "/*", "*/", "\"")
_RELAX = re.compile(r"允许字符[:：]\s*(\S+)")
_INTEGER = re.compile(r"^-?[0-9]+$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
_TIMESTAMP = re.compile(r"^(?:[0-9]{10}|[0-9]{13})$")


@dataclasses.dataclass(frozen=True)
class ParamSpec:
    name: str
    type: str = "String"
    required: bool = True
    description: str = ""

    @property
    def kind(self) -> str:
        return self.type.strip().upper()


class ParamProblem(ValueError):
    """参数不合法:problems 逐条说明,一条都没发出去。"""

    def __init__(self, problems: Sequence[str]):
        super().__init__("；".join(problems))
        self.problems = tuple(problems)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or 0x2028 <= ord(ch) <= 0x2029 for ch in text)


def check_string(value: str, description: str = "") -> Optional[str]:
    """String 取值的问题;合格返回 None。"""
    if len(value) > STRING_MAX:
        return "长度 %d 超过 %d" % (len(value), STRING_MAX)
    if _has_control(value):
        return "含换行或控制字符"
    bad = [tok for tok in _NEVER if tok in value]
    if bad:
        return "含不允许的字符 %s" % " ".join(bad)
    relax = _RELAX.search(description or "")
    extra = set(relax.group(1)) - set("'\";\\") if relax else set()
    rest = "".join(ch for ch in value if ch not in extra)
    if not _STRING_OK.match(rest):
        odd = sorted({ch for ch in rest if not _STRING_OK.match(ch)})
        return "含不允许的字符 %s（只允许字母、数字、下划线、点、减号、冒号、空格和中文）" % " ".join(odd)
    return None


def _datetime(value: str) -> Tuple[Optional[str], Optional[str]]:
    text = minute_to_second(value.strip())
    if not _DATETIME.match(text):
        return None, "应为 YYYY-MM-DD HH:MM:SS"
    try:
        _dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None, "不是合法的日期时间"
    return text, None


def convert(spec: ParamSpec, raw: str) -> Tuple[Optional[str], Optional[str]]:
    """(规范化后的取值, 问题)。"""
    value = "" if raw is None else str(raw)
    kind = spec.kind
    if kind == "INTEGER":
        v = value.strip()
        if not _INTEGER.match(v) or not INT64_MIN <= int(v) <= INT64_MAX:
            return None, "应为整数（int64 范围内）"
        return v, None
    if kind == "BOOLEAN":
        v = value.strip().lower()
        return (v, None) if v in ("true", "false") else (None, "应为 true 或 false")
    if kind == "DATETIME":
        return _datetime(value)
    if kind == "TIMESTAMP":
        v = value.strip()
        return (v, None) if _TIMESTAMP.match(v) else (None, "应为 10 位秒或 13 位毫秒时间戳")
    if not value.strip():
        return None, "不能为空"
    problem = check_string(value, spec.description)
    return (None, problem) if problem else (value, None)


def _adhoc_rules(specs: Sequence[ParamSpec], values: Dict[str, str]) -> Tuple[Dict[str, str], List[str]]:
    out = dict(values)
    problems: List[str] = []
    names = {s.name for s in specs}
    if LIMIT_PARAM in names:
        if LIMIT_PARAM not in out:
            out[LIMIT_PARAM] = str(ADHOC_LIMIT_DEFAULT)
        elif _INTEGER.match(out[LIMIT_PARAM]) and not 1 <= int(out[LIMIT_PARAM]) <= ADHOC_LIMIT_MAX:
            problems.append("limit：应在 1–%d 之间" % ADHOC_LIMIT_MAX)
    return out, problems


def _window(values: Mapping[str, str], cap: Optional[_dt.timedelta]) -> Optional[str]:
    """begin_time / end_time 都在时:终点要晚于起点,给了上限时不超过上限。"""
    begin, end = values.get("begin_time"), values.get("end_time")
    if not begin or not end:
        return None
    try:
        b = _dt.datetime.strptime(begin, "%Y-%m-%d %H:%M:%S")
        e = _dt.datetime.strptime(end, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if e <= b:
        return "end_time 必须晚于 begin_time"
    if cap is not None and e - b > cap:
        return "时间窗不能超过 %d 小时（%s → %s）" % (cap.total_seconds() // 3600, begin, end)
    return None


def validate(specs: Sequence[ParamSpec], given: Mapping[str, str], *, target_db: str = "",
             adhoc: bool = False) -> Dict[str, str]:
    """校验并规范化,返回要发给 GRMP 的取值(新字典;dbName 自动带上)。有问题抛 ParamProblem。不改入参。"""
    by_name = {s.name: s for s in specs}
    problems: List[str] = []
    if routing.PARAM in given:
        problems.append("%s 由技能按会话自动填写，不要手工传" % routing.PARAM)
    unknown = sorted(k for k in given if k not in by_name and k != routing.PARAM)
    if unknown:
        problems.append("条目没有登记这些参数：%s（登记的是：%s）" % (
            "、".join(unknown), "、".join(s.name for s in specs if s.name != routing.PARAM) or "无"))
    values: Dict[str, str] = {}
    for spec in specs:
        if spec.name == routing.PARAM or spec.name not in given:
            continue
        value, problem = convert(spec, given[spec.name])
        if problem:
            problems.append("%s（%s）：%s" % (spec.name, spec.type, problem))
        else:
            values[spec.name] = value
    if adhoc:
        values, extra = _adhoc_rules(specs, values)
        problems += extra
    span = _window(values, WINDOW_MAX if adhoc else None)
    if span:
        problems.append(span)
    missing = [s.name for s in specs if s.required and s.name != routing.PARAM and s.name not in values
               and s.name not in given]
    if missing:
        problems.append("缺少必填参数：%s" % "、".join(missing))
    if problems:
        raise ParamProblem(problems)
    if any(s.name == routing.PARAM for s in specs):
        values = {routing.PARAM: target_db or routing.POSTGRES, **values}
    return values


def parse_pairs(pairs: Sequence[str]) -> Dict[str, str]:
    """命令行的 名=值 列表 → 字典;格式不对抛 ParamProblem。同名出现两次也报错。"""
    out: Dict[str, str] = {}
    problems: List[str] = []
    for pair in pairs or ():
        if "=" not in pair:
            problems.append("参数 %r 应写成 名=值" % pair)
            continue
        name, value = pair.split("=", 1)
        name = name.strip()
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
            problems.append("参数名 %r 不合法" % name)
        elif name in out:
            problems.append("参数 %s 给了两次" % name)
        else:
            out[name] = value
    if problems:
        raise ParamProblem(problems)
    return out
