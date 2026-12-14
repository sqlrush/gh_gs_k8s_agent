"""技能内部模块的守卫:被直接运行时,说明它是哪个技能的内部模块、该用哪个入口脚本,然后以退出码 2 退出。

起因(v1.6.1):模型直接运行了技能的内部模块(例如 gaussdb-sqltune 的 sqltrend.py)。模块没有
__main__,不连库、一个字也不输出、退出码 0,模型只能说「没有结果」。内部模块不能一声不吭:直接运行就要说清楚。

每个内部模块在文档字符串(及 from __future__)之后、其余 import 之前放 GUARD 那三行。守卫要在 import common
之前就能工作(有的模块一开头就 from common import …,直接运行时 common 不在 sys.path 上,会先抛异常栈),
所以守卫 import 的是同目录的 scripts/notentry.py —— 一个不到 10 行的薄壳:像入口脚本找 common/ 那样往上找到
本文件,用 runpy 按路径加载(不经 common 包的 __init__,不需要第三方库),再调这里的 refuse;找不到时自己说一句、
同样退出码 2。所以本文件只用标准库。说明正文只在这里;薄壳与守卫由 tools/inject_notentry.py 同步、注入,
tests/test_notentry_units.py 保证各技能的薄壳逐字节相同(薄壳不到 100 个 token,不会被代码扫描计为重复块)。

入口脚本不手写:同目录里不带守卫的 .py(本文件除外)就是入口;它与 SKILL.md 里写的入口一致由单测核对。
"""
from __future__ import annotations

import pathlib
import sys
from typing import Dict, List, Tuple

EXIT_CODE = 2
SELF = "notentry.py"
MARKER = "notentry.refuse(__file__)"
GUARD = ('if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)\n'
         "    import notentry\n"
         "    raise SystemExit(%s)\n" % MARKER)

_TREND = ("它算的「现状与趋势」(执行次数与耗时、按小时的趋势、执行历史里的计划变化)已经包含在 sqltune.py 按 sql_id 调优的"
          "输出里(sqltune.py --session <会话句柄> <sql_id> 的 ## Current Stats / ## Trend / ## Plan Changes;"
          "写语句也照常给),不用单独跑。")
_SQLFETCH = "按 sql_id 取 SQL 原文由入口脚本自动完成;只想看原文用 gaussdb-sqlfetch 技能。"

# 个别内部模块多给一句「它的结果在哪里」。键是(技能目录名, 模块文件名);提到的脚本必须是该技能的入口(单测核对)
HINTS: Dict[Tuple[str, str], str] = {
    ("gaussdb-sqltune", "sqltrend.py"): _TREND,
    ("gaussdb-sqltune", "sqltrendmd.py"): _TREND,
    ("gaussdb-sqltune", "writeskip.py"): "写语句的「现状与趋势」由 sqltune.py 按 sql_id 调优时自动给出。",
    ("gaussdb-sqltune", "sqlfetch.py"): _SQLFETCH,
    ("gaussdb-explain", "sqlfetch.py"): _SQLFETCH,
    ("gaussdb-proctune", "sqlfetch.py"): _SQLFETCH,
    ("gaussdb-sqlreview", "sqlfetch.py"): _SQLFETCH,
}


def skill_dir(script: pathlib.Path) -> pathlib.Path:
    """…/gaussdb-sqltune/scripts/sqltrend.py → …/gaussdb-sqltune(不在 scripts/ 下时就是所在目录)。"""
    parent = script.parent
    return parent.parent if parent.name == "scripts" else parent


def is_entry(path: pathlib.Path) -> bool:
    """不带守卫的 .py 是入口。读不了的文件不列(这里只是拼报错说明,不为它再报一次错)。"""
    if path.name == SELF or path.suffix != ".py":
        return False
    try:
        return MARKER not in path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def entries(scripts_dir: pathlib.Path) -> List[str]:
    """同目录里的入口脚本名,按文件名排序。"""
    return sorted(p.name for p in scripts_dir.glob("*.py") if is_entry(p))


def _entry_lines(here: pathlib.Path) -> List[str]:
    skill_md = skill_dir(here) / "SKILL.md"
    names = entries(here.parent) if skill_md.is_file() else []   # 不在技能目录里(如 common/)就不猜入口
    if not names:
        return ["请按技能 SKILL.md 的写法运行该技能的入口脚本。"]
    return ["请改用入口脚本(用法见 %s):" % skill_md] + ["  python3 %s …" % (here.parent / n) for n in names]


def message(path: str) -> str:
    here = pathlib.Path(path).absolute()          # 不解析符号链接:路径照模型敲的写,和 SKILL.md 里的一致
    skill = skill_dir(here).name
    head = "error: %s 是 %s 的内部模块,不单独运行:直接运行不会连库,也不会有任何结果。%s" % (
        here.name, skill, HINTS.get((skill, here.name), ""))
    return "\n".join([head] + _entry_lines(here)) + "\n"


def refuse(path: str) -> int:
    """打印说明到标准错误,返回退出码(守卫里 raise SystemExit(refuse(__file__)))。"""
    print(message(path), file=sys.stderr, end="")
    return EXIT_CODE


if __name__ == "__main__":
    raise SystemExit(refuse(__file__))
