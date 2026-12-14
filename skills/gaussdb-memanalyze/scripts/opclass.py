"""内存上下文名 / 执行计划节点名 → 算子类型(纯函数,不连库)。

2026-12-01 v1.5.5 缘由:现场反馈 —— 内存分析把「把 resource_track_level 从 query 改成 operator」当首要建议,
而生产参数固定;现场也说开了算子级采集,内存冲高时仍是盲区。所以「哪类算子在占内存」改为不依赖参数:
此刻按会话拆内存上下文(gs_session_memory_detail),上下文名映射到算子类型;事后用 SQL 级的排序 / 哈希连接
统计与执行计划推断(plan_kind)。

**映射表以真实实例为准。** openGauss 5.0.3(openGauss-lite 5.0.3,线程池开,work_mem 16MB)2026-12-01 实测:一个会话对
demo_mem.big_orders(200 万行)跑只读大查询、用 pg_sleep 把执行器状态拖住,另一个会话采 gs_session_memory_detail:

    哈希连接   HashJoin_<线程号>、Hash_<线程号>(父 ExecutorState)→ Hash_ 下 HashTableContext → HashBatchContext(13.6 MB)
    哈希聚合   Agg_<线程号>(1 MB)→ AggContext(16 MB)→ TupleHashTable(16 MB)
    排序       Sort_<线程号> → TupleSort main
    窗口函数   WindowAgg_<线程号> → WindowAgg_Partition、WindowAgg_Aggregates(窗口前的排序仍是 Sort_ / TupleSort main)
    物化       Material_<线程号>(元组暂存在节点上下文自身)
    集合运算   SetOp_<线程号> → SetOp hash table(16 MB)→ TupleHashTable;另有一个 SetOp
    WITH 暂存  CteScan_<线程号>(16.5 MB,元组暂存在节点上下文自身)
    其他节点   SeqScan_ / SubqueryScan_ / NestLoop_ / Limit_ / Append_ 以及 ExecutorState、ExprContext(都在 KB 级)

节点上下文名 = 计划节点类型 + "_" + 执行线程号,父上下文是 ExecutorState。非执行器的名字同样取自 openGauss 5.0.3 全量采样
(StorageTopMemoryContext 等每个线程一份,父是 ThreadTopMemoryContext)。TempSmallContextGroup 取自 GaussDB 25.1.32
官方文档(GS_SESSION_MEMORY_DETAIL:小于 8 KB 的上下文汇总成这一行,usedsize 是个数不是字节)。

**没在实例上见过的名字不猜**(含 GaussDB 的向量化算子):挂在执行器下的归「其他执行器内存」,其余归「其他(未归类)」。
GaussDB 实例上实测到新名字后,补进 _NODE_TAGS / _NAMED,并在单测里记一笔实测来源。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import re
from types import MappingProxyType
from typing import Optional

# ---- 类别 --------------------------------------------------------------------------------------
HASH_JOIN = "哈希连接"
HASH_AGG = "聚合（哈希聚合）"
SORT = "排序"
WINDOW = "窗口函数"
MATERIAL = "物化"
SETOP = "集合运算（EXCEPT / INTERSECT）"
CTE = "WITH 子查询暂存"
EXEC_OTHER = "其他执行器内存"
PLANNER = "生成执行计划"
CACHE = "元数据 / 计划缓存"
STORAGE = "存储层（每个线程一份）"
BASE = "线程 / 会话基础内存"
SMALL = "小上下文汇总"
UNKNOWN = "其他（未归类）"

# 真正吃 work_mem 的算子;EXEC_OTHER 是执行器里认不出或本身不大的部分
OPERATORS = (HASH_JOIN, HASH_AGG, SORT, WINDOW, MATERIAL, SETOP, CTE)
EXECUTOR = OPERATORS + (EXEC_OTHER,)

# ---- openGauss 5.0.3 实测到的执行器节点类型(节点上下文名去掉 _<线程号>) ------------------------------------
_NODE_TAGS = MappingProxyType({
    "HashJoin": HASH_JOIN, "Hash": HASH_JOIN,
    "Agg": HASH_AGG,
    "Sort": SORT,
    "WindowAgg": WINDOW,
    "Material": MATERIAL,
    "SetOp": SETOP,
    "CteScan": CTE,
    # 见过、本身只占 KB 级的节点
    "SeqScan": EXEC_OTHER, "SubqueryScan": EXEC_OTHER, "NestLoop": EXEC_OTHER,
    "Limit": EXEC_OTHER, "Append": EXEC_OTHER,
})

# ---- openGauss 5.0.3 实测到的具名上下文 ----------------------------------------------------------------------
_NAMED = MappingProxyType({
    "HashTableContext": HASH_JOIN, "HashBatchContext": HASH_JOIN,
    "AggContext": HASH_AGG,
    "TupleSort main": SORT,
    "WindowAgg_Partition": WINDOW, "WindowAgg_Aggregates": WINDOW,
    "SetOp hash table": SETOP, "SetOp": SETOP,
    "ExecutorState": EXEC_OTHER, "ExprContext": EXEC_OTHER,
    "StorageTopMemoryContext": STORAGE,
    "LocalSysCacheTopMemoryContext": CACHE, "LocalSysCacheShareMemoryContext": CACHE,
    "LocalSysCacheMyDBMemoryContext": CACHE, "SessionCacheMemoryContext": CACHE,
    "CachedPlan": CACHE, "CachedPlanSource": CACHE, "CachedPlanQuery": CACHE, "SPI Plan": CACHE,
    "PLpgSQL function cache": CACHE,
    "OptimizerTopMemoryContext": PLANNER, "OptimizerContext": PLANNER, "PlannerContext": PLANNER,
    "ThreadTopMemoryContext": BASE, "DefaultTopMemoryContext": BASE, "CBBTopMemoryContext": BASE,
    "CommunicationTopMemoryContext": BASE, "ExecutorTopMemoryContext": BASE, "SessionTopMemoryContext": BASE,
    "DFXTopMemoryContext": BASE, "MessageContext": BASE, "ErrorContext": BASE, "AlignContext": BASE,
    "RowDescriptionContext": BASE, "TransactionAbortContext": BASE, "QueryResourceTrackContext": BASE,
    "PortalHeapMemory": BASE, "Portal hash": BASE, "LOCALLOCK hash": BASE, "PrivateRefCount": BASE,
    "TempSmallContextGroup": SMALL,
})

# 生成执行计划时的临时上下文:PathGenerateContext_1 / PlanGenerateContext_2 / QueryRewriteContext_3(openGauss 5.0.3 实测)
_PLANNER_PREFIX = ("PathGenerateContext_", "PlanGenerateContext_", "QueryRewriteContext_")
# 子上下文跟着父上下文归类(openGauss 5.0.3 实测:缓存下挂索引名、类型缓存;存储层下挂 ResourceOwnerCxt)
_PARENT_ONLY = MappingProxyType({
    "LocalSysCacheMyDBMemoryContext": CACHE, "LocalSysCacheShareMemoryContext": CACHE,
    "SessionCacheMemoryContext": CACHE, "CachedPlanSource": CACHE,
    "StorageTopMemoryContext": STORAGE,
})
# TupleHashTable 本身认不出是谁的哈希表,看父上下文(openGauss 5.0.3:AggContext 下是哈希聚合,SetOp hash table 下是集合运算)
_HASHTABLE = "TupleHashTable"
_NODE = re.compile(r"^([A-Za-z]+)_\d+(?:_\d+)*$")


def node_tag(name: str) -> Optional[str]:
    """节点上下文名(HashJoin_281452979017376)→ 节点类型(HashJoin);不是这种形状返回 None。"""
    m = _NODE.match(name or "")
    return m.group(1) if m else None


def _by_parent(parent: str) -> Optional[str]:
    if not parent:
        return None
    tag = node_tag(parent)
    if tag is not None and tag in _NODE_TAGS:
        return _NODE_TAGS[tag]
    if parent in _PARENT_ONLY:
        return _PARENT_ONLY[parent]
    named = _NAMED.get(parent)
    return named if named in EXECUTOR else None


def classify(contextname: str, parent: str = "") -> str:
    """一个内存上下文 → 类别。parent 取不到(按名字汇总的 L2)时只看名字。"""
    name, parent = str(contextname or "").strip(), str(parent or "").strip()
    if name == _HASHTABLE:
        return _by_parent(parent) or EXEC_OTHER
    tag = node_tag(name)
    if tag in _NODE_TAGS:
        return _NODE_TAGS[tag]
    if name in _NAMED:
        return _NAMED[name]
    if name.startswith(_PLANNER_PREFIX):
        return PLANNER
    if tag is not None and parent == "ExecutorState":
        return EXEC_OTHER               # 节点形状、挂在执行器下,但这个节点类型没实测过:不猜具体算子
    return _by_parent(parent) or UNKNOWN


def is_operator(kind: str) -> bool:
    return kind in OPERATORS


def is_executor(kind: str) -> bool:
    return kind in EXECUTOR


# ---- 执行计划节点名 → 类别(只用于「推断」,见 opinfer.py) -----------------------------------------
# 计划文本里的节点名是关键字匹配(Vector Sort、Vector Sonic Hash Join 也能认),结论一律标「推断」。
_PLAN_RULES = (
    (re.compile(r"Hash\s*Aggregate|HashAgg", re.I), HASH_AGG),
    (re.compile(r"HashSetOp", re.I), SETOP),
    (re.compile(r"Hash\b.*\bJoin", re.I), HASH_JOIN),
    (re.compile(r"(^|\s)Hash$", re.I), HASH_JOIN),          # 哈希连接建哈希表的那一侧
    (re.compile(r"WindowAgg", re.I), WINDOW),
    (re.compile(r"Materiali[sz]e", re.I), MATERIAL),
    (re.compile(r"CTE Scan", re.I), CTE),
    (re.compile(r"(^|\s)Sort$", re.I), SORT),
)


def plan_kind(node_name: str) -> Optional[str]:
    """执行计划节点名 → 类别;不是吃 work_mem 的算子返回 None。"""
    name = " ".join(str(node_name or "").split())
    for pattern, kind in _PLAN_RULES:
        if pattern.search(name):
            return kind
    return None
