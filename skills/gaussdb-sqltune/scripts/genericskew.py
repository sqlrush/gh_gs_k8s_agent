"""通用计划遇上倾斜列(v1.7.3 rc5):`列 = $n` 的缓存计划不看绑定值,高频值被绑定时严重低估。

预编译语句(PBE)执行几次后改用通用计划:规划时不知道 $n 绑的是什么,`列 = $n` 的选择率按「平均一个值」估,
即 (1 − null 比例) / n_distinct(不超过最高频值的频率,与内核 var_eq_non_const 的口径一致)。列上取值倾斜时,
应用绑定的恰好是高频值,实际行数是估算的几倍到几十倍,统计信息一刷新,通用计划就可能在哈希连接与嵌套循环之间翻。

只认真正的绑定参数 $n(语句历史里归一化掉的常量写成 ?,那是定制计划,不归这里);要有这一列的列统计(高频值与频率)
和表的行数。最高频值的占比 ≥ SKEW_RATIO × 通用估算的选择率、且 ≥ MIN_TOP_FREQ 才报。数字都由列统计与表行数算出,
写明是按统计算的估算;实际执行的行数看执行历史里的计划(台账的「估算行数偏差」)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from typing import List, Optional, Tuple

import samplevals
from evidence import Finding

SKEW_RATIO = 5.0
MIN_TOP_FREQ = 0.05
KIND = "generic_plan_skew"
_EQ_PARAM = re.compile(r"(?<![\w.$])((?:[a-z_][a-z0-9_$]*\.)?[a-z_][a-z0-9_$]*)\s*=\s*(\$\d+)(?![\d\w])", re.I)
_STRING_LIT = re.compile(r"'(?:''|[^'])*'")

# 记账摘要只留前 80 字(发现的 detail 与 advice 各自截断):要紧的放前面 —— detail 先写「通用计划只估约 N 行、
# 高频值占比与约 M 行」,advice 先写止血(v1.7.3 rc6:原来的写法截断后只剩「估选择率…约 N 行；高频值 'G…」与英文开头)。
ADVICE = ("止血只针对这条语句（需人工执行）：用 SQL PATCH 绑 use_cplan 提示让它按绑定值生成定制计划，"
          "或给应用账号设 plan_cache_mode=force_custom_plan。缓存的通用计划不看绑定值，`%s` 按平均值估算；"
          "应用绑定高频值时行数被低估，统计信息刷新（含自动分析）后连接方式可能翻转（Hash Join 与 Nested Loop 互换），"
          "对照 Plan Changes / 执行历史里的前后计划。")
_VALUE_SHOWN = 16                    # 高频值写进 detail 时最多带几个字符(长值会把后面的读数挤出摘要)


def findings(ev, original_sql: str) -> List[Finding]:
    """证据包 + 替换占位符之前的原文 → 通用计划倾斜的发现(每个 `列 = $n` 至多一条)。"""
    sql = _STRING_LIT.sub("''", original_sql or "")
    pairs = list(dict.fromkeys((col.lower(), token) for col, token in _EQ_PARAM.findall(sql)))
    if not pairs:
        return []
    stats = samplevals.stats_index(getattr(ev, "columns", ()) or (), sql)
    rows_of = {str(getattr(t, "name", "")).lower(): float(getattr(t, "planner_tuples", 0) or 0)
               for t in getattr(ev, "tables", ()) or ()}
    out = []
    for col, token in pairs:
        stat = stats.get(col) or stats.get(col.split(".")[-1])
        found = _skew(stat, rows_of) if stat is not None else None
        if found:
            out.append(_finding(col, token, stat, *found))
    return out


def _skew(stat, rows_of) -> Optional[Tuple[float, float, float]]:
    """(表行数, 通用估算选择率, 最高频值占比);不倾斜或数据不够时 None。"""
    ntuples = rows_of.get(stat.table.lower().rsplit(".", 1)[-1], 0.0)
    if ntuples <= 0 or not stat.mcv_freqs:
        return None
    distinct = stat.distinct_count(ntuples)
    if distinct <= 1:
        return None
    top = max(stat.mcv_freqs)
    generic = min((1.0 - stat.null_frac) / distinct, top)
    if top < MIN_TOP_FREQ or generic <= 0 or top < SKEW_RATIO * generic:
        return None
    return ntuples, generic, top


def _finding(col: str, token: str, stat, ntuples: float, generic: float, top: float) -> Finding:
    value = stat.mcv[stat.mcv_freqs.index(top)]
    est, hot = ntuples * generic, ntuples * top
    where = "%s.%s = %s" % (stat.table.rsplit(".", 1)[-1], stat.column, token)
    shown = str(value) if len(str(value)) <= _VALUE_SHOWN else str(value)[:_VALUE_SHOWN] + "…"
    detail = ("%s：通用计划（不看绑定值）只估约 %.0f 行，高频值 '%s' 占 %.1f%%、约 %.0f 行，是通用估算的 %.1f 倍"
              "（按 1/n_distinct 估选择率 %.4f，按列统计与表行数算）" % (where, est, shown, top * 100, hot, hot / est, generic))
    return Finding(KIND, "warn", detail, ADVICE % where)
