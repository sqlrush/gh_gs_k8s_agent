"""预编译语句的通用计划与定制计划(扩展开关 replay_ext.generic_plan,默认关闭)。

开关关着时:执行历史、运行态、索引用量里的计划一律按「绑定参数执行时已知、但不是高频值」估(custom),EXPLAIN 带字面量
按字面量估 —— 与原来完全一样;下面这些键写了就报错(免得以为生效了)。

开关打开后的写法:

  sqls:
    - id: 2140558731
      plan_cache: generic        # 这条预编译语句用缓存的通用计划:执行历史、运行态、索引用量都按通用计划规划 ——
                                 # $n 不看取值,等值按 (1 − 空值比例) ÷ 不同值个数估,不超过最大的高频值频率
  plans:
    - id: 2140558731
      pick: cheapest             # 可选:条件成立的 variant 里取代价最小的(规划器的选择);默认 first = 取第一个成立的
      variants:
        - name: gplan_nl
          when: {plan_mode: generic, analyzed_after: {s.t: D0 01:43:27}}   # plan_mode:generic / custom
          tree: {..., rows: {generic: 2147}}       # rows 可按计划方式分开写;没写到的方式按统计算

计划方式:plan_cache: generic 的语句在执行历史、运行态、索引用量里是 generic;EXPLAIN 带字面量对上它时是 custom
(取值已知,按字面量估,高频值用它的频率)。没写 plan_cache 的语句方式为空串,plan_mode 条件对它不成立。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping

from ..world import WorldError
from . import replay_ext

FLAG = "generic_plan"
MODES = ("generic", "custom")
PICKS = ("first", "cheapest")
GENERIC, CUSTOM = MODES


def enabled(obj: Any) -> bool:
    return replay_ext.on(obj, FLAG)


def is_generic(st, sql) -> bool:
    """这条世界 SQL 按通用计划执行(开关打开、写了 plan_cache: generic)。"""
    if sql is None or not enabled(st):
        return False
    return str((sql.extra or {}).get("plan_cache", "")).lower() == GENERIC


def exec_mode(st, sql) -> str:
    """执行(执行历史、运行态、索引用量)时的计划方式:generic 或空串(原口径)。"""
    return GENERIC if is_generic(st, sql) else ""


def explain_mode(st, sql) -> str:
    """EXPLAIN 带字面量对上这条世界 SQL 时的计划方式:custom 或空串(原口径)。"""
    return CUSTOM if is_generic(st, sql) else ""


def rows_override(raw: Any, mode: str):
    """节点的 rows 覆盖值:数字照用;映射按计划方式取,没写到的方式返回 None(按统计算)。"""
    if isinstance(raw, Mapping):
        val = raw.get(mode) if mode else None
        return None if val is None else float(val)
    return float(raw)


def pick_of(entry: Mapping[str, Any]) -> str:
    return str(entry.get("pick", "first")).lower()


# ---------------------------------------------------------------- 载入时校验

def _walk_nodes(node: Any) -> Iterable[Mapping[str, Any]]:
    if not isinstance(node, Mapping):
        return
    yield node
    for key in ("input", "outer", "inner"):
        yield from _walk_nodes(node.get(key))


def validate(doc) -> None:
    """sqls[].plan_cache、plans[].pick、variants[].when.plan_mode、节点 rows 的映射写法:开关关着时写了报错,取值不对报错。"""
    on = enabled(doc)
    problems = []
    for sql in doc.raw.get("sqls") or []:
        if isinstance(sql, Mapping) and "plan_cache" in sql:
            val = str(sql.get("plan_cache")).lower()
            if not on:
                problems.append("sqls[id=%s].plan_cache 要先打开 replay_ext.generic_plan" % sql.get("id"))
            elif val not in MODES:
                problems.append("sqls[id=%s].plan_cache 只能是 generic / custom,收到 %r" % (sql.get("id"), sql.get("plan_cache")))
    for entry in doc.raw.get("plans") or []:
        if not isinstance(entry, Mapping):
            continue
        if "pick" in entry and (not on or pick_of(entry) not in PICKS):
            problems.append("plans[id=%s].pick 只能是 first / cheapest,且要先打开 replay_ext.generic_plan" % entry.get("id"))
        for var in entry.get("variants") or []:
            when = (var or {}).get("when") or {}
            if "plan_mode" in when and (not on or str(when["plan_mode"]).lower() not in MODES):
                problems.append("plans[id=%s] 的 variant %s:when.plan_mode 只能是 generic / custom,且要先打开 "
                                "replay_ext.generic_plan" % (entry.get("id"), (var or {}).get("name")))
            for node in _walk_nodes((var or {}).get("tree")):
                rows = node.get("rows")
                if isinstance(rows, Mapping) and (not on or set(map(str, rows)) - set(MODES)):
                    problems.append("plans[id=%s] 的 variant %s:rows 写成映射时键只能是 generic / custom,且要先打开 "
                                    "replay_ext.generic_plan" % (entry.get("id"), (var or {}).get("name")))
    if problems:
        raise WorldError(";".join(problems))
