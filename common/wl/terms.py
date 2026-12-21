"""DBA 术语表(通用,按类别成体系):中文术语 → 系统视图 / 列名里的英文词根;报错原文里的英文词 → 词根。

只用于「按现象检索」:把「要什么」里的现象描述、报错原文翻成词根,再与系统视图列字典里的视图名、列名的词根比。
词根按前缀比(长度 ≥ 4 的词根可匹配以它开头的词;带下划线的按整名包含比),所以写词根、不写全部变形。
"""
from __future__ import annotations

from typing import Dict, Tuple

STANDBY_ROOTS: Tuple[str, ...] = ("standby", "replication", "receiver", "replay")      # 备库一类的角色词
REPLICATION_LAG_ROOTS: Tuple[str, ...] = ("replication", "replay", "lag", "catchup")  # 复制延迟

# 中文术语 → 英文词根(按类别;一个术语可以给几个词根)
TERMS: Dict[str, Tuple[str, ...]] = {
    # 会话与连接
    "会话": ("session", "activity", "backend"), "连接": ("connection", "client", "backend", "activity"),
    "连接数": ("connection", "numbackends", "backend", "activity"), "应用": ("application",),
    "后端": ("backend",), "线程": ("thread", "tid"), "空闲": ("idle",), "超时": ("timeout",),
    "空闲事务": ("idle", "xact_start", "transaction"),
    "端口": ("port",), "登出": ("logout", "disconnect"), "并发": ("concurren", "active"),
    # 锁与等待
    "锁": ("lock",), "死锁": ("deadlock", "lock"), "等待": ("wait", "event"), "阻塞": ("block", "lock", "wait"),
    "锁等待": ("lock", "wait"), "行锁": ("tuple", "lock"), "表锁": ("relation", "lock"),
    "轻量锁": ("lwlock",), "事件": ("event",), "持有": ("hold", "granted", "holder"), "争用": ("contention", "wait"),
    # 事务
    "事务": ("xact", "transaction", "xid"), "长事务": ("xact_start",), "事务ID": ("xid", "frozenxid"),
    "两阶段": ("prepared", "twophase"),
    "回滚": ("rollback",), "提交": ("commit",), "快照": ("snapshot",), "子事务": ("subxact", "subtrans"),
    # 复制、备库与恢复(备库一类的角色词、「延迟」只在复制语境下按这里配,见下面的 ROLE_TERMS、LAG_TERM)
    "复制": ("replication", "sender", "wal"), "主备": ("replication", "standby", "primary"),
    "主从": ("replication", "standby", "primary"),
    "备库": STANDBY_ROOTS, "备机": STANDBY_ROOTS, "从库": STANDBY_ROOTS, "从机": STANDBY_ROOTS, "备节点": STANDBY_ROOTS,
    "主库": ("primary", "sender"), "主机": ("primary", "sender"), "回放": ("replay", "redo"),
    "延迟": REPLICATION_LAG_ROOTS, "复制延迟": REPLICATION_LAG_ROOTS,
    "主备延迟": REPLICATION_LAG_ROOTS, "回放延迟": ("replay", "lag", "redo"),
    "同步": ("sync",), "复制槽": ("slot",), "日志流": ("wal", "xlog", "stream"), "恢复": ("recovery", "redo"),
    "冲突": ("confl", "conflict"), "切换": ("switchover", "failover"),
    # 内存与缓存
    "内存": ("memory", "mem"), "共享内存": ("shared", "memory"), "缓冲": ("buffer", "buf"), "缓存": ("cache", "buffer"),
    "命中": ("hit",), "命中率": ("blks_hit", "hit"), "共享缓冲": ("shared_buffers", "blks_hit", "buffer"),
    "内存上下文": ("context", "memory"), "溢出": ("spill", "overflow"), "泄漏": ("memory", "leak"),
    # IO 与磁盘
    "读": ("read",), "写": ("write", "written"), "读写": ("read", "write"), "磁盘": ("disk", "file"),
    "文件": ("file",), "物理读": ("blks_read", "read"), "逻辑读": ("blks_hit", "hit"),
    "刷盘": ("flush", "fsync", "sync"),
    "IO": ("blks_read", "blk_read_time", "io"), "页": ("page", "block"), "块": ("block", "blk"),
    # 存储与空间
    "表空间": ("tablespace", "spc"), "大小": ("size",), "空间": ("space", "size"), "分区": ("partition",),
    "增长": ("size", "growth"), "数据文件": ("file", "relfilenode"),
    # 统计与计划
    "统计": ("stat",), "统计信息": ("last_analyze", "last_autoanalyze", "analyze_count"), "采样": ("sample",),
    "直方图": ("histogram",),
    "执行计划": ("plan", "explain"), "计划": ("plan",),
    # 清理、膨胀与冻结
    "膨胀": ("dead_tup", "vacuum", "bloat"), "表膨胀": ("dead_tup", "vacuum", "bloat"),
    "清理": ("vacuum", "autovacuum"), "死元组": ("dead_tup", "vacuum"),
    "自动清理": ("autovacuum", "autoanalyze"), "冻结": ("freeze", "frozen"),
    "回卷": ("wraparound", "frozenxid", "xid"),
    "元组": ("tup", "tuple"), "活元组": ("live_tup",),
    # 检查点、日志与归档
    "检查点": ("checkpoint", "bgwriter"), "日志": ("log", "wal", "xlog"), "预写日志": ("wal", "xlog"),
    "归档": ("archive", "archiver"), "后台写": ("bgwriter", "buffers_backend"), "重做": ("redo",),
    # 临时文件与排序
    "临时文件": ("temp_files", "temp_bytes", "temp"), "堆积": ("restart_lsn", "lag", "backlog"), "临时表": ("temp",),
    "排序": ("sort",), "排序溢出": ("spill", "sort_count", "sort_mem_used"), "哈希": ("hash",),
    # 对象
    "序列": ("sequence", "seq"), "函数": ("function", "funcname", "proc"), "存储过程": ("proc", "function"),
    "触发器": ("trigger", "tg"), "视图": ("view",), "索引": ("index", "idx"), "表": ("table", "rel", "relation"),
    "列": ("column", "att"), "模式": ("schema", "namespace", "nsp"), "数据库": ("database", "datname"),
    "库": ("database", "datname"), "约束": ("constraint",), "扩展": ("extension",), "类型": ("type",),
    "同义词": ("synonym",), "包": ("package",), "大对象": ("largeobject",),
    # 用户、权限、审计与登录
    "用户": ("user", "usename", "role"), "角色": ("role", "rol", "auth"), "账号": ("role", "rol", "user"),
    "权限": ("privilege", "acl", "grant"), "授权": ("grant", "acl"), "审计": ("audit",),
    "登录": ("login", "logon", "auth", "audit"), "认证": ("auth", "hba"), "密码": ("password", "passwd"),
    "失败": ("fail",), "锁定": ("lock", "locked"),
    # SQL 与执行
    "慢": ("slow", "elapse", "time"), "慢查询": ("slow", "elapse", "statement"),
    "慢SQL": ("slow", "elapse", "statement"), "语句": ("statement", "query", "sql"),
    "查询": ("query", "statement"),
    "耗时": ("elapse", "time", "duration"), "执行": ("exec", "call"), "调用": ("call",), "次数": ("count", "calls"),
    "游标": ("cursor",), "预备语句": ("prepared_statement", "prepared"), "绑定": ("bind",), "解析": ("parse",),
    "全表扫描": ("seq_scan", "seq_tup_read"), "扫描": ("scan",),
    # 资源与负载
    "CPU": ("cpu",), "负载": ("load", "workload"), "资源": ("resource",), "资源池": ("respool", "resource_pool"),
    "工作负载": ("workload", "wlm"), "作业": ("job",), "任务": ("job", "task"), "队列": ("queue",),
    # 参数与配置
    "参数": ("setting", "guc", "config"), "配置": ("config", "setting"),
    # 集群与节点
    "节点": ("node",), "实例": ("instance", "node"), "集群": ("cluster",), "网络": ("network", "comm", "socket"),
    # 报告与快照
    "性能报告": ("wdr", "snapshot", "report"), "WDR": ("wdr", "snapshot"),
    # 报错与中断
    "报错": ("error",), "错误": ("error",), "取消": ("cancel",), "终止": ("terminate", "cancel"),
}

