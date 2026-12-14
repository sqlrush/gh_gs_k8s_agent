"""投影器:每条白名单脚本一个函数,`投影(state, 参数) → 行`。

写法:
    from . import projector

    @projector("health.overview")
    def overview(st, params):
        return [{"item": "...", "value": ...}]

- 参数 params 是调用方给的原始字符串(已去掉路由参数 dbName),类型已由 placeholder.render 校验过。
- 行用 dict,键是列名;值给 Python 原生值(数、datetime、timedelta、布尔、dict),由格式化层按列类型渲染。
  列名与列序以本版白名单脚本最外层 SELECT 为准(backend 会核对:少列补空并告警、多列丢弃并告警)。
- 时间一律用 st.local(场景时刻) 得到的本地时间,不要用 datetime.now()。
- 结果里不能出现 mock、scenario、test、剧本、题号这类字样。

管控 API 条目(v1.7.0,白名单里 script_type = API)另走一套:每个 api_*.py 模块导出

    API_PROJECTORS: Dict[str, Callable[[State, Mapping[str, Any], PlatformRequest], Any]]

键是登记名(api.gaussdb.instance.list),函数收 (state, 按登记类型转好的取值, GRMP 拼好的平台请求),返回平台的
原始响应体(dict / list,保留原生 JSON 类型;keep / drop 与敏感字段的过滤由 mock 统一做)。平台侧报错抛
grmp_mock.api_platform.ApiPlatformError。由 load_all_api() 汇总,重名报错。
"""
from __future__ import annotations

import importlib
import pkgutil
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

Projector = Callable[[Any, Mapping[str, str]], List[Mapping[str, Any]]]
ApiProjector = Callable[[Any, Mapping[str, Any], Any], Any]
REGISTRY: Dict[str, Projector] = {}
API_MODULE_PREFIX = "api_"


def projector(*names: str) -> Callable[[Projector], Projector]:
    def wrap(fn: Projector) -> Projector:
        for name in names:
            if name in REGISTRY and REGISTRY[name] is not fn:
                raise ValueError("脚本 %s 的投影器重复登记(%s 与 %s)" % (name, REGISTRY[name].__module__, fn.__module__))
            REGISTRY[name] = fn
        return fn
    return wrap


_loaded = False


def load_all() -> Dict[str, Projector]:
    """导入本包下全部模块(各模块用 @projector 登记自己)。"""
    global _loaded
    if not _loaded:
        for info in pkgutil.iter_modules(__path__):
            if not info.name.startswith("_"):
                importlib.import_module("%s.%s" % (__name__, info.name))
        _loaded = True
    return REGISTRY


_api_registry: Optional[Dict[str, ApiProjector]] = None


def merge_api_tables(modules: Iterable[Any]) -> Dict[str, ApiProjector]:
    """把各模块的 API_PROJECTORS 合成一张表。没导出表、或同一个接口在两个模块里都登记了,直接报错。"""
    merged: Dict[str, ApiProjector] = {}
    owners: Dict[str, str] = {}
    for module in modules:
        table = getattr(module, "API_PROJECTORS", None)
        if not isinstance(table, Mapping):
            raise ValueError("%s 没有导出 API_PROJECTORS(接口名 → 投影函数)" % module.__name__)
        for name, fn in table.items():
            if name in merged:
                raise ValueError("管控 API %s 的投影器重复登记(%s 与 %s)" % (name, owners[name], module.__name__))
            merged[name], owners[name] = fn, module.__name__
    return merged


def load_all_api() -> Dict[str, ApiProjector]:
    """汇总本包下全部 api_*.py 的 API_PROJECTORS(首次调用时导入并缓存)。返回新字典,调用方改了不影响缓存。"""
    global _api_registry
    if _api_registry is None:
        names = sorted(i.name for i in pkgutil.iter_modules(__path__) if i.name.startswith(API_MODULE_PREFIX))
        _api_registry = merge_api_tables(importlib.import_module("%s.%s" % (__name__, n)) for n in names)
    return dict(_api_registry)
