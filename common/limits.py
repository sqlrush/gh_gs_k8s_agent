"""做不到的事怎么说(2026-11-30 定的口径)。

做不到的时候讲清四件事:做不到什么、真实原因、要开放什么(找谁)、开放后能做到什么。
各技能遇到同一种情况输出同一段话,模型原样转达,不各说各的;也不再用「未找到已验证方案」这类否定式结论
代替原因。不贴报错原文、不出现中间件地址与接口路径(v1.4.13 的规矩照旧)。

    limits.note("index_measure")                       → 一条
    limits.note("stale_stats", tables="t1", detail="从未 ANALYZE")
    limits.section(["index_measure", ("stale_stats", {...})])   → 「## 限制说明」一节

条目里的 {名字} 是调用方要填的具体信息(表名、功能名、脚本名);漏填当场 KeyError,不输出半截话。

**「无法查询的部分」同因只说一次(2026-12-01,v1.5.5)。** 现场噪音报告:一个实例经中间件全部失败时,
健康检查把同一段 500 字的提示逐维打了 20 遍(17KB)。`unavailable_section` 按原因分组、列出受影响的部分;
全部查不了时只给一句;报错里的「详情编号」不参与分组,汇总在句末。各技能的渲染层统一用它。
中间件只回「agent诊断脚本执行失败」的原因在这里换成人话(common/grmp/hints.plain_reason),不贴原文。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Sequence, Tuple, Union

from common.grmp import hints


@dataclass(frozen=True)
class Limit:
    what: str          # 做不到的事
    why: str           # 真实原因
    need: str          # 要开放什么 / 找谁(不开放的写替代办法)
    gain: str          # 开放后能做到什么;空串 = 这项不开放(生产安全要求),不写「做到之后」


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
    # 生产环境禁止查询 ASP 内存视图(2026-11-30 现场转来的华为说明:dbe_perf.local_active_session 等概率触发死循环、
    # 内存耗尽、主备倒换;建议改用落表的 gs_asp)。2026-12-01 v1.5.5:时段锁回看改为只读 gs_asp(lockwait.hist_*),
    # 原先「整项不开放」的 asp_forbidden 换成这一条 —— 已落表的照常回看,只有最近还没落表的那一段看不到。
    # {gap} 填看不到的那一段(如「11-30 18:40 – 19:00」),lockwait 的时段回看碰到这段空档时附上
    "asp_recent_gap": Limit(
        what="回看 {gap} 这一段的锁阻塞(谁挡了谁)",
        why="这一段的活跃会话样本还在数据库内存里、没有落进 gs_asp 表(内存里的样本攒满才落表,活跃会话少时可能要几个小时);"
            "读内存里的样本要查 ASP 内存视图,生产环境禁止查询这类视图 —— 查询有概率让数据库内存持续上涨直至主备倒换",
        need="内存样本按生产安全要求不开放查询,已落表的部分照常回看;这一段请结合同一时段的数据库运行日志与应用日志,"
             "也可以等样本落表后再回看一次;问题还在发生时直接问「现在谁挡了谁」(此刻的锁等待与阻塞链照常可查)",
        gain=""),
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
    if not gain:
        return "- **%s,这次做不到**:%s。\n  %s。" % (what, why, need)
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


# ---- 无法查询的部分(同因合并) --------------------------------------------------------------------

# 报错末尾的「(详情编号 E-xxxx,完整原文见本机日志 …)」:每次失败编号不同,不能拿来分组
_DETAIL = re.compile(r"[(（]\s*详情编号\s*(E-[0-9A-Za-z]+)[^)）]*[)）]")


def _reason_key(reason: str) -> Tuple[str, Tuple[str, ...]]:
    """(去掉详情编号、合并空白后的原因, 详情编号们)。

    2026-12-01 v1.5.5:原因里只有中间件「agent诊断脚本执行失败」那一句时,先换成人话(hints.plain_reason)——
    合并成一句、全部查不了说一句时都不再带「HTTP 400 / Bad Request / 执行失败」原文,详情编号照带。
    各技能(健康检查、WDR、内存分析……)走这里的都一样。
    """
    text = hints.plain_reason(reason) or "原因不明"
    ids = tuple(_DETAIL.findall(text))
    plain = re.sub(r"\s+", " ", _DETAIL.sub("", text)).strip().rstrip("。;;,,")
    return plain or "原因不明", ids


def _ids_note(ids: Sequence[str]) -> str:
    if not ids:
        return ""
    shown = "、".join(ids[:3]) + (" 等 %d 个" % len(ids) if len(ids) > 3 else "")
    return "(详情编号 %s,原文在本机诊断日志)" % shown


def unavailable_section(items: Iterable[Tuple[str, str]], total: int = 0) -> str:
    """「## 无法查询的部分」:同一原因只说一次,列出受影响的部分。items = [(部分名, 原因)]。

    total > 0 且全部部分都查不了、原因只有一种时,只给一句「这次全部 N 项都查不了」——不再逐项列。
    没有条目返回空串(调用方直接拼接)。"""
    order: List[str] = []
    parts: Dict[str, List[str]] = {}
    ids: Dict[str, List[str]] = {}
    for part, reason in items:
        key, found = _reason_key(reason)
        if key not in parts:
            order.append(key)
            parts[key], ids[key] = [], []
        if part not in parts[key]:
            parts[key] = parts[key] + [part]
        ids[key] = ids[key] + [i for i in found if i not in ids[key]]
    if not order:
        return ""
    n = sum(len(v) for v in parts.values())
    if total and n >= total and len(order) == 1:
        key = order[0]
        return "\n## 无法查询的部分\n\n这次全部 %d 项都查不了,原因相同:%s。%s\n" % (total, key, _ids_note(ids[key]))
    lines = ["- %s(%d 项):%s。%s" % ("、".join(parts[k]), len(parts[k]), k, _ids_note(ids[k])) for k in order]
    return "\n## 无法查询的部分\n\n" + "\n".join(lines) + "\n"
