"""巡检证据台账的建立(第 1、2 轮之后):首诊包 → 台账,打上巡检档标记,记入平台、核实、拐点事实。

- 首诊做成了:与 diagnose.py triage 同一条路径(from_triage_pack),回执、record、render 都能直接用;
- 首诊没做成(超时、出错):建一份空台账(同样的编号格式与会话摘要),平台与核实事实照常记进去,
  后续的 record / render 照常可用 —— 巡检不因库内首诊这一路失败就整次失败。
- started_at 统一取会话创建时刻(计时从会话创建起算,§2.2);inspect 标记让证据门、写作素材与截止线按巡检档走。
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import hashlib
import uuid
from typing import Any, Mapping, Sequence, Tuple

from ..evidence.ledger import EvidenceLedger, from_triage_pack
from . import factlog
from .facts import Fact

MARK_KEYS = ("session_id", "work", "deadline_s", "level", "instance", "db", "window", "alert_verdict",
             "alert_basis", "onset", "sparse", "unchecked", "claims", "topics")


def bare_ledger(instance_key: str, handle: str, env_summary: str = "", query_text: str = "") -> EvidenceLedger:
    """首诊没做成时的空台账:编号格式与首诊包一致(时刻-12 位十六进制),便于 detail / record 统一认。"""
    ledger_id = _dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:12]
    digest = hashlib.sha256(handle.encode()).hexdigest() if handle else ""
    return EvidenceLedger(ledger_id=ledger_id, instance_key=instance_key or "default",
                          env_summary=env_summary or "未建档实例", query_text=query_text, session_digest=digest,
                          triage_summary="库内首诊本次没有做成，台账只含平台与核实事实")


def marker(**fields: Any) -> dict:
    """巡检档标记:只收约定的键,值为空的不写(台账里越少越好读)。"""
    unknown = set(fields) - set(MARK_KEYS)
    if unknown:
        raise ValueError("巡检标记里不认识的键：%s" % "、".join(sorted(unknown)))
    return {k: v for k, v in fields.items() if v not in (None, "", (), [], {})}


def build(pack: Any, *, instance_key: str, handle: str, env_summary: str, query_text: str, started_s: float,
          mark: Mapping[str, Any], facts: Sequence[Fact] = ()) -> Tuple[EvidenceLedger, Tuple[str, ...]]:
    """返回(台账, 新记入的平台/分析事实编号)。台账尚未落盘。"""
    if pack is not None:
        from ..triage import summary as tsummary
        summary = tsummary.render_triage_summary(pack)
        base = from_triage_pack(pack, triage_summary=summary.splitlines()[0] if summary else "",
                                query_text=query_text, session_handle=handle)
    else:
        base = bare_ledger(instance_key, handle, env_summary, query_text)
    ledger = dataclasses.replace(base, started_at=float(started_s), inspect=dict(mark))
    return factlog.record(ledger, facts)
