"""做不到的事怎么说(2026-11-30 定的口径)。

做不到的时候讲清四件事:做不到什么、真实原因、要开放什么(找谁)、开放后能做到什么。
各技能遇到同一种情况输出同一段话,模型原样转达,不各说各的;也不再用「未找到已验证方案」这类否定式结论
代替原因。不贴报错原文、不出现中间件地址与接口路径(v1.4.13 的规矩照旧)。

    limits.note("index_measure")                       → 一条
    limits.note("stale_stats", tables="t1", detail="从未 ANALYZE")
    limits.section(["index_measure", ("stale_stats", {...})])   → 「## 限制说明」一节

条目里的 {名字} 是调用方要填的具体信息(表名、功能名、脚本名);漏填当场 KeyError,不输出半截话。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, Mapping, Tuple, Union


@dataclass(frozen=True)
class Limit:
    what: str          # 做不到的事
    why: str           # 真实原因
    need: str          # 要开放什么 / 找谁
    gain: str          # 开放后能做到什么


LIMITS: Dict[str, Limit] = {
    # 索引收益实测:hypopg 虚拟索引要与随后的 EXPLAIN 落在同一会话(skills/gaussdb-sqltune/scripts/hypoindex.py)
    "index_measure": Limit(
        what="索引收益实测",
        why="实测要在同一个数据库会话里先建虚拟索引、再看执行计划;经中间件取数时每次调用都是独立连接,"
            "一条脚本里也不允许写多条语句,上一步建的虚拟索引下一步就没了",
        need="中间件团队为只读诊断脚本开放「一条脚本多条语句、在同一会话里执行、返回最后一条的结果」,"
             "并且数据库支持虚拟索引(enable_hypo_index)",
        gain="索引建议能给出实测的执行计划代价前后对比"),
    # 改写等价性:verify.py 的行哈希比对要真正执行两条 SQL
    "result_equivalence": Limit(
        what="改写前后的查询结果是否一致",
        why="白名单只允许对用户的 SQL 做 EXPLAIN(只出估算计划,不执行);核对结果要真正执行改写前后两条 SQL",
        need="中间件团队开放「在只读、限时、抽样的条件下执行用户给的查询」,并由用户决定是否允许执行这两条 SQL",
        gain="改写能标「结果一致,已核对」"),
    # 统计信息陈旧:代价推演的校准闸不放行(skills/gaussdb-sqltune/scripts/derivation.py)
    "stale_stats": Limit(
        what="收益的量化估算",
        why="{tables} 的统计信息陈旧({detail}),规划器的行数与代价估算不可信,代价推演按设计不给数字",
        need="请 DBA 对 {tables} 做一次 ANALYZE",
        gain="重新调优就能给出代价推演的收益估算"),
    "track_functions": Limit(
        what="存储过程的调用次数与耗时排行",
        why="数据库参数 track_functions 是 none,数据库没有统计存储过程的调用次数与耗时",
        need="请 DBA 评估开销后把 track_functions 打开(pl 或 all),开启后才能采集到这部分数据",
        gain="存储过程排行有数据,存储过程调优能看到运行时耗时"),
    "proc_source_denied": Limit(
        what="取存储过程 {name} 的源码",
        why="库开了对象隔离,执行账号查不到这个过程的定义,也没有 ADM_SOURCE 的读权限",
        need="请 DBA 给执行账号授 ADM_SOURCE 的读权限,或直接导出这个过程的源码提供给我们",
        gain="能对这个过程做完整分析"),
    "proc_source_no_adm": Limit(
        what="取存储过程 {name} 的源码",
        why="执行账号查不到这个过程的定义;本库是 {compat},没有 ADM_SOURCE 视图可以兜底",
        need="请 DBA 确认执行账号能看到这个过程所在的 schema,或直接导出这个过程的源码提供给我们",
        gain="能对这个过程做完整分析"),
    "proc_source_too_long": Limit(
        what="取存储过程 {name} 的完整源码",
        why="源码(包内过程要取整个包体)超过 {limit} 行,取回的内容不完整,按截断的源码分析出来的结论不可靠",
        need="请 DBA 导出这个过程(或所在包)的源码提供给我们",
        gain="能对这个过程做完整分析"),
    "script_unregistered": Limit(
        what="{feature}",
        why="中间件白名单里没有登记这条脚本({script}),或登记的内容与本版不一致",
        need="请中间件团队按部署自检生成的白名单补齐 SQL 导入,导完再跑一次部署自检",
        gain="{feature}恢复正常"),
    "opaque_failure": Limit(
        what="{feature}",
        why="中间件只回了「执行失败」,没有带回数据库的原始报错;最常见的原因是白名单与本版不一致,或执行账号没有对应权限",
        need="请中间件团队按出错时间查中间件日志,并跑一次部署自检核对白名单",
        gain="{feature}恢复正常"),
}

Item = Union[str, Tuple[str, Mapping[str, str]]]


def note(key: str, **info: str) -> str:
    """一条说明(Markdown 列表项)。info 填条目里的 {名字}。"""
    lim = LIMITS[key]
    what, why, need, gain = (part.format(**info) for part in (lim.what, lim.why, lim.need, lim.gain))
    return "- **%s,这次做不到**:%s。\n  要做到需要:%s。\n  做到之后:%s。" % (what, why, need, gain)


def section(items: Iterable[Item]) -> str:
    """「## 限制说明」一节;没有条目时返回空串。同一条只出现一次。"""
    lines, seen = [], set()
    for item in items:
        key, info = (item, {}) if isinstance(item, str) else item
        text = note(key, **dict(info))
        if text not in seen:
            seen.add(text)
            lines.append(text)
    if not lines:
        return ""
    return ("\n## 限制说明\n\n以下是这次做不到的部分与真实原因(请原样转告用户,并说明需要谁做什么):\n\n"
            + "\n".join(lines) + "\n")
