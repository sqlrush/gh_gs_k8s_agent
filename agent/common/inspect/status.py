"""状态 JSON(设计 §2.3、对接约定 3):正文最后一行的 HTML 注释,与工作目录里的 status.json 同内容。

    <!-- inspect-status {"folder":…,"status":…,"top_severity":…,"alert_verdict":…,"needs_human":…,
                         "unchecked":[…],"elapsed_s":…,"fallback":…} -->

内容由脚本按台账与结论算出(severity.py),模型只负责原样贴在正文最后;插件收尾时拿正文末行与 status.json 比对。
键的顺序固定、JSON 紧凑写法固定,两边逐字比较即可,不用解析后再比。
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import re
from typing import Any, Mapping, Optional, Tuple

from . import naming, workdir

STATUSES = ("healthy", "issues", "rejected", "busy", "failed")
SEVERITIES = ("P0", "P1", "P2", "none")
VERDICTS = ("confirmed", "recovered", "not_reproduced", "metric_mismatch", "n/a")
KEYS = ("folder", "status", "top_severity", "alert_verdict", "needs_human", "unchecked", "elapsed_s", "fallback")
PREFIX = naming.STATUS_OPEN
SUFFIX = naming.STATUS_CLOSE
_LINE_RE = re.compile(r"^<!-- inspect-status (\{.*\}) -->$")
_ANY_RE = re.compile(r"^[ \t]*<!--\s*inspect-status\b.*?-->[ \t]*$", re.M)
MAX_UNCHECKED = 40


class StatusError(ValueError):
    """状态字段不合法:脚本的 bug,不该静默写出去。"""


@dataclasses.dataclass(frozen=True)
class InspectStatus:
    folder: str
    status: str
    top_severity: str = "none"
    alert_verdict: str = "n/a"
    needs_human: int = 0
    unchecked: Tuple[str, ...] = ()
    elapsed_s: int = 0
    fallback: bool = False

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise StatusError("status 须为 %s 之一,收到 %r" % ("/".join(STATUSES), self.status))
        if self.top_severity not in SEVERITIES:
            raise StatusError("top_severity 须为 %s 之一,收到 %r" % ("/".join(SEVERITIES), self.top_severity))
        if self.alert_verdict not in VERDICTS:
            raise StatusError("alert_verdict 须为 %s 之一,收到 %r" % ("/".join(VERDICTS), self.alert_verdict))
        if self.status == "healthy" and self.top_severity in ("P0", "P1"):
            raise StatusError("healthy 不能带 P0/P1")
        object.__setattr__(self, "unchecked", tuple(dict.fromkeys(str(u) for u in self.unchecked if str(u).strip()))
                           [:MAX_UNCHECKED])
        object.__setattr__(self, "needs_human", max(0, int(self.needs_human)))
        object.__setattr__(self, "elapsed_s", max(0, int(self.elapsed_s)))

    def to_dict(self) -> dict:
        return {"folder": self.folder, "status": self.status, "top_severity": self.top_severity,
                "alert_verdict": self.alert_verdict, "needs_human": self.needs_human,
                "unchecked": list(self.unchecked), "elapsed_s": self.elapsed_s, "fallback": bool(self.fallback)}

    def comment(self) -> str:
        """与落盘守护进程同一个渲染函数(naming.render_status_comment),两边逐字一致。"""
        return naming.render_status_comment(self.to_dict())

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InspectStatus":
        missing = [k for k in KEYS if k not in data]
        if missing:
            raise StatusError("状态缺少字段:%s" % "、".join(missing))
        return cls(folder=str(data["folder"]), status=str(data["status"]), top_severity=str(data["top_severity"]),
                   alert_verdict=str(data["alert_verdict"]), needs_human=int(data["needs_human"]),
                   unchecked=tuple(data["unchecked"] or ()), elapsed_s=int(data["elapsed_s"]),
                   fallback=data["fallback"] is True)


def parse_comment(line: str) -> Optional[InspectStatus]:
    """一行状态注释 → InspectStatus;不是这种行或内容不合法返回 None。"""
    m = _LINE_RE.match((line or "").strip())
    if not m:
        return None
    try:
        return InspectStatus.from_dict(json.loads(m.group(1)))
    except (ValueError, TypeError):
        return None


def last_line(text: str) -> str:
    lines = [ln for ln in (text or "").rstrip().splitlines() if ln.strip()]
    return lines[-1].strip() if lines else ""


def strip_comments(text: str) -> str:
    """去掉正文里所有状态注释行(模型抄错、抄多份时用)。"""
    return _ANY_RE.sub("", text or "").rstrip()


def with_comment(text: str, status: InspectStatus) -> str:
    """正文 + 空行 + 状态注释(注释恰好是最后一行)。"""
    body = strip_comments(text)
    return (body + "\n\n" if body else "") + status.comment() + "\n"


def write(work: pathlib.Path, status: InspectStatus) -> pathlib.Path:
    return workdir.write_json(pathlib.Path(work) / workdir.STATUS_FILE, status.to_dict())


def read(work: pathlib.Path) -> Optional[InspectStatus]:
    """status.json → InspectStatus;没有返回 None,内容坏了抛 StatusError / ValueError。"""
    data = workdir.read_json(pathlib.Path(work) / workdir.STATUS_FILE)
    if data is None:
        return None
    if not isinstance(data, Mapping):
        raise StatusError("status.json 须为 JSON 对象")
    return InspectStatus.from_dict(data)


def matches(text: str, status: InspectStatus) -> bool:
    """正文最后一行恰是这份状态注释(逐字)。"""
    return last_line(text) == status.comment()