# 角色词(v1.7.2 rc7):主库、备库这类词只交代「在哪一台上」,单独出现时只作上下文、不产生词根
# (否则「主库 CPU 打满」也会被 sender 词根拉到复制类视图);同一句里有复制语义的词(REPLICATION_CUES)时才按 TERMS 配。
# 备库、备机另认 STANDBY_CUES:备库上的查询被冲突取消、中断,属于回放冲突的语义。
# 实例、节点给的词根(instance / node)本来就不是复制类,照旧;「备节点」整词按备库算,不拆出「节点」。
PRIMARY_ROLES: Tuple[str, ...] = ("主库", "主机")
STANDBY_ROLES: Tuple[str, ...] = ("备库", "备机", "从库", "从机", "备节点")
ROLE_TERMS: Tuple[str, ...] = PRIMARY_ROLES + STANDBY_ROLES
REPLICATION_CUES: Tuple[str, ...] = (
    "复制", "同步", "回放", "日志传送", "日志流", "流复制", "主备", "主从", "容灾", "灾备", "恢复", "追赶",
    "replication", "replica", "standby", "recovery", "replay", "wal", "xlog", "lsn", "lag", "sender", "receiver",
    "catchup", "sync", "streaming",
)
STANDBY_CUES: Tuple[str, ...] = ("冲突", "取消", "中断")

