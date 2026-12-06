"""阻塞根会话历史语句线索查询封装(单项失败自动降级)。"""
from __future__ import annotations

from typing import Any

from common.grmp.safe_call import SafeResult, safe_run

ROOT_CLUES_SCRIPT = "lockwait.root_clues"


def fetch_root_clues(runner: Any, pid: int, limit: int = 20) -> SafeResult:
    """查询指定阻塞根会话上下文及同事务窗口内历史语句,失败时单项降级。"""
    return safe_run(runner, ROOT_CLUES_SCRIPT, {"pid": int(pid), "limit": int(limit)})
