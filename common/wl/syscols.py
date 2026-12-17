"""系统视图列字典(data/catalog_columns.json):列名反查视图、视图的列。只读,加载一次。

字典取自 openGauss 的 pg_catalog、information_schema、dbe_perf(来源见 data/README.md),只用来补充匹配;
文件缺失或读坏时退回空字典(load_error 写明原因),检索照常、只是少了这几项补充。
"""
from __future__ import annotations

import dataclasses
import functools
import json
import os
from typing import Dict, FrozenSet, Iterable, Mapping, Optional, Tuple

from . import sqlparse

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "catalog_columns.json")
DISTINCT_MAX_VIEWS = 6          # 一个列名只出现在这么几个视图里,才拿它反查视图(datname 这类到处都有的不用)


@dataclasses.dataclass(frozen=True)
class SysColumns:
    views: Mapping[str, Tuple[str, ...]]
    columns: Mapping[str, Tuple[str, ...]]
    product: str = ""
    load_error: str = ""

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
    return SysColumns(views, columns, str(dict(data.get("source") or {}).get("product", "")))


@functools.lru_cache(maxsize=4)
def load(path: str = DATA_FILE) -> SysColumns:
    try:
        return _read(path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return SysColumns({}, {}, "", "列字典读不了(%s):%s" % (os.path.basename(path), exc))
