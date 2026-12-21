"""事务号跨度对照 2^31 / 2^32(v1.7.3)。

**为什么要有。** 本内核是 64 位事务号,但页上的元组只存 32 位偏移:事务号 = 页基准 + 偏移,一页里能放的事务号跨度
不能超过 2^32 − 1。回收下限(最老 xmin,逻辑复制槽的 catalog_xmin 只挡系统表)推不动时,下一个事务号与它的差一旦
越过 2^32,留着老元组、冻结不了的页就推不动基准,新事务号放不进去(报 Can't fit xid into page 一类错误)。
原先报告只写「最老 xmin 落后下一个事务号 N 个」,N 是几十亿时也没有对照,读的人看不出已经越界;复制槽一行只有
原始的 xmin / catalog_xmin,算差值要自己做。这里把差值直接算出来,与 2^31、2^32 对照;只按读数下结论。

**处置。** 不活跃、且差值已超过 2^31 的复制槽(回收下限被它钉住几十亿个事务号)给出删除语句,写明先与下游负责人
确认没有在用、经审批由 DBA 人工执行;差值小的不活跃槽(如夜间才连上消费的同步)不给删除建议。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import pathlib
import re
import sys
from typing import List, Optional

_HERE = pathlib.Path(__file__).resolve()
for _parent in _HERE.parents:
    if (_parent / "common" / "finding.py").exists():
        if str(_parent) not in sys.path:
            sys.path.insert(0, str(_parent))
        break

from common.finding import Finding, Severity  # noqa: E402

TWO_31 = 2 ** 31
TWO_32 = 2 ** 32
_FIELD = re.compile(r"\b(xmin|catalog_xmin|active)=(\S*)")
_SLOT_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def _int(text) -> Optional[int]:
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        try:
            value = int(float(str(text).strip()))       # 取数层可能把整数读成浮点写法(如 4500000000.0)
        except (TypeError, ValueError, OverflowError):
            return None
    return value if value > 0 else None


def fmt(n: int) -> str:
    return "{:,}".format(int(n))


def compare(span: int) -> str:
    """差值与 2^31、2^32 对照的一句话;不到 2^31 时为空串(不渲染)。"""
    if span > TWO_32 - 1:
        return ("已超过 2^32（%s）：页上元组只存 32 位事务号偏移（事务号 = 页基准 + 偏移），一页里的跨度不能超过 2^32 − 1，"
                "受这个下限约束、冻结不了的页推不动基准，新事务号放不进去（Can't fit xid into page 一类报错）；"
                "VACUUM FULL、调冻结参数、重启都推不动这个下限，要先处理挡着的来源"
                % fmt(TWO_32))
    if span > TWO_31:
        return ("已超过 2^31（%s），离 2^32（%s）只差 %s 个：再不推进，受它约束的页会推不动基准、新事务号放不进去"
                % (fmt(TWO_31), fmt(TWO_32), fmt(TWO_32 - span)))
    return ""


def lag_note(oldest: Optional[float], nxt: Optional[float]) -> str:
    """「最老 xmin 落后下一个事务号」超过 2^31 时补的对照(括号里一句)。"""
    if not oldest or not nxt or nxt < oldest:
        return ""
    text = compare(int(nxt - oldest))
    return "（%s）" % text if text else ""


def slot_fields(detail) -> dict:
    return {k: v for k, v in _FIELD.findall(str(detail or ""))}


def slot_note(identifier, detail, next_xid: Optional[float]) -> str:
    """复制槽一行:当前事务号与 catalog_xmin / xmin 的差值、与 2^31 / 2^32 的对照;不活跃且超过 2^31 的给删除语句。"""
    if not next_xid:
        return ""
    f = slot_fields(detail)
    parts, worst = [], 0
    for key, label in (("catalog_xmin", "catalog_xmin（只挡系统表的回收与冻结）"), ("xmin", "xmin")):
        value = _int(f.get(key))
        if value is None or next_xid < value:
            continue
        span = int(next_xid) - value
        worst = max(worst, span)
        verdict = compare(span)
        parts.append("当前事务号 %s 与 %s %s 相差 %s%s" % (fmt(next_xid), label, fmt(value), fmt(span),
                                                       "，" + verdict if verdict else ""))
    if not parts:
        return ""
    out = "；".join(parts)
    inactive = str(f.get("active") or "").strip().lower() in ("f", "false", "0")
    name = str(identifier or "").strip()
    if inactive and worst > TWO_31 and _SLOT_NAME.fullmatch(name):
        out += ("。处置（需人工执行）：这个槽不活跃、把回收下限钉在几十亿个事务号之前，先与它的下游负责人确认链路已下线、"
                "没有在用的下游（不活跃不等于废弃），经审批由 DBA 人工删除复制槽 %s（在线操作，不用重启），"
                "再对系统表做普通 VACUUM（或等防回卷的自动清理推进），复查最老 xmin 的落后量回落" % name)
    return out


# --- 发现(--format json 只带发现,diagnose.py record 据此记账) ---------------------------------------------
# 差值越过 2^31 才成为发现(与报告里的对照同一门槛):复制槽一条(对象是「复制槽 名」,取 catalog_xmin / xmin 里差值大的那个),
# 节点一条(最老 xmin 落后下一个事务号;最老 xmin 与某个复制槽的 catalog_xmin / xmin 逐位相同时点名这个槽)。
# 有越界的来源时,同批不活跃、差值不到 2^31 的复制槽各记一条提示级对照:按读数它不是钉住回收下限的那个。
# 数值是差值原值(整数);依据开头一句写「谁挡住回收下限、导致相差多少个事务号」,记账摘要截断后仍看得到对象与量级。
DIMENSION = "事务号跨度"
CODE = "xid_span"
THRESHOLD = "2^31 = %s（告警）；2^32 − 1 = %s（严重，一页里事务号跨度的上限）" % (fmt(TWO_31), fmt(TWO_32 - 1))
DISPOSAL_SLOT = ("处置[需人工执行]：这个槽不活跃，先与它的下游负责人确认链路已下线、没有在用的下游（不活跃不等于废弃），"
                 "经审批由 DBA 人工删除复制槽 %s（在线操作，不用重启），再对系统表做普通 VACUUM，复查最老 xmin 的落后量回落")
KEEP_NOTE = ("不到 2^31，远小于回收下限的落后量 %s 个，按读数不是钉住回收下限的那个；不活跃也可能只是按时段连接的下游此刻断开，"
             "保留它，不作为这次的处置对象")


def _severity(span: int) -> Severity:
    return Severity.CRITICAL if span > TWO_32 - 1 else Severity.WARN


def _verdict(span: int) -> str:
    if span > TWO_32 - 1:
        return "已超过 2^32 − 1（%s），新事务号放不进受这个下限约束、冻结不了的页" % fmt(TWO_32 - 1)
    return "已超过 2^31（%s），离 2^32（%s）只差 %s 个" % (fmt(TWO_31), fmt(TWO_32), fmt(TWO_32 - span))


def _inactive(fields: dict) -> bool:
    return str(fields.get("active") or "").strip().lower() in ("f", "false", "0")


def _slot_span(row: dict, next_xid: int):
    """(差值, 字段名, 字段值);槽名或读数取不到时为 None。"""
    name = str(row.get("identifier") or "").strip()
    f = slot_fields(row.get("detail"))
    spans = [(next_xid - v, key, v) for key in ("catalog_xmin", "xmin")
             for v in [_int(f.get(key))] if v is not None and next_xid >= v]
    return max(spans) if name and spans else None


def _slot_finding(row: dict, next_xid: int) -> List[Finding]:
    got = _slot_span(row, next_xid)
    if got is None or got[0] <= TWO_31:
        return []
    span, key, value = got
    name = str(row.get("identifier")).strip()
    disposal = DISPOSAL_SLOT % name if _inactive(slot_fields(row.get("detail"))) and _SLOT_NAME.fullmatch(name) else ""
    evidence = "复制槽 %s 的 %s（%s）挡住回收下限，导致与当前事务号 %s 相差 %s 个，%s%s" % (
        name, key, fmt(value), fmt(next_xid), fmt(span), _verdict(span), "。" + disposal if disposal else "")
    return [Finding(DIMENSION, CODE, _severity(span), "%s 与当前事务号的差值" % key, str(span), THRESHOLD, evidence)]


def _keep_finding(row: dict, next_xid: int, worst: int) -> List[Finding]:
    """越界来源之外、不活跃且差值不到 2^31 的槽:提示级对照(只在有越界来源时出)。"""
    got = _slot_span(row, next_xid)
    if got is None or got[0] > TWO_31 or not _inactive(slot_fields(row.get("detail"))):
        return []
    span, key, value = got
    evidence = "复制槽 %s 的 %s（%s）与当前事务号相差 %s 个，%s" % (
        str(row.get("identifier")).strip(), key, fmt(value), fmt(span), KEEP_NOTE % fmt(worst))
    return [Finding(DIMENSION, CODE, Severity.NOTICE, "%s 与当前事务号的差值" % key, str(span), THRESHOLD, evidence)]


def _holder(oldest: int, slots: List[dict]) -> str:
    """与最老 xmin 逐位相同的复制槽字段:「复制槽 X 的 catalog_xmin」;没有为空串。"""
    for row in slots:
        f = slot_fields(row.get("detail"))
        for key in ("catalog_xmin", "xmin"):
            if _int(f.get(key)) == oldest and str(row.get("identifier") or "").strip():
                return "复制槽 %s 的 %s" % (str(row["identifier"]).strip(), key)
    return ""


def _lag_finding(row: dict, slots: List[dict]) -> List[Finding]:
    oldest, nxt = _int(row.get("oldest_xmin")), _int(row.get("next_xid"))
    if oldest is None or nxt is None or nxt - oldest <= TWO_31:
        return []
    span, node, holder = nxt - oldest, str(row.get("node") or "本节点"), _holder(oldest, slots)
    who = "等于%s，由它挡住回收下限" % holder if holder else "挡住回收下限"
    evidence = "%s 的最老 xmin（%s）%s，导致与下一个事务号 %s 相差 %s 个，%s" % (
        node, fmt(oldest), who, fmt(nxt), fmt(span), _verdict(span))
    return [Finding(DIMENSION, CODE, _severity(span), "最老 xmin 落后下一个事务号", str(span), THRESHOLD, evidence)]


def findings(blockers, xid_lag) -> List[Finding]:
    """事务号跨度越过 2^31 的发现:各节点的最老 xmin 落后量,各复制槽(用第一个节点的下一个事务号);
    有越界来源时,其余不活跃小跨度槽各一条提示级对照。"""
    lag_rows = [r for r in xid_lag or [] if isinstance(r, dict)]
    slots = [x for x in blockers or [] if isinstance(x, dict) and x.get("source") == "replication_slot"]
    out = [f for r in lag_rows for f in _lag_finding(r, slots)]
    next_xid = next((v for r in lag_rows if (v := _int(r.get("next_xid")))), None)
    if next_xid is None:
        return out
    out += [f for x in slots for f in _slot_finding(x, next_xid)]
    if not out:
        return out
    worst = max(int(f.value) for f in out)
    return out + [f for x in slots for f in _keep_finding(x, next_xid, worst)]
