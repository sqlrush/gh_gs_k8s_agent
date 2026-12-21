"""系统视图列字典(data/catalog_columns.json):列名反查视图、视图的列。只读,加载一次。

字典取自 openGauss 的 pg_catalog、information_schema、dbe_perf(来源见 data/README.md),只用来补充匹配;
文件缺失或读坏时退回空字典(load_error 写明原因),检索照常、只是少了这几项补充。
另有几个返回结果集的审计函数(functions:pg_query_audit 等)按产品文档登记了输出列,加载时并进视图与列名反查,
列名提示(申请里字典查不到的列)对它们同样生效;functions 记下这几个名字,按现象找视图时不算它们(不是视图,要带参数调用)。
"""
from __future__ import annotations

import dataclasses
import functools
import json
import os
import re
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Tuple

from . import sqlparse

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "catalog_columns.json")
DISTINCT_MAX_VIEWS = 6          # 一个列名只出现在这么几个视图里,才拿它反查视图(datname 这类到处都有的不用)
UNKNOWN_PRODUCT = "版本未知"
# 系统表的隐藏系统列(v1.7.3 rc6):字典按 attnum > 0 导出,不含它们;草稿用 c.oid 关联、取权限时不算「列不在这个来源里」,
# 也不拿它反查视图(反查只会配到恰好把 oid 当普通列的 pg_roles 等,给出误导的列提示)
SYSTEM_COLUMNS = frozenset({"oid", "tableoid", "ctid", "xmin", "xmax", "cmin", "cmax", "xc_node_id"})
_PRODUCT_VERSION = re.compile(r"^\S+\s+\d+(?:\.\d+)*")      # 「openGauss-lite 5.0.3 build …」取到版本号为止


@dataclasses.dataclass(frozen=True)
class SysColumns:
    views: Mapping[str, Tuple[str, ...]]
    columns: Mapping[str, Tuple[str, ...]]
    product: str = ""
    load_error: str = ""
    functions: FrozenSet[str] = frozenset()

    @property
    def label(self) -> str:
        """字典取自哪个产品版本(写进提示里,说明它和现场的 GaussDB 可能不同)。"""
        text = (self.product or "").strip()
        found = _PRODUCT_VERSION.match(text)
        return found.group(0) if found else (text or UNKNOWN_PRODUCT)

    def view_key(self, source: str) -> str:
        """数据来源在字典里的名字:原名(去 pg_catalog.)认不出时试同义归一后的名字;都没有返回空串。"""
        name = sqlparse.source_name(source)
        if name in self.views:
            return name
        from .match import canon                       # 延迟导入:match 也要用本模块
        alt = canon(name)
        return alt if alt in self.views else ""

    def columns_of(self, source: str) -> Optional[FrozenSet[str]]:
        key = self.view_key(source)
        return frozenset(self.views[key]) if key else None

    def columns_of_all(self, sources: Iterable[str]) -> Optional[FrozenSet[str]]:
        """几个来源的列并起来;有一个不在字典里就返回 None(列不确知)。"""
        out: FrozenSet[str] = frozenset()
        for src in sources:
            cols = self.columns_of(src)
            if cols is None:
                return None
            out = out | cols
        return out

    def views_of(self, column: str) -> Tuple[str, ...]:
        return self.columns.get((column or "").lower(), ())

    def distinct(self, column: str) -> bool:
        """列名够专门(只在少数几个视图里),能拿来反查视图。"""
        views = self.views_of(column)
        return bool(views) and len(views) <= DISTINCT_MAX_VIEWS


def _read(path: str) -> SysColumns:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    views = {str(k): tuple(str(c) for c in v) for k, v in dict(data.get("views") or {}).items()}
    columns: Dict[str, Tuple[str, ...]] = {str(k): tuple(str(x) for x in v)
                                           for k, v in dict(data.get("columns") or {}).items()}
    if not columns:                                   # 只存了视图 → 列时现算反查表
        for name in sorted(views):
            for col in views[name]:
                columns[col] = columns.get(col, ()) + (name,)
    funcs = {str(k): tuple(str(c).lower() for c in v) for k, v in dict(data.get("functions") or {}).items()
             if str(k) not in views}
    for name in sorted(funcs):                        # 审计函数的输出列并进视图与反查表(新字典,不改读到的数据)
        views = {**views, name: funcs[name]}
        for col in funcs[name]:
            columns = {**columns, col: columns.get(col, ()) + (name,)}
    return SysColumns(views, columns, str(dict(data.get("source") or {}).get("product", "")),
                      functions=frozenset(funcs))


@functools.lru_cache(maxsize=4)
def load(path: str = DATA_FILE) -> SysColumns:
    try:
        return _read(path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return SysColumns({}, {}, "", "列字典读不了(%s):%s" % (os.path.basename(path), exc))
