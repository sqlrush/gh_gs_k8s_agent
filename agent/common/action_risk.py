"""处置风险确定性量化模块 —— 纯函数计算,零额外查询延迟。

覆盖三类高频处置动作:
  1. 终止会话(assess_terminate_session):基于 diag.xact_rollback_risk 输出量化回滚代价与锁释放影响;
  2. 表级 DDL/维护(assess_table_ddl):基于 diag.table_impact 输出量化锁级别、预计耗时、写放大与备机回放影响;
  3. 参数调整(assess_guc_change):基于参数生效上下文(session/sighup/postmaster)量化生效范围与重启风险。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

LEVEL_LOW, LEVEL_MEDIUM, LEVEL_HIGH = "低", "中", "高"

_MIB = 1024 * 1024
_GIB = 1024 * _MIB
_SYSTEM_USER_HINTS = ("rds", "repl", "omm", "sysadmin", "backup")

# 动作 → (锁级别说明, 阻塞特性, 基础风险权重: 0=低 1=中 2=高)
_DDL_LOCK_TABLE: Dict[str, Tuple[str, str, int]] = {
    "analyze": ("ShareUpdateExclusiveLock(4 级锁)", "不阻塞常规读写", 0),
    "vacuum": ("ShareUpdateExclusiveLock(4 级锁)", "不阻塞常规读写(尾部空页截断瞬时 8 级)", 0),
    "create_index_concurrently": ("ShareUpdateExclusiveLock(4 级锁)", "在线建索引不阻塞读写", 0),
    "create_index": ("ShareLock(5 级锁)", "阻塞表上全部 DML 写入", 1),
    "alter_table": ("AccessExclusiveLock(8 级锁)", "阻塞表上全部读写且可能形成锁队列放大", 2),
    "vacuum_full": ("AccessExclusiveLock(8 级锁)", "重写全表并阻塞全部读写", 2),
}


@dataclass(frozen=True)
class ActionRisk:
    """单条处置动作的量化风险卡片(与 StructuredJudgment.actions[].risk 对齐)。"""
    action_type: str
    level: str
    lock_level: str
    est_duration: str
    rollback_cost: str
    replication_impact: str
    peer_review_required: bool = False
    notes: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_type": self.action_type,
            "level": self.level,
            "lock_level": self.lock_level,
            "est_duration": self.est_duration,
            "rollback_cost": self.rollback_cost,
            "replication_impact": self.replication_impact,
            "peer_review_required": self.peer_review_required,
            "notes": list(self.notes),
        }


def _number(row: Mapping[str, Any], *keys: str) -> Optional[float]:
    import math
    for key in keys:
        try:
            value = float(row[key])
        except (KeyError, ValueError, TypeError):
            continue
        if math.isfinite(value) and value >= 0:
            return value
    return None


def _fmt_bytes(n: int) -> str:
    if n >= _GIB:
        return "%.2f GB" % (n / _GIB)
    if n >= _MIB:
        return "%.1f MB" % (n / _MIB)
    return "%d B" % n if n < 1024 else "%.1f KB" % (n / 1024)


def _fmt_duration_sec(sec: int) -> str:
    if sec < 60:
        return "%d 秒" % sec
    if sec < 3600:
        return "%.1f 分钟" % (sec / 60.0)
    return "%.1f 小时" % (sec / 3600.0)


def assess_terminate_session(row: Mapping[str, Any], *, is_system_session: bool = False) -> ActionRisk:
    """量化终止指定会话的回滚代价与阻塞解除影响(输入对齐 diag.xact_rollback_risk)。"""
    xact_sec = _number(row, "xact_sec", "xact_age_s")
    write_locks = _number(row, "write_locks")
    held_locks = _number(row, "held_locks")
    waiters = _number(row, "direct_waiters", "waiters")
    mem_mb = _number(row, "used_mem_mb")
    mem_kb = _number(row, "used_mem_kb")
    if mem_mb is None and mem_kb is not None:
        mem_mb = mem_kb / 1024
    state = str(row.get("state") or "").strip().lower()
    usename = str(row.get("usename") or "").strip().lower()
    app_name = str(row.get("app_name") or "").strip()

    sys_sess = is_system_session or any(h in usename for h in _SYSTEM_USER_HINTS)
    notes: List[str] = []
    if waiters is not None and waiters > 0:
        notes.append("本次观察到 %d 个直接等待会话，处置后复查阻塞链" % waiters)
    if state == "idle in transaction":
        notes.append("会话当前处于 idle in transaction，需同步排查应用侧连接池/外部调用")
    if app_name:
        notes.append("关联应用=%s" % app_name)

    facts = []
    if xact_sec is not None:
        facts.append("事务持续 %s" % _fmt_duration_sec(xact_sec))
    if write_locks is not None:
        facts.append("持有 %d 个写锁" % write_locks)
    if mem_mb is not None:
        facts.append("会话内存 %.1f MB" % mem_mb)
    rollback = "、".join(facts)
    if rollback:
        rollback += "。"
    rollback += "断开前需由业务确认，未提交的修改将回滚。已修改的数据量和实际回滚耗时仍需核对"
    est = "没有本事务的回滚用时记录"
    if sys_sess:
        level = LEVEL_HIGH
        repl = "目标账号可能承担系统或复制任务，断开前核对其用途"
    elif (write_locks or 0) >= 50 or (xact_sec or 0) >= 1800 or (mem_mb or 0) >= 1024:
        level = LEVEL_HIGH
        repl = "需核对 WAL 产生量与主备回放延迟"
    elif write_locks is None or xact_sec is None or write_locks > 0 or xact_sec >= 300:
        level = LEVEL_MEDIUM
        repl = "复制影响需结合实际修改量和回放状态判断"
    else:
        level = LEVEL_LOW
        repl = "处置后复查回放状态"

    return ActionRisk(
        action_type="terminate_session",
        level=level,
        lock_level=("释放目标会话已持有的 %d 个锁" % held_locks if held_locks is not None else "持锁数未取得"),
        est_duration=est,
        rollback_cost=rollback,
        replication_impact=repl,
        peer_review_required=(level == LEVEL_HIGH),
        notes=tuple(notes),
    )


def assess_table_ddl(action: str, row: Mapping[str, Any], *, has_standby: bool = False) -> ActionRisk:
    """量化建索引/ANALYZE/VACUUM/ALTER 的锁级别、耗时与 WAL 复制放大(对齐 diag.table_impact)。"""
    act = str(action or "").strip().lower()
    lock_desc, lock_note, base_rank = _DDL_LOCK_TABLE.get(
        act, ("未知锁级别", "需人工确认该 DDL 锁级别", 1),
    )
    size = _number(row, "total_bytes", "heap_bytes")
    total_bytes = size or 0
    idx_cnt = _number(row, "index_cnt")
    fk_in = _number(row, "fk_in_cnt")
    fk_out = _number(row, "fk_out_cnt")
    table_name = str(row.get("table_name") or "").strip()

    rank = base_rank
    if act in ("vacuum_full", "alter_table") and total_bytes >= 50 * _MIB:
        rank = 2
    elif act == "create_index" and total_bytes >= 500 * _MIB:
        rank = 2
    elif act in ("create_index_concurrently", "vacuum") and total_bytes >= 10 * _GIB:
        rank = max(rank, 1)

    level = (LEVEL_LOW, LEVEL_MEDIUM, LEVEL_HIGH)[min(rank, 2)]
    est = "需在同规模测试表上实测耗时"
    notes: List[str] = [lock_note]
    if table_name:
        facts = [table_name]
        if size is not None:
            facts.append("体积 %s" % _fmt_bytes(size))
        if idx_cnt is not None:
            facts.append("现有索引 %d 个" % idx_cnt)
        notes.append("表=" + "，".join(facts))
    if fk_in is not None and fk_out is not None and fk_in + fk_out > 0:
        notes.append("外键关联:入向 %d / 出向 %d(DDL 锁可能波及关联表)" % (fk_in, fk_out))
    if act == "create_index" and total_bytes >= 100 * _MIB:
        notes.append("优先评估改为 CREATE INDEX CONCURRENTLY 以避免 5 级锁阻塞写入")

    wal_heavy = act in ("vacuum_full", "create_index", "create_index_concurrently", "vacuum") and total_bytes >= 500 * _MIB
    if wal_heavy and has_standby:
        repl = "中高：大表(%s)操作会产生大量 WAL，可能引起主备回放延迟" % _fmt_bytes(total_bytes)
    elif wal_heavy:
        repl = "中：大表操作会产生较多 WAL，注意磁盘与归档空间"
    else:
        repl = "需核对实际写入量和回放状态"

    rollback = (
        "可取消(CREATE INDEX CONCURRENTLY 中断后需清理 INVALID 索引)"
        if act == "create_index_concurrently"
        else ("表级重写中断或回滚代价高，须安排变更窗口" if act == "vacuum_full" else "执行完毕前可取消，注意设置 lockwait_timeout")
    )
    return ActionRisk(
        action_type=act,
        level=level,
        lock_level=lock_desc,
        est_duration=est,
        rollback_cost=rollback,
        replication_impact=repl,
        peer_review_required=(level == LEVEL_HIGH),
        notes=tuple(notes),
    )


def assess_guc_change(param_name: str, *, context: str = "sighup", scope: str = "global") -> ActionRisk:
    """量化参数调整风险(session 级 / sighup 热加载 / postmaster 需重启)。"""
    ctx = str(context or "sighup").strip().lower()
    sc = str(scope or "global").strip().lower()
    if sc == "session":
        return ActionRisk(
            action_type="guc_change",
            level=LEVEL_LOW,
            lock_level="无锁",
            est_duration="即时生效",
            rollback_cost="仅影响当前会话，断开或 RESET %s 即恢复" % param_name,
            replication_impact="无",
            peer_review_required=False,
        )
    if ctx == "postmaster":
        return ActionRisk(
            action_type="guc_change",
            level=LEVEL_HIGH,
            lock_level="需重启数据库实例",
            est_duration="变更窗口内实测重启耗时",
            rollback_cost="需记录原值并在变更窗口二次重启回退",
            replication_impact="高：重启期间主备切换或短时不可用",
            peer_review_required=True,
            notes=("参数 %s 为 postmaster 级，严禁业务时段直接调整" % param_name,),
        )
    return ActionRisk(
        action_type="guc_change",
        level=LEVEL_MEDIUM,
        lock_level="无表锁(全局参数重载)",
        est_duration="重载完成后复查实际生效值",
        rollback_cost="保留变更前取值，异常时执行 reload 回退",
        replication_impact="低：需确认主备参数一致性",
        peer_review_required=False,
        notes=("参数 %s 全局生效，优先验证会话级或表级方案" % param_name,),
    )


def requires_peer_review(priority: str, risk: ActionRisk) -> bool:
    """P0 且高风险动作必须触发同行复核/人工审批闸门。"""
    return risk.peer_review_required or (str(priority or "").strip().upper() == "P0" and risk.level == LEVEL_HIGH)
