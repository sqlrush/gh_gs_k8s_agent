"""登录输出里「这个库的 SQL 白名单」一节:按能力域分组(从 login.py 挪出,login.py 按原名导入)。

模块名不叫 render:各技能目录下都有一份 render.py,同一进程里先导入的那份会占住模块名(测试全量跑时就是这样),
只在本技能的 render.py 里加函数会导入失败。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import render  # noqa: E402


def by_skill(names: list[str]) -> str:
    """按 skill 前缀分组呈现 —— 91 条平铺出来没人看得下去，
    而「哪个 skill 有几条」正好回答「这个库支持哪些诊断能力」。"""
    groups: dict = {}
    for n in names:
        groups.setdefault(n.split(".", 1)[0], []).append(n)
    return render.table(
        ["能力域", "脚本数", "脚本名"],
        [[k, str(len(v)), render.truncate("、".join(v), 88)]
         for k, v in sorted(groups.items())])


def whitelist_summary(names: list[str]) -> str:
    """白名单已对齐时的单行分布摘要，避免每次登录输出 2 KB+ 全量脚本表挤占小上下文。"""
    groups: dict = {}
    for n in names:
        groups.setdefault(n.split(".", 1)[0], []).append(n)
    parts = [f"{k}({len(v)})" for k, v in sorted(groups.items())]
    return "按能力域分布：" + "、".join(parts) + "。"
