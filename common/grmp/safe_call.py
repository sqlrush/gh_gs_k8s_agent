"""白名单单条查询的单项降级调用器。

每条新增白名单 SQL 都通过本模块调用:
  - 正常返回 → SafeResult(ok=True, rows=(...))
  - 单条取数失败(QueryError / StaleScriptError / TimeoutError / OSError) →
    不中断整个诊断或采集流程,原样保留报错与白名单未对齐发现(stale_finding),
    由调用方汇总展示「单项未采集原因」与「白名单没对齐」提示;
  - 契约缺陷(ParamError / ColumnError / SessionUnavailable)照常穿透抛出,
    绝不静默吞掉调用方或脚本定义错误(见 common/grmp/errors.py)。
"""
from __future__ import annotations

import dataclasses
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from . import stale
from .errors import QueryError


@dataclasses.dataclass(frozen=True)
class SafeResult:
    """单条白名单脚本的一次执行结果(不可变)。"""

    script: str
    ok: bool
    rows: Tuple[Dict[str, str], ...] = ()
    error: str = ""
    skipped_reason: str = ""
    stale_finding: Optional[stale.Finding] = None
    elapsed_ms: int = 0

    @property
    def is_stale(self) -> bool:
        return self.stale_finding is not None

    @property
    def reason(self) -> str:
        return self.skipped_reason or self.error

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "script": self.script,
            "ok": self.ok,
            "row_count": len(self.rows),
            "elapsed_ms": self.elapsed_ms,
        }
        if self.error:
            payload["error"] = self.error
        if self.skipped_reason:
            payload["skipped_reason"] = self.skipped_reason
        if self.stale_finding is not None:
            payload["stale"] = self.stale_finding.to_dict()
        return payload


def _brief_error(exc: Exception) -> str:
    text = str(exc).strip()
    if not text:
        return type(exc).__name__
    return text.splitlines()[0][:240]


def safe_run(
    runner: Any,
    script: str,
    values: Optional[Mapping[str, Any]] = None,
    *,
    skip_reason: str = "",
) -> SafeResult:
    """执行单条白名单脚本;运行时失败时单项降级,绝不拖垮其它采集项。"""
    if skip_reason:
        return SafeResult(script=script, ok=False, skipped_reason=skip_reason)
    started = time.monotonic()
    try:
        raw = runner.run(script, dict(values) if values else {})
    except stale.StaleScriptError as exc:
        ms = int((time.monotonic() - started) * 1000)
        return SafeResult(
            script=script,
            ok=False,
            error=_brief_error(exc),
            stale_finding=exc.finding,
            elapsed_ms=ms,
        )
    except (QueryError, TimeoutError, OSError) as exc:
        ms = int((time.monotonic() - started) * 1000)
        return SafeResult(
            script=script,
            ok=False,
            error=_brief_error(exc),
            elapsed_ms=ms,
        )
    ms = int((time.monotonic() - started) * 1000)
    rows = tuple(dict(r) for r in (raw or ()) if isinstance(r, Mapping))
    return SafeResult(script=script, ok=True, rows=rows, elapsed_ms=ms)


def collect_stale_findings(results: Iterable[SafeResult]) -> List[stale.Finding]:
    """从一组单项调用结果中汇总去重后的白名单未对齐发现。"""
    seen = set()
    out: List[stale.Finding] = []
    for item in results:
        finding = item.stale_finding
        if finding is not None and finding.script not in seen:
            seen.add(finding.script)
            out.append(finding)
    return out


def format_unavailable(results: Iterable[SafeResult]) -> List[str]:
    """把失败或跳过的单项整理成可读降级说明列表。"""
    lines: List[str] = []
    for item in results:
        if item.ok:
            continue
        if item.skipped_reason:
            lines.append("%s:已跳过(%s)" % (item.script, item.skipped_reason))
        else:
            lines.append("%s:单项降级(%s)" % (item.script, item.error or "未知错误"))
    return lines


__all__ = ["SafeResult", "safe_run", "collect_stale_findings", "format_unavailable"]
