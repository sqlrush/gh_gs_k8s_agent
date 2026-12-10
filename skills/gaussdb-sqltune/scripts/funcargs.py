"""占位符落在函数参数里、而那个位置只能是字符串常量时给什么合成值(date_trunc 的精度、to_char 的格式 …)。

归一化文本把这些常量也换成了 ?(`date_trunc(?, col)`)。兜底的 1 代进去成了 `date_trunc(1, col)`,真库 EXPLAIN 报
function date_trunc(integer, …) does not exist,整条调优拿不到计划(试跑发现)。函数签名是确定的:按「函数名 + 第几个
参数 + 共几个参数」直接给值,不靠列类型和左侧上下文猜。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import Optional, Tuple

# (函数名, 第几个参数(从 0 数), 共几个参数(None = 不限)) → 合成值。只收签名固定、该位置只能是字符串常量的。
STRING_ARGS = {
    ("date_trunc", 0, None): "'day'",
    ("date_part", 0, None): "'day'",
    ("to_char", 1, None): "'YYYY-MM-DD'",
    ("to_date", 0, None): "'2024-01-01'",
    ("to_date", 1, None): "'YYYY-MM-DD'",
    ("to_timestamp", 0, 2): "'2024-01-01 00:00:00'",     # 单参数的 to_timestamp(秒数) 要的是数字,不在此列
    ("to_timestamp", 1, None): "'YYYY-MM-DD HH24:MI:SS'",
    ("to_number", 0, None): "'1'",
    ("to_number", 1, None): "'9999999999'",
    ("split_part", 1, None): "','",
    ("timezone", 0, None): "'UTC'",
}

_FUNC_NAME_RE = re.compile(r"([a-z_][a-z0-9_$]*)\s*$")


def value_for(sql: str, start: int, end: int) -> Optional[Tuple[str, str]]:
    """sql[start:end] 是一个占位符。它若是上表里某个函数的字符串参数,返回 (合成值, 取值依据);否则 None。"""
    slot = call_slot(sql, start, end)
    if slot is None:
        return None
    func, index, nargs = slot
    value = STRING_ARGS.get((func, index, nargs)) or STRING_ARGS.get((func, index, None))
    if value is None:
        return None
    return value, "%s 的第 %d 个参数只能是字符串常量,按函数签名给值" % (func, index + 1)


def call_slot(sql: str, start: int, end: int) -> Optional[Tuple[str, int, int]]:
    """(函数名小写, 第几个参数, 共几个参数):占位符直接是某个函数调用的参数时;不在函数括号里返回 None。"""
    opened = _open_paren_before(sql, start)
    if opened is None:
        return None
    paren, index = opened
    head = _FUNC_NAME_RE.search(sql[:paren].lower())
    if not head:
        return None
    after = _commas_after(sql, end)
    if after is None:
        return None
    return head.group(1), index, index + 1 + after


def _open_paren_before(sql: str, start: int) -> Optional[Tuple[int, int]]:
    """往左找包住占位符的那个左括号:(位置, 中间隔了几个顶层逗号)。单引号里的内容跳过。"""
    depth, commas, i = 0, 0, start - 1
    while i >= 0:
        ch = sql[i]
        if ch == "'":
            i = sql.rfind("'", 0, i)
            if i < 0:
                return None
        elif ch == ")":
            depth += 1
        elif ch == "(":
            if depth == 0:
                return i, commas
            depth -= 1
        elif ch == "," and depth == 0:
            commas += 1
        elif ch == ";":
            return None
        i -= 1
    return None


def _commas_after(sql: str, end: int) -> Optional[int]:
    """往右数到配对的右括号为止有几个顶层逗号;括号没闭合(文本被截断)返回 None。"""
    depth, commas, i = 0, 0, end
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            i = sql.find("'", i + 1)
            if i < 0:
                return None
        elif ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return commas
            depth -= 1
        elif ch == "," and depth == 0:
            commas += 1
        i += 1
    return None
