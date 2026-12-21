"""候选匹配 · 只调函数的草稿(v1.7.3 rc5)。

草稿没有数据来源、只调用函数取数时(SELECT f(…),比如按账号查权限、按对象查大小),原先只按关键词打分。为同一缺口拟过
申请、由人工加进白名单的条目,正文调用的正是这些函数,名字和说明里却没有「要什么」里的词,得分低于门槛就列不出来:
再次诊断时找不到它,又去重新申请。这里把「条目正文调用了草稿调用的取数函数」当作数据来源覆盖:
覆盖比例 = 草稿的取数函数里条目也调用了的比例;一个都没调用的照旧只按关键词。
聚合、转换、时间、字符串、窗口这类通用函数不算取数函数(哪条正文都可能有)。纯函数,不读写文件。
"""
from __future__ import annotations

from typing import Tuple

GENERIC_FUNCTIONS = frozenset("""
count sum avg min max stddev variance array_agg string_agg bool_and bool_or every
coalesce nullif greatest least round trunc ceil ceiling floor abs mod power sqrt
cast to_char to_number to_date to_timestamp date_trunc date_part extract age interval
now clock_timestamp current_timestamp current_date current_time localtimestamp localtime
statement_timestamp transaction_timestamp timeofday
lower upper length char_length octet_length substr substring trim btrim ltrim rtrim replace concat concat_ws
split_part position strpos left right lpad rpad regexp_replace regexp_matches regexp_like format md5
row_number rank dense_rank percent_rank cume_dist ntile lag lead first_value
unnest generate_series array_length array_to_string string_to_array
pg_size_pretty current_database current_schema current_user session_user user
""".split())
FUNC_BASE = 0.4               # 全部覆盖时 0.85 + 0.1 × 关键词分:与草稿点名来源、列都覆盖(需本地再加工)的同档
FUNC_WEIGHT = 0.45


def data_functions(parsed) -> Tuple[str, ...]:
    """草稿 / 条目调用的取数函数(小写、去重、按出现顺序),通用函数不算。"""
    names = (str(f).lower() for f in (getattr(parsed, "functions", None) or ()))
    return tuple(dict.fromkeys(f for f in names if f and f not in GENERIC_FUNCTIONS))


def function_draft(draft) -> bool:
    """解析正常、没有数据来源、调用了取数函数的草稿。"""
    return draft is not None and draft.ok and not draft.sources and bool(data_functions(draft))


def cover(entry_parsed, draft) -> Tuple[float, Tuple[str, ...], Tuple[str, ...]]:
    """(覆盖比例, 条目也调用了的函数, 条目没调用的函数);不是只调函数的草稿时 (0.0, (), ())。"""
    if not function_draft(draft):
        return 0.0, (), ()
    want = data_functions(draft)
    have = {str(f).lower() for f in (getattr(entry_parsed, "functions", None) or ())}
    matched = tuple(f for f in want if f in have)
    missing = tuple(f for f in want if f not in have)
    return len(matched) / float(len(want)), matched, missing


def score(ratio: float, keyword: float) -> float:
    return min(0.99, FUNC_WEIGHT * ratio + FUNC_BASE + 0.1 * keyword)
