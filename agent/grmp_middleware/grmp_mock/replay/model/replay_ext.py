"""回放扩展开关(世界剧本顶层 `replay_ext` 一节):新能力一律默认关闭,只有写了开关的世界才生效。

没写这一节的世界(已有各题)走原来的代码路径,输出逐字节不变;开关打开后,只影响写了对应新键的对象。

  replay_ext:
    generic_plan: true          # 预编译语句的通用计划 / 定制计划(sqls[].plan_cache、plans 的 plan_mode / pick / rows 作用域)
    in_list_const_sel: true     # 计划条件 col IN (常量, …) 的选择率按各常量逐个取高频值相加(scalararraysel 口径)
    hash_actual_from_child: true  # 执行历史计划里 Hash 节点的 actual rows 取它子节点写死的 actual rows
    app_identity: true          # apps[].client:这个应用的连接(连接池槽、不借连接池的人群成员)固定用这个客户端地址
    crowd_queue_holder: true    # crowds[].wait.behind: {holder: rotate, every: 5s}:持行者是人群自己的成员,按 every 秒轮换(热点行)
    plan_cond_funcs: true       # 计划条件右侧可以是函数调用(col = schema.f($3, '|', 2)):不看取值估选择率、逐行调用计代价
    job_session_memory: true    # scheduled_jobs[].session_memory:库内作业运行会话的内存曲线与上下文拆分
    nested_host_cpu: true       # 主机 CPU(忙核数)不重复计嵌在别的语句里执行的 SQL(sqls[].nested_in),与时间模型同一口径

写了不认识的开关、开关不是 true / false,载入时报 WorldError;没开开关就写了对应的新键,也在载入时报错
(model/replay_ext_check.py)。各扩展的写法见用到它的模块说明。

不需要开关的(现有写法已能表达):参数元数据覆盖写世界的 param_meta 一节(PRC-1 / PRC-3 已在用);逻辑槽的 catalog_xmin
写绝对值(replication.slots[].catalog_xmin);pg_job 的运行状态、失败计数、上次起止由 scheduled_jobs 的 first / every /
runs 推出(env.scheduled_jobs 只有这些列)。
"""
from __future__ import annotations

from typing import Any, FrozenSet

from ..world import WorldError

SECTION = "replay_ext"
FLAGS = frozenset({"generic_plan", "in_list_const_sel", "hash_actual_from_child", "app_identity", "crowd_queue_holder",
                   "plan_cond_funcs", "job_session_memory", "nested_host_cpu"})


def _parse(doc) -> FrozenSet[str]:
    raw = doc.raw.get(SECTION)
    if raw is None:
        return frozenset()
    if not isinstance(raw, dict):
        raise WorldError("%s 应是映射(开关名: true / false),收到 %r" % (SECTION, raw))
    unknown = sorted(set(map(str, raw)) - FLAGS)
    if unknown:
        raise WorldError("%s 不认识的开关 %s(可用:%s)" % (SECTION, unknown, " / ".join(sorted(FLAGS))))
    bad = sorted(str(k) for k, v in raw.items() if not isinstance(v, bool))
    if bad:
        raise WorldError("%s 的开关只能是 true / false:%s" % (SECTION, bad))
    return frozenset(str(k) for k, v in raw.items() if v)


def spec_of(doc) -> FrozenSet[str]:
    """打开了的开关(按世界缓存;载入时 world._check_db 调一次,写错当场报)。"""
    return doc.memo((SECTION,), lambda: _parse(doc))


def on(obj: Any, name: str) -> bool:
    """obj 是 WorldDoc、WorldModel 或 State;name 必须是登记过的开关名。"""
    if name not in FLAGS:
        raise KeyError("没有登记的扩展开关:%s" % name)
    doc = getattr(obj, "doc", None) or getattr(getattr(obj, "model", None), "doc", None) or obj
    if not hasattr(doc, "raw") or SECTION not in doc.raw:
        return False
    return name in spec_of(doc)
