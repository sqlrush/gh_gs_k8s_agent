"""复制槽钉住了多少 WAL —— Checkpoint / WAL / 归档维度里的一项(从 collectors.py 拆出来,2026-12-01 v1.5.5)。

**和 REPL_LAG 是两件事,两个都要有。** REPL_LAG 是「备库追不上」;这里是「槽钉住了 WAL 回收」——
槽不消费,WAL 只增不减,直到把盘填满。一个 active 但消费很慢的槽会堆 WAL;一个 inactive 的槽一直钉着,
而且没有任何东西会自动清掉它。零行 = 没有槽(单机库常见),不是取数失败 —— 不报任何东西。

**先看保留位置是否有效,再谈堆积(2026-12-01 v1.5.5,现场 12-01 反馈第 1 项)。** 多套库把备份软件(Roach)
建的 gs_roach_full / gs_roach_inc 报成 WAL_SLOT_INACTIVE:落后量一个是 -9223371932102290359B(接近 INT64_MIN),
另一个各「钉住约 196TB」,还给了「删除复制槽」的 P0 建议 —— 实际没有问题。两个数都不是真占着的 WAL:
  · restart_lsn 是 0/0(无效位置)时,「当前位置 − restart_lsn」就是当前位置本身,即实例有史以来写过的全部 xlog;
  · restart_lsn 是比当前位置还大的无效值时,差值为负。
保留位置无效的槽不钉 WAL:不判风险,在「环境说明」里一行带过,JSON 的 slots 里写明原因。保留位置有效、确实在堆
WAL 的照常报(不论是不是 Roach 的槽),证据里给出 restart_lsn;处置是「先确认下游还要不要,再由 DBA 处理」,
不把删槽当第一步 —— 删了下游要重做全量。

旧白名单没有 restart_lsn 列时只能看落后量:为负、或超过 thresholds.slot_lag_implausible(依据见那里)判为无效;
在合理范围内的照常判,证据里说明核对不了保留位置。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from typing import List, Optional

from model import DIM_LOGS, DimResult, Finding, Severity
from thresholds import Thresholds
from util import human_bytes, trunc
import wal

from common import access  # noqa: E402
from common.grmp.values import as_int, is_null  # noqa: E402

SCRIPT = "health.wal_slots"

# 备份软件(Roach)建的复制槽名的前缀
ROACH_SLOT_PREFIX = "gs_roach_"

# 内核用来表示「没有位置」的 LSN
_INVALID_LSN = {0: "0/0", (1 << 64) - 1: "FFFFFFFF/FFFFFFFF"}

_OLD_WHITELIST = "(白名单是旧版,取不到 restart_lsn,核对不了保留位置是否有效;导入最新增量后可核对)"
# 不活跃不等于废弃:按时段连接的下游(夜间备份、定时同步)断开期间也显示不活跃。处置先写「还需要就保留」,
# 只在确认链路已下线后才删,避免把正常的定时消费方读成该删的槽(v1.7.3)
_DISPOSAL_INACTIVE = ("处置[需人工执行]:先确认下游(备份软件 / 订阅方 / 备库)是否还需要这个槽 —— 按时段连接的下游断开期间"
                      "也显示不活跃,还需要就保留;确认链路已下线后才由 DBA 经审批处理。槽删掉后下游要从头重做全量"
                      "(备份软件重做全量备份、订阅方重新初始化),删除不能是第一步")
_DISPOSAL_LAG = ("处置[需人工执行]:先查下游(备份软件 / 订阅方)为什么消费跟不上;确认下游还需要这个槽之前不要删除 ——"
                 "删掉后下游要从头重做全量")


@dataclass(frozen=True)
class SlotCheck:
    """一个复制槽的判定。why_invalid 非空 = 保留位置无效,不钉 WAL,不是风险。"""
    name: str
    active: bool
    restart_lsn: Optional[str]      # None = 旧白名单没有这一列
    current_lsn: str
    lag: Optional[int]              # None = 算不出(保留位置无效时脚本给 NULL)
    why_invalid: str = ""

    @property
    def retains_wal(self) -> bool:
        return not self.why_invalid

    def to_dict(self) -> dict:
        return {"slot_name": self.name, "active": self.active, "restart_lsn": self.restart_lsn,
                "lag_bytes": self.lag, "retains_wal": self.retains_wal, "why": self.why_invalid}


def slot_owner(name: str) -> str:
    """槽是谁建的,方便找负责人(只加说明,不改判级)。"""
    if str(name).startswith(ROACH_SLOT_PREFIX):
        return "。这是备份软件(Roach)的复制槽,确认与处置请找备份软件的负责人"
    return ""


def _restart_problem(restart: str, current: str) -> str:
    """restart_lsn 本身是不是一个有效的保留位置;有效返回空串。"""
    if is_null(restart):
        return "restart_lsn 为空"
    pos = wal.lsn_bytes(restart)
    if pos is None:
        return "restart_lsn=%s 解析不出" % trunc(restart, 24)
    if pos in _INVALID_LSN:
        return "restart_lsn=%s" % _INVALID_LSN[pos]
    cur = wal.lsn_bytes(current) if not is_null(current) else None
    if cur is not None and pos > cur:
        return "restart_lsn=%s 在当前写入位置 %s 之后" % (restart, current)
    return ""


_TIB = 1 << 40


def _size(b: int) -> str:
    """util.human_bytes 最大单位是 G;这里要说 196T 这种量级,1 TiB 以上用 T。"""
    return "%.1fT" % (b / _TIB) if b >= _TIB else human_bytes(b)


def _lag_problem(lag: Optional[int], th: Thresholds) -> str:
    """落后量合不合理;合理返回空串。旧白名单只能靠这一道。"""
    if lag is None:
        return "落后量算不出"
    if lag < 0:
        return "落后量为负(%d)" % lag
    if lag > th.slot_lag_implausible:
        return "落后量 %s 超过合理上限 %s" % (_size(lag), _size(th.slot_lag_implausible))
    return ""


def check_slot(row: dict, th: Thresholds) -> SlotCheck:
    """一行 health.wal_slots → 判定。纯函数。"""
    name = str(row.get("slot_name") or "?")
    active = str(row.get("active") or "").lower() in ("t", "true", "on", "1")
    restart = None if "restart_lsn" not in row else str(row.get("restart_lsn") or "")
    current = str(row.get("current_lsn") or "")
    raw_lag = row.get("lag_bytes")
    lag = None if is_null(raw_lag) else as_int(raw_lag)
    why = _restart_problem(restart, current) if restart is not None else ""
    why = why or _lag_problem(lag, th)
    return SlotCheck(name=name, active=active, restart_lsn=restart, current_lsn=current, lag=lag, why_invalid=why)


def _position(c: SlotCheck) -> str:
    if c.restart_lsn is None:
        return _OLD_WHITELIST
    return "restart_lsn=%s(当前写入位置 %s)" % (c.restart_lsn, c.current_lsn or "?")


def _finding(c: SlotCheck, th: Thresholds) -> Optional[Finding]:
    """保留位置有效的槽按本次连接状态、WAL 位置差判级。"""
    if not c.active:
        return Finding(
            DIM_LOGS, "WAL_SLOT_INACTIVE", Severity.WARN, "复制槽 %s" % c.name,
            "未活跃，落后 " + _size(c.lag or 0), "应为活跃",
            "pg_replication_slots.active=false，本次采样时没有活跃的消费连接。%s。"
            "如果写入继续且槽的保留位置没有推进，保留的 WAL 会继续增加。%s%s"
            % (_position(c), _DISPOSAL_INACTIVE, slot_owner(c.name)))
    sev, thr = None, 0
    if (c.lag or 0) > th.slot_lag_warn:
        sev, thr = Severity.WARN, th.slot_lag_warn
    elif (c.lag or 0) > th.slot_lag_notice:
        sev, thr = Severity.NOTICE, th.slot_lag_notice
    if sev is None:
        return None
    return Finding(
        DIM_LOGS, "WAL_SLOT_LAG", sev, "复制槽 %s 落后" % c.name,
        _size(c.lag or 0), ">" + human_bytes(thr),
        "pg_current_xlog_location() 与 restart_lsn 的差值,%s —— 这段 WAL 不能回收,"
        "下游消费跟不上就会持续占盘(与备库 replay 延迟是两件事)。%s%s"
        % (_position(c), _DISPOSAL_LAG, slot_owner(c.name)))


def _row(c: SlotCheck) -> list:
    state = "活跃" if c.active else "**未活跃**"
    if c.retains_wal:
        return ["复制槽 " + trunc(c.name, 20), "%s，落后 %s" % (state, _size(c.lag or 0))]
    return ["复制槽 " + trunc(c.name, 20),
            "%s，保留位置无效（%s），不保留 WAL" % ("活跃" if c.active else "未活跃", c.why_invalid)]


def slot_risk_hours(wal_bytes_per_hour: float, free_disk_bytes: Optional[int]) -> Optional[float]:
    """剩余磁盘按当前 WAL 增速还能撑几小时;余量或增速未知(≤0)为 None。
    estimate_slot_risk_window 与巡检的写满估算(common/inspect/fill_eta.py)共用这一个算法。"""
    if free_disk_bytes is None or free_disk_bytes <= 0 or wal_bytes_per_hour <= 0:
        return None
    return free_disk_bytes / wal_bytes_per_hour


def estimate_slot_risk_window(
    lag_bytes: int,
    wal_bytes_per_hour: float = 0.0,
    free_disk_bytes: Optional[int] = None,
) -> str:
    """结合 WAL 增速与磁盘剩余空间估算复制槽风险窗口;磁盘余量未知时明确提示人工核对。"""
    if free_disk_bytes is None or free_disk_bytes <= 0:
        return (
            "当前无法只读获取 OS 磁盘剩余空间（已滞后 %s），请运维结合磁盘余量与 WAL 增速核对安全窗口，"
            "先确认下游是否仍需该槽再决定恢复消费或删除。" % _size(max(0, int(lag_bytes)))
        )
    hours = slot_risk_hours(wal_bytes_per_hour, free_disk_bytes)
    if hours is None:
        return "当前剩余磁盘 %s（槽滞后 %s），WAL 增速未知，请先确认下游状态。" % (
            _size(int(free_disk_bytes)), _size(max(0, int(lag_bytes))),
        )
    level = "紧急（<6 小时）" if hours < 6 else ("较紧（<24 小时）" if hours < 24 else "充裕（≥24 小时）")
    return "按当前 WAL 增速（%s/h）估算剩余磁盘 %s 约可支撑 %.1f 小时（%s）；先确认下游再恢复或删除。" % (
        _size(int(wal_bytes_per_hour)), _size(int(free_disk_bytes)), hours, level,
    )


def env_note(checks: List[SlotCheck]) -> str:
    """保留位置无效的槽 → 「环境说明」里的一行(没有就空串)。按归属与是否活跃分组,一行说完。
    例:「复制槽：备份软件(Roach)的槽 gs_roach_full、gs_roach_inc 未活跃，保留位置无效（restart_lsn=0/0），
    不保留 WAL，不是风险」。"""
    groups: dict = {}
    for c in checks:
        if c.retains_wal:
            continue
        key = (c.name.startswith(ROACH_SLOT_PREFIX), c.active)
        names, whys = groups.get(key, ([], []))
        groups[key] = (names + [c.name], whys + ([c.why_invalid] if c.why_invalid not in whys else []))
    parts = ["%s%s %s，保留位置无效（%s）" % ("备份软件(Roach)的槽 " if roach else "", "、".join(names),
                                        "活跃" if active else "未活跃", "；".join(whys))
             for (roach, active), (names, whys) in groups.items()]
    return ("复制槽：" + "；".join(parts) + "，不保留 WAL，不是风险") if parts else ""


def collect_into(runner, th: Thresholds, d: DimResult) -> int:
    """取数、判定,把表行 / 发现 / 环境说明 / 明细写进 d(与本维其余采集同一种构建方式)。返回槽数量(给 headline)。"""
    try:
        rows = runner.run(SCRIPT)
    except access.QueryError:
        return 0        # 脚本未登记(现场还没重导白名单)时静默跳过,不污染这一维
    checks = [check_slot(r, th) for r in rows or []]
    for c in checks:
        d.rows.append(_row(c))
        f = _finding(c, th) if c.retains_wal else None
        if f is not None:
            d.findings.append(f)
    note = env_note(checks)
    if note:
        d.env_notes.append(note)
    d.slots.extend(c.to_dict() for c in checks)
    return len(checks)
