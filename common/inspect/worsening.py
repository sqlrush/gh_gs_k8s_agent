"""正在恶化、有实测为证的风险:判级规则 2「偏离证据」的第四类(设计 §3.7 第 2 条的补充)。

**为什么要有。** 规则 2 要偏离同期基线才保留 P0/P1。健康检查的发现本身没有基线:第一次巡检、没有历史时,复制槽积压、
归档持续失败、同步备缺失这类风险都会被降成 P2 —— 而它们不是「长期稳定的状态」,是每过一小时都更糟、此刻仍在恶化的风险。
规则 2 已把「此刻正在发生的阻塞」(severity.ACUTE_SOURCES)算作偏离证据,这里照同一思路,窄着补一类:
**正在恶化、有实测为证的风险**。不是笼统的「没有历史就不降级」:同一发现拿不出恶化的实测,照样降 P2。

**认法只看台账里的实测**:健康检查条目摘要里的发现代码(「发现 CODE」,与 health_grade 认代码同一写法)+ 条目的数值,
或同一对象两次实测的趋势。不看模型写的标题、也不看模型写的 exemption_code;待核实(claimed)、未确认的条目不算。
  · 复制槽(WAL_SLOT_INACTIVE、WAL_SLOT_LAG):同一个槽两次实测,保留量在涨,或写入位置在走而保留位置(restart_lsn)没动;
    或一次实测保留量已过 SLOT_WORSE_BYTES(8 GB,健康检查 WAL_SLOT_LAG 的告警线)—— 槽不消费,保留位置不推进,
    写入不停它就只涨不跌,直到写满数据盘。
  · 归档落后(ARCHIVE_LAG):两次实测落后量在涨,或当前日志位置在走而归档位置没动;或一次实测已过 ARCHIVE_WORSE_BYTES
    (10 GB,健康检查的告警线)——
    正常归档只差几个 16 MB 的段,落后到这个量说明归档在失败或跟不上,每写一个段就再多一段,恢复能力的缺口跟着变大。
  · 归档跟不上、日志已被强制回收(ARCHIVE_FORCE_RECYCLE):实测为「是」—— 恢复时间段已经断开。
  · 要求同步确认却没有同步备(SYNC_COMMIT_NO_STANDBY):实测 0 个同步备,**且台账里有写事务确实在等同步的实测**
    (writes_blocked)—— 写事务此刻就在等同步。没有等待的实测时不算恶化(见下)。
两次实测里数值变小的(在恢复)不算恶化。最近几次巡检每次都有的(persistent_codes)仍按「长期如此」处理,由 severity 判;
健康世界不出 P0/P1、告警已恢复类不高于 P2 两条不变。

**脚本发现的申报级别(claim_of)。** 判级规则 1 说脚本发现按 FINDING_CLAIM 折算(严重视同申报 P0)。台账条目不带发现的
严重度,只能按代码认;这里只收严重度固定为「严重」、且此刻就在影响业务的:要求同步确认却没有同步备(SYNC_COMMIT_NO_STANDBY)。
引用它的问题项(健康问题、已确证 / 潜在根因)申报级别至少 P0 —— 模型没给处置优先级、或把它写成 P1 时,不因此被定低;
偏离证据照旧要有(它本身就是恶化中的风险)。

**只有写事务确实在等同步,这条发现才算恶化、才强制至少 P0。** 健康检查发这条发现只看 synchronous_commit 要求同步、
synchronous_standby_names 非空、复制视图里没有 sync 备库,**不看 most_available_sync**(已知限制,白名单里也没取这个参数):
开了它,没有同步备时主库自动降级成异步、照常提交,写入不挂,风险是 RPO 不为 0。所以另要台账里有写事务在等同步的
实测(writes_blocked),以台账实际有的字段为准:首诊记的停在提交上等同步的一拨(triage.commit_wait),同次采样里
等待状态 wait wal sync / SyncRep 的会话数大于 0,或健康检查的活跃会话集中在 COMMIT(ACTIVE_SQL_HOT 的「在: COMMIT」);
台账里写着 most_available_sync=on 时一律不算。拿不出等待的实测,这条发现既不算恶化证据、也不抬申报级别,按常规定级。
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

SLOT_CODES = ("WAL_SLOT_INACTIVE", "WAL_SLOT_LAG")
ARCHIVE_LAG = "ARCHIVE_LAG"
PRESENT_CODES = ("ARCHIVE_FORCE_RECYCLE", "SYNC_COMMIT_NO_STANDBY")    # 实测到就是恶化中的风险
SLOT_WORSE_BYTES = 8 << 30
ARCHIVE_WORSE_BYTES = 10 << 30
_THRESHOLD = {**{c: SLOT_WORSE_BYTES for c in SLOT_CODES}, ARCHIVE_LAG: ARCHIVE_WORSE_BYTES}
CODES = (*SLOT_CODES, ARCHIVE_LAG, *PRESENT_CODES)
ACUTE_CLAIMS = {"SYNC_COMMIT_NO_STANDBY": "P0"}       # 引用它的问题项至少申报这一级(还要 writes_blocked)
_CLAIM_ORDER = ("P0", "P1", "P2")
WAIT_GATED = ("SYNC_COMMIT_NO_STANDBY",)              # 测到还不算恶化:另要写事务在等同步的实测
COMMIT_WAIT_SOURCE = "triage.commit_wait"               # 首诊:停在提交上等同步备确认的一拨(common/triage/session_mix)
_COMMIT_HOT = re.compile(r"在[:：]\s*COMMIT\b", re.I)
_SYNC_WAIT = re.compile(r"(?:wait wal sync|SyncRep|sync rep)\s*(\d+)\s*个", re.I)
_MOST_AVAILABLE_ON = re.compile(r"most_available_sync\s*[=:：]\s*(?:on|true|1)\b", re.I)

_FINDING_CODE = re.compile(r"发现 ([A-Z][A-Z0-9_]+)")
_SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMGTP]?)(?:i?B)?(?![A-Za-z])")
_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40, "P": 1 << 50}
_LSN = r"([0-9A-Fa-f]+/[0-9A-Fa-f]+)"
# 两次实测之间「保留 / 归档位置没动、写入位置在走」:数值四舍五入后看不出涨时靠它(健康检查条目摘要里的原样写法)
_POSITIONS = {
    **{c: re.compile(r"restart_lsn=%s\(当前写入位置 %s\)" % (_LSN, _LSN)) for c in SLOT_CODES},
    ARCHIVE_LAG: re.compile(r"归档位置 %s,当前日志位置 %s" % (_LSN, _LSN)),
}


def size_bytes(text: Any) -> Optional[float]:
    """「173.8G」「未活跃，落后 376.1G」「200.0M」→ 字节数(健康检查按 1024 进位写);认不出为 None。"""
    found = _SIZE.findall(str(text or ""))
    if not found:
        return None
    number, unit = found[-1]
    return float(number) * _UNITS[unit.upper()]


def _lsn(text: str) -> int:
    hi, lo = text.split("/", 1)
    return (int(hi, 16) << 32) | int(lo, 16)


def code_of(item: Any) -> str:
    """台账条目里健康检查给的发现代码;不是实测、没确认或摘要里没有代码时为空。"""
    if getattr(item, "kind", "") != "measured" or not getattr(item, "confirmed", False):
        return ""
    m = _FINDING_CODE.search(str(getattr(item, "summary", "") or ""))
    return m.group(1) if m else ""


def _same_object(items: Iterable[Any], item: Any, code: str) -> List[Any]:
    """同一发现、同一对象(条目的 metric,如「复制槽 cdc_slot」)的实测,按时刻先后(同刻按台账顺序)。"""
    key = str(getattr(item, "metric", "") or "")
    rows = [it for it in items if code_of(it) == code and str(getattr(it, "metric", "") or "") == key]
    return [it for _i, it in sorted(enumerate(rows), key=lambda p: (str(getattr(p[1], "ts", "") or ""), p[0]))]


def _positions_moving(rows: Sequence[Any], code: str) -> bool:
    """两次实测之间写入位置在走、保留 / 归档位置没动(数值四舍五入后看不出涨的时候靠它)。"""
    pattern = _POSITIONS[code]
    pos = [m.groups() for m in (pattern.search(str(getattr(r, "summary", "") or "")) for r in rows) if m]
    if len(pos) < 2:
        return False
    (first_keep, first_cur), (last_keep, last_cur) = pos[0], pos[-1]
    try:
        return first_keep == last_keep and _lsn(last_cur) > _lsn(first_cur)
    except ValueError:
        return False


def _trend(rows: Sequence[Any], code: str) -> str:
    sizes = [(r, size_bytes(getattr(r, "value", ""))) for r in rows]
    sizes = [(r, s) for r, s in sizes if s is not None]
    if len(sizes) >= 2 and sizes[-1][1] > sizes[0][1]:
        return "两次实测从 %s 涨到 %s" % (sizes[0][0].value, sizes[-1][0].value)
    if _positions_moving(rows, code):
        return "两次实测之间写入位置在走、%s没动，%s在涨" % (
            ("保留位置", "保留量") if code in SLOT_CODES else ("归档位置", "落后量"))
    return ""


def reason(item: Any, by_id: Mapping[str, Any]) -> str:
    """这条实测是不是正在恶化的风险;是就返回一句依据(发现代码 + 数值或趋势),否则空串。"""
    code = code_of(item)
    if code in PRESENT_CODES:
        if code in WAIT_GATED and not writes_blocked(by_id.values()):
            return ""
        return "%s 实测为 %s" % (code, getattr(item, "value", "") or "是")
    if code not in _THRESHOLD:
        return ""
    trend = _trend(_same_object(by_id.values(), item, code), code)
    if trend:
        return "%s %s" % (code, trend)
    size = size_bytes(getattr(item, "value", ""))
    if size is not None and size >= _THRESHOLD[code]:
        return "%s 实测 %s，已过 %d GB" % (code, getattr(item, "value", ""), _THRESHOLD[code] >> 30)
    return ""


def reasons(ids: Sequence[str], by_id: Mapping[str, Any]) -> Tuple[str, ...]:
    """引用的实测里正在恶化的风险(去重,按引用顺序)。"""
    found = (reason(by_id[i], by_id) for i in ids if i in by_id)
    return tuple(dict.fromkeys(r for r in found if r))


def _sync_waits(text: str) -> int:
    """同次采样里等待状态是等同步提交(wait wal sync / SyncRep)的会话数。"""
    return sum(int(n) for n in _SYNC_WAIT.findall(text))


def _committing(item: Any, text: str) -> bool:
    if getattr(item, "source", "") == COMMIT_WAIT_SOURCE:
        return bool(_number(getattr(item, "value", None)))
    return (code_of(item) == "ACTIVE_SQL_HOT" and bool(_COMMIT_HOT.search(text))) or _sync_waits(text) > 0


def writes_blocked(items: Iterable[Any]) -> bool:
    """台账里有写事务确实在等同步的实测,且没有写着 most_available_sync=on(会自动降级、不阻塞)的。"""
    rows = [it for it in items if getattr(it, "kind", "") == "measured" and getattr(it, "confirmed", False)]
    texts = [str(getattr(it, "summary", "") or "") for it in rows]
    if any(_MOST_AVAILABLE_ON.search(t) for t in texts):
        return False
    return any(_committing(it, t) for it, t in zip(rows, texts))


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def claim_of(ids: Sequence[str], by_id: Mapping[str, Any]) -> str:
    """引用的实测里脚本发现带来的申报级别(ACUTE_CLAIMS,还要台账里有写事务卡住的实测);没有为空串。"""
    found = [ACUTE_CLAIMS[c] for c in (code_of(by_id[i]) for i in ids if i in by_id) if c in ACUTE_CLAIMS]
    if found and writes_blocked(by_id.values()):
        return min(found, key=_CLAIM_ORDER.index)
    from .readings import stalled_slot
    for key in ids:
        item = by_id.get(key)
        if (code_of(item) == "WAL_SLOT_INACTIVE" and
                (size_bytes(getattr(item, "value", "")) or 0) >= SLOT_WORSE_BYTES and
                stalled_slot(item, by_id.values())):
            return "P1"
    return ""


__all__ = ["ACUTE_CLAIMS", "CODES", "claim_of", "code_of", "reason", "reasons", "size_bytes", "writes_blocked"]
