"""管控 API 投影器的共用小件:实例 / 节点校验、分页、时间窗、平台报错。不叫 api_ 开头(不是投影器模块)。

平台报错照两份 API 参考的错误码表:
  实例不存在          404 DBS.200002 实例不存在。
  参数不对            400 DBS.280001 参数错误。[字段]
  容灾关系不存在      400 DBS.280638 容灾关系记录不存在。
  记录不存在          404 DBS.280011 资源不存在。(巡检记录、任务、备份按 ID 查不到;TPOPS 错误码表里 DBS.280011
                      另有「实例状态不正常」的说法,GaussDB 查不到任务另有 400 DBS.200543,联调拿到现场返回后校正)
分页:offset 是条数偏移(从 0 起,默认 0);TopSql 这类文档写「默认值为 1」的按页码(从 1 起)。limit 有上下限。
时间窗:取值可以是 13 位毫秒、ISO 8601 串(带 Z / 偏移)、不带时区的 "yyyy-mm-dd hh:mm:ss"(按 UTC);
  认不出回参数错误;只给一头的按默认跨度补另一头。
"""
from __future__ import annotations

from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ...api_platform import ApiPlatformError, param_error
from ..model import platform_nodes as pn
from ..model import platform_time as pt
from ..model.platform_ids import NodeIds

NOT_FOUND_INSTANCE = (404, "DBS.200002", "实例不存在。")
NOT_FOUND_RECORD = (404, "DBS.280011", "资源不存在。")
NO_DR_RELATION = (400, "DBS.280638", "容灾关系记录不存在。")
DEFAULT_LIMIT = 10
MAX_LIMIT = 100
DAY = 86400.0


def no_instance() -> ApiPlatformError:
    return ApiPlatformError(*NOT_FOUND_INSTANCE)


def no_record() -> ApiPlatformError:
    return ApiPlatformError(*NOT_FOUND_RECORD)


def no_dr() -> ApiPlatformError:
    return ApiPlatformError(*NO_DR_RELATION)


def instance_id(st) -> str:
    return pn.ids(st).instance_id


def check_instance(st, value: Any) -> None:
    """路径 / 请求体里的实例 ID 必须是本实例的。"""
    if str(value or "") != instance_id(st):
        raise no_instance()


def check_instance_opt(st, typed: Mapping[str, Any], key: str = "instance_id") -> bool:
    """可选的实例过滤:没给返回 True;给了但不是本实例返回 False(列表接口回空,不报错)。"""
    return key not in typed or str(typed[key]) == instance_id(st)


def node_of(st, value: Any) -> NodeIds:
    """节点 ID(也认节点名、主机名、数据 IP,平台前端常混用);认不出回参数错误。"""
    hit = pn.find_node(st, value)
    if hit is None:
        raise param_error("node_id")
    return hit


def nodes_of(st, values: Optional[Sequence[Any]], key: str = "node_ids") -> List[NodeIds]:
    """节点 ID 列表;不给 = 全部节点(主节点在前)。给了空列表或认不出的节点回参数错误。"""
    all_nodes = sorted(pn.ids(st).nodes, key=lambda n: n.role != "master")
    if values is None:
        return all_nodes
    if not values:
        raise param_error(key)
    picked = [node_of(st, v) for v in values]
    return [n for n in all_nodes if n in picked]


def _int(value: Any, key: str) -> int:
    if isinstance(value, bool):
        raise param_error(key)
    try:
        return int(value)
    except (TypeError, ValueError):
        raise param_error(key) from None


def page(items: Sequence[Any], typed: Mapping[str, Any], default_limit: int = DEFAULT_LIMIT,
         max_limit: int = MAX_LIMIT, page_number: bool = False) -> List[Any]:
    """按 offset / limit 截一页。page_number=True 时 offset 是页码(从 1 起)。"""
    limit = _int(typed.get("limit", default_limit), "limit")
    if not 1 <= limit <= max_limit:
        raise param_error("limit")
    if page_number:
        number = _int(typed.get("offset", 1), "offset")
        if number < 1:
            raise param_error("offset")
        start = (number - 1) * limit
    else:
        start = _int(typed.get("offset", 0), "offset")
        if start < 0:
            raise param_error("offset")
    return list(items[start:start + limit])


def scene_time(st, value: Any, key: str) -> float:
    at = pt.parse_time(st, value)
    if at is None:
        raise param_error(key)
    return at


def window(st, typed: Mapping[str, Any], start_key: str = "start_time", end_key: str = "end_time",
           default_span: float = DAY, required: bool = False) -> Tuple[float, float]:
    """请求里的时间窗 → (起, 止) 场景时刻。都不给:最近 default_span;只给一头按 default_span 补另一头。"""
    has_a, has_b = typed.get(start_key) not in (None, ""), typed.get(end_key) not in (None, "")
    if required and not (has_a and has_b):
        raise param_error(start_key if not has_a else end_key)
    b = scene_time(st, typed[end_key], end_key) if has_b else None
    a = scene_time(st, typed[start_key], start_key) if has_a else None
    if a is None and b is None:
        b = st.t
    if a is None:
        a = b - default_span
    if b is None:
        b = a + default_span
    if b < a:
        raise param_error(end_key)
    return a, b


def in_window(at: float, a: float, b: float) -> bool:
    return a <= at <= b


def text_match(value: str, pattern: Any) -> bool:
    """名称过滤:没给不过滤;以 * 开头按包含,否则按相等(两份文档的模糊匹配写法)。"""
    if pattern in (None, ""):
        return True
    text = str(pattern)
    return text[1:] in value if text.startswith("*") else value == text


def round2(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 2)
