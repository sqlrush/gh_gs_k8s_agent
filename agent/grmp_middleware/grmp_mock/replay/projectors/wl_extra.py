"""额外条目(v1.7.1 白名单取数:本行样例 site_samples、宽口径 adhoc.*、按申请导入的 ext.*)的专门投影器。

额外条目默认都走通用回答(replay/wl_generic.py:按正文认视图 → 视图全量行 → 内存 SQLite 执行替换参数后的正文),
本行样例与宽口径条目的正文都在它的覆盖范围内,所以这里目前是空表。通用回答表达不了的条目才在这里加:

    WL_PROJECTORS["site.xxx"] = fn            # 键 = 额外条目组里写的 projector(没写就是条目名)
    def fn(st, params) -> list[dict]          # 写法同 @projector 投影器;列以条目正文最外层 SELECT 为准

不用 @projector 登记:那张表是我方登记目录的投影器,一致性检查(check.py)会按登记目录逐条去跑。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping

WL_PROJECTORS: Dict[str, Callable[[Any, Mapping[str, str]], List[Mapping[str, Any]]]] = {}
