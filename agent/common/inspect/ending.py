"""不进入取证的三种结局:被拒(rejected)、繁忙(busy)、执行失败(failed)。

三种都建工作目录、写 status.json,输出一句说明 + 状态注释(注释恰好是最后一行)。落盘守护进程据此保证
「每次触发有且只有一个文件夹」。说明只讲发生了什么、现场下一次触发时要怎样,不反问、不等回复。
"""
from __future__ import annotations

import pathlib
import time
from typing import Optional, Sequence, Tuple

from . import naming, status as st, workdir
from .workdir import SessionInfo

EXIT_OK = 0
PHASE_CLOSED = "closed"          # 没进入取证就结束(被拒、繁忙、失败);兜底时原样重放 body


def folder_of(instance: str, session: SessionInfo) -> str:
    return naming.folder_path(instance or "", session.title, int(session.created_ms), session.id)


def elapsed_s(session: SessionInfo, now: Optional[float] = None) -> int:
    now = time.time() if now is None else float(now)
    return max(0, int(round(now - session.created_s)))


def emit(work: pathlib.Path, body: str, value: st.InspectStatus) -> Tuple[int, str]:
    """写 status.json,返回(退出码, 正文 + 状态注释)。"""
    st.write(work, value)
    workdir.updated_state(work, phase=PHASE_CLOSED, status=value.to_dict(), body=body)
    return EXIT_OK, st.with_comment(body, value)


def rejected(work: pathlib.Path, session: SessionInfo, instance: str, reason: str) -> Tuple[int, str]:
    body = ("巡检未执行：触发输入不合格（%s）。\n\n"
            "触发输入要写明实例（实例 IP 或部署时登记的实例别名）；用 JSON 时只认 instance、db、text、alert、window、"
            "hints、source、ref、deadline_s 这些字段，deadline_s 最长 600 秒。" % reason)
    value = st.InspectStatus(folder=folder_of(instance, session), status="rejected",
                             elapsed_s=elapsed_s(session))
    return emit(work, body, value)


def busy(work: pathlib.Path, session: SessionInfo, instance: str, message: str) -> Tuple[int, str]:
    body = "巡检未执行：%s。等当前巡检结束后再触发即可。" % message
    value = st.InspectStatus(folder=folder_of(instance, session), status="busy", elapsed_s=elapsed_s(session))
    return emit(work, body, value)


def failed(work: pathlib.Path, session: SessionInfo, instance: str, reason: str,
           unchecked: Sequence[str] = ()) -> Tuple[int, str]:
    body = ("巡检没有完成：%s。\n\n本次没有取到可用的实测数据，不给结论；"
            "现场排除上述问题后重新触发即可。" % reason)
    value = st.InspectStatus(folder=folder_of(instance, session), status="failed", unchecked=tuple(unchecked),
                             needs_human=1, elapsed_s=elapsed_s(session))
    return emit(work, body, value)
