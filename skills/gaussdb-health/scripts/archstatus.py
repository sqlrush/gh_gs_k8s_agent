"""归档进度 —— Checkpoint / WAL / 归档维度里的一项(v1.7.0,白名单 health.archive_status)。

**为什么只在 archive_mode = on 时才查。** 归档进度视图(GS_GLOBAL_ARCHIVE_STATUS)要求开启归档、在主 DN 上查;
没开归档时查它只会报错,而「没开归档」本身已经是这一维的一行环境事实。所以开关不是 on 就不调,
这一维的输出与 1.6.2 一字不差。

开了归档时回答两件事(「备份与恢复能力」要用):
  · 归档跟上没有:当前日志位置 − 归档位置,超过阈值报 ARCHIVE_LAG;
  · 是否已经因为归档槽不推进、日志堆积而被强制回收(gs_pitr_get_warning_for_xlog_force_recycle):
    是 → ARCHIVE_FORCE_RECYCLE —— 被回收的那段日志没归档,按时间点恢复在这段断开。
查询失败(旧版本没有这个视图、本节点不是主 DN、权限不够)时在「环境说明」里写明没取到、为什么,不判风险;
脚本没登记时由白名单对齐那一节统一提示(stale.Guard 已记下),这里不重复。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from typing import Optional, Tuple

from model import DIM_LOGS, DimResult, Finding, Severity
from util import human_bytes, summarize_err

from common import access  # noqa: E402
from common.grmp.stale import StaleScriptError  # noqa: E402
from common.grmp.values import as_int, is_null  # noqa: E402

SCRIPT = "health.archive_status"
ARCHIVE_ON = "on"

# 归档落后多少算要关注 / 要处理。按 WAL 段 16MB 计,1GB 约 64 个段没归档;10GB 起,
# 一次归档目标端故障就可能撑到强制回收(那时恢复时间段断开)
LAG_NOTICE_BYTES = 1 << 30
LAG_WARN_BYTES = 10 << 30

_DISPOSAL_LAG = ("处置[需人工执行]:查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上;"
                 "归档追上之前不要手工清理 xlog 目录")
_DISPOSAL_RECYCLE = ("处置[需人工执行]:先恢复归档(查归档目标端与归档命令的报错日志),追上后立即补做一次全量备份 ——"
                     "被强制回收的那段日志没有归档,在它之前的备份按时间点恢复到这段之后会断开")


@dataclass(frozen=True)
class ArchiveCheck:
    """一个分片的归档进度。lag 为 None = 位置为空或无效,算不出落后量。"""
    node: str
    archive_node: str
    archive_lsn: str
    current_lsn: str
    lag: Optional[int]
    force_recycle: bool


def check_rows(rows) -> Tuple[ArchiveCheck, ...]:
    return tuple(ArchiveCheck(
        node=str(r.get("node_name") or ""), archive_node=str(r.get("archive_node") or ""),
        archive_lsn=str(r.get("archive_lsn") or ""), current_lsn=str(r.get("current_lsn") or ""),
        lag=None if is_null(r.get("lag_bytes")) else as_int(r.get("lag_bytes")),
        force_recycle=str(r.get("force_recycle_warn") or "0").strip() == "1",
    ) for r in rows or [])


def findings_of(c: ArchiveCheck) -> Tuple[Finding, ...]:
    out = []
    where = "分片 %s(归档节点 %s)" % (c.node or "未命名", c.archive_node or "未知")
    if c.force_recycle:
        out.append(Finding(DIM_LOGS, "ARCHIVE_FORCE_RECYCLE", Severity.CRITICAL, "归档跟不上导致日志被强制回收",
                           "是", "否",
                           "%s:gs_pitr_get_warning_for_xlog_force_recycle() 返回真 —— 归档槽不推进、日志堆积,"
                           "已有日志在归档之前被回收。%s" % (where, _DISPOSAL_RECYCLE)))
    sev = _lag_severity(c.lag)
    if sev is not None:
        thr = LAG_WARN_BYTES if sev == Severity.WARN else LAG_NOTICE_BYTES
        out.append(Finding(DIM_LOGS, "ARCHIVE_LAG", sev, "归档落后量", human_bytes(c.lag or 0),
                           ">" + human_bytes(thr),
                           "%s:归档位置 %s,当前日志位置 %s。%s" % (where, c.archive_lsn, c.current_lsn,
                                                              _DISPOSAL_LAG)))
    return tuple(out)


def _lag_severity(lag: Optional[int]) -> Optional[Severity]:
    if lag is None or lag <= LAG_NOTICE_BYTES:
        return None
    return Severity.WARN if lag > LAG_WARN_BYTES else Severity.NOTICE


def _row(c: ArchiveCheck) -> list:
    lag = "算不出(位置为空或无效)" if c.lag is None else human_bytes(max(c.lag, 0))
    recycle = ";已有日志因归档跟不上被强制回收" if c.force_recycle else ""
    return ["归档进度 %s" % (c.node or "-"), "落后 %s(归档节点 %s)%s" % (lag, c.archive_node or "未知", recycle)]


def collect_into(runner, d: DimResult, archive_mode: str) -> int:
    """归档开着时取进度,把表行 / 发现 / 环境说明写进 d(与 walslots.collect_into 同一种构建方式)。返回分片数。"""
    if str(archive_mode or "").strip().lower() != ARCHIVE_ON:
        return 0
    try:
        rows = runner.run(SCRIPT)
    except StaleScriptError:
        return 0        # 没登记 / 旧正文:白名单对齐那一节已经点名,这里不重复
    except access.QueryError as exc:
        d.env_notes.append("归档进度:未取得(%s)。该视图要求开启归档并在主 DN 上查询" % summarize_err(exc))
        return 0
    checks = check_rows(rows)
    for c in checks:
        d.rows.append(_row(c))
        d.findings.extend(findings_of(c))
    return len(checks)