# 「延迟」(v1.7.2 rc7):和复制语义的词或备库一类的角色词同句(LAG_CUES)时才是复制延迟,按 TERMS 配复制延迟的词根,
# 也算复制语义(角色词照常产生词根);单独出现(「主库查询延迟高」)说的是耗时,按 LATENCY_ROOTS 配,不拉到复制类视图。
# LAG_CUES 由 REPLICATION_CUES 与 STANDBY_ROLES 派生,不另列一份(两份清单各改各的会对不上)。
LAG_TERM = "延迟"
LAG_CUES: Tuple[str, ...] = REPLICATION_CUES + STANDBY_ROLES
LATENCY_ROOTS: Tuple[str, ...] = ("slow", "elapse", "time")

# 报错原文 / 英文描述里的词 → 词根(没列出的英文词按自身去掉词尾后当词根)
EN_TERMS: Dict[str, Tuple[str, ...]] = {
    "recovery": ("recovery", "replay", "standby"), "conflict": ("confl", "conflict"),
    "conflicts": ("confl", "conflict"), "canceling": ("cancel",), "cancelling": ("cancel",),
    "cancel": ("cancel",),
    "deadlock": ("deadlock", "lock"), "locks": ("lock",), "locked": ("lock",), "timeout": ("timeout", "wait"),
    "clients": ("connection", "backend", "client", "activity"),
    "connections": ("connection", "backend", "activity"), "connection": ("connection", "backend", "activity"),
    "slots": ("slot",), "memory": ("memory", "mem"), "space": ("space", "size"),
    "disk": ("disk", "size", "space"),
    "permission": ("privilege", "acl", "role"), "denied": ("privilege", "acl"),
    "privilege": ("privilege", "acl"),
    "authentication": ("auth", "login"), "password": ("password", "auth"), "login": ("login", "auth"),
    "transaction": ("xact", "transaction"), "idle": ("idle",), "snapshot": ("snapshot",),
    "standby": ("standby", "replay", "receiver"), "replication": ("replication", "sender"),
    "wal": ("xlog", "lsn", "restart_lsn"), "xlog": ("xlog", "lsn", "restart_lsn"),
    "checkpoint": ("checkpoint", "bgwriter"),
    "checkpoints": ("checkpoint", "bgwriter"), "vacuum": ("vacuum",), "autovacuum": ("autovacuum", "vacuum"),
    "temporary": ("temp",), "temp": ("temp",), "sequence": ("sequence", "seq"),
    "relation": ("relation", "relname"),
    "tuple": ("tup", "tuple"), "tuples": ("tup", "tuple"), "terminating": ("terminate", "cancel"),
    "wraparound": ("wraparound", "frozenxid"), "bloat": ("dead_tup", "vacuum"), "lag": ("lag", "replay"),
    "slow": ("elapse", "time"), "sessions": ("session", "activity"), "session": ("session", "activity"),
}

# 报错原文里的固定说法(先于单词认,认上的部分不再拆词)
EN_PHRASES: Dict[str, Tuple[str, ...]] = {
    "connection slots": ("connection", "backend", "activity"),
    "too many clients": ("connection", "backend", "activity"),
    "replication slot": ("slot", "restart_lsn"), "out of memory": ("memory", "mem"),
    "lock timeout": ("lock", "wait"), "statement timeout": ("statement", "timeout"),
    "idle in transaction": ("idle", "xact_start"), "no space left": ("size", "space", "tablespace"),
    "authentication failed": ("auth", "login", "fail"), "permission denied": ("privilege", "acl", "grant"),
    "conflict with recovery": ("confl", "conflict"), "deadlock detected": ("deadlock", "lock"),
}

# 不当词根的英文词(报错套话、常用虚词)
STOP: frozenset = frozenset({
    "the", "and", "for", "with", "from", "due", "not", "does", "exist", "exists", "than", "too", "many",
    "more", "after", "before", "while", "because", "could", "cannot", "can", "was", "were", "has", "have",
    "been", "being", "this", "that", "there", "some", "all", "any", "other", "into", "out", "only", "are",
    "you", "your", "its", "error", "fatal", "panic", "warning", "detail", "hint", "line", "position",
    "sqlstate", "already", "remaining", "reserved", "non", "pg", "gs", "get", "use", "used", "using", "per",
    "via", "when", "what", "how", "why", "sorry", "left", "device", "detected", "sql", "select", "where",
    "order", "group", "limit", "null", "true", "false", "high", "low", "very",
})
