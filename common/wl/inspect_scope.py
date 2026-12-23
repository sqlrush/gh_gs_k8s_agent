"""巡检旁路只能使用本轮已启动的实例、句柄和台账。"""
from __future__ import annotations

import os
import time
from typing import Optional

from ..evidence.ledger import load_session_ledger
from ..inspect import workdir
from ..triage.budget import inspect_render_deadline_s

RECORD_ENV = "GSDB_INSPECT_RECORD_LEDGER"
REFUSAL = "未核实本轮巡检的实例、句柄和台账，请使用 inspect.py start 返回的参数"


def active(ledger: str, handle: str, instance_key: str, *, now: Optional[float] = None) -> str:
    sid = os.environ.get(workdir.ENV_SESSION_ID, "").strip()
    try:
        work = workdir.work_dir(workdir.work_root(), sid)
        state = workdir.load_state(work)
        ref = state["ledger"]
        if (not ref or not handle or not instance_key or state.get("phase") != "started"
                or state["session"]["id"] != sid or state["handle"] != handle
                or state["instance_key"] != instance_key or (ledger and ledger != ref)):
            raise ValueError
        evidence = load_session_ledger(ref, instance_key=instance_key, session_handle=handle)
        mark = evidence.inspect
        if (not mark or mark["session_id"] != sid or mark["work"] != str(work)
                or mark["deadline_s"] != state["deadline_s"]
                or evidence.started_at != state["session"]["created_ms"] / 1000):
            raise ValueError
        elapsed = (time.time() if now is None else now) - evidence.started_at
        cutoff = inspect_render_deadline_s(mark["deadline_s"])
    except (ValueError, OSError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError(REFUSAL) from exc
    if not 0 <= elapsed < cutoff:
        raise ValueError("巡检已到取证截止点或计时无效，请按现有证据收尾")
    return ref
