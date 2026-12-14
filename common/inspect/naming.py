"""巡检落盘的命名与元数据:子文件夹名、日期目录、状态注释、report.json(inspect-report/v1)。

全部是纯函数、只用标准库。落盘守护进程(docker/inspect_archiver.py)和巡检编排(状态注释里的 folder)都调这里,
所以两边写出来的文件夹名一字不差 —— 扫描方拿接口返回里的 folder 就能在 NAS 上找到对应的文件夹。

命名(设计 §2.4):巡检_<实例名>_<会话标题>_<HHMMSS>_<会话 ID 后 6 位>
  - 实例名取触发输入的 instance;缺实例(被拒)时写「无实例」,好让每次触发都有且只有一个文件夹;
  - 会话标题是现场建会话时传的 title;没传时 opencode 会填默认标题「New session - <时间>」,按「没传」处理、整段省掉;
  - 中文、字母、数字和 ._- 以外的字符一律换成 _;标题最长 40 字,整名最长 120 字;
  - 另限整名不超过 240 字节:NAS 上单个文件名的上限是 255 字节,一个汉字占 3 字节,120 个汉字就超了;
  - 时刻与日期目录按东八区的会话创建时刻;跨零点的巡检归开始那天。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA = "inspect-report/v1"
PREFIX = "巡检"
NO_INSTANCE = "无实例"
TZ = _dt.timezone(_dt.timedelta(hours=8))
TITLE_MAX = 40
NAME_MAX = 120
NAME_MAX_BYTES = 240
SESSION_TAIL = 6

# 正文最后一行的状态注释:<!-- inspect-status {...} -->(设计 §2.3)
STATUS_OPEN = "<!-- inspect-status "
STATUS_CLOSE = " -->"
STATUS_FIELDS = ("folder", "status", "top_severity", "alert_verdict", "needs_human", "unchecked", "elapsed_s",
                 "fallback")
# 已约定的状态值(巡检编排给出);校验只要求「小写字母与下划线」,新增状态值不必改这里
KNOWN_STATUSES = ("healthy", "issues", "rejected", "busy", "failed")   # 与 status.py STATUSES 一致
# 最高级别(对接约定 3):P0/P1/P2,没有任何发现时 none;P3 与空串留给旧数据与兜底,校验照样放行
SEVERITIES = ("none", "P0", "P1", "P2", "P3", "")

# opencode 1.18.27 没传 title 时的默认标题(子会话是 Child session)
_DEFAULT_TITLE = re.compile(r"^(?:New|Child) session - \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_KEEP_CHAR = re.compile(r"[0-9A-Za-z._\-\u3400-\u4dbf\u4e00-\u9fff]")
_STATUS_LINE = re.compile(r"^<!-- inspect-status (\{.*\}) -->$")
_STATUS_WORD = re.compile(r"^[a-z][a-z_]*$")
_LOCAL_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
_FOLDER = re.compile(r"^\d{4}-\d{2}-\d{2}/%s_[^/]+$" % PREFIX)
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

REPORT_KEYS = ("schema", "folder", "session_id", "session_title", "instance", "db", "role", "trigger", "started_at",
               "finished_at", "elapsed_s", "status", "top_severity", "alert_verdict", "findings", "needs_human",
               "unchecked", "fallback", "files", "agent")


class NamingError(ValueError):
    """命名的输入不合法(会话 ID 为空、创建时刻为负)。调用方的 bug,不该静默放过。"""


# ---------------------------------------------------------------- 名字

def sanitize(text: str) -> str:
    """中文、字母、数字和 ._- 以外的字符一律换成 _(逐字替换,不合并)。"""
    return "".join(ch if _KEEP_CHAR.fullmatch(ch) else "_" for ch in str(text or ""))


def is_default_title(title: str) -> bool:
    return bool(_DEFAULT_TITLE.match(str(title or "").strip()))


def caller_title(title: str) -> str:
    """现场建会话时传的标题;opencode 填的默认标题视为没传。"""
    text = str(title or "").strip()
    return "" if is_default_title(text) else text


def local_time(ms: int) -> _dt.datetime:
    if not isinstance(ms, int) or isinstance(ms, bool) or ms < 0:
        raise NamingError("时刻要是非负整数毫秒,收到 %r" % (ms,))
    return _dt.datetime.fromtimestamp(ms / 1000, tz=TZ)


def iso_local(ms: int) -> str:
    """毫秒时间戳 → 2026-12-11T09:45:12+08:00(东八区,到秒)。"""
    return local_time(ms).replace(microsecond=0).isoformat()


def date_dir(created_ms: int) -> str:
    """日期目录:东八区的会话创建日期。跨零点的巡检按开始那天归档。"""
    return local_time(created_ms).strftime("%Y-%m-%d")


def _fits(name: str) -> bool:
    return len(name) <= NAME_MAX and len(name.encode("utf-8")) <= NAME_MAX_BYTES


def _compose(instance: str, title: str, tail: str) -> str:
    return "%s_%s%s%s" % (PREFIX, instance, "_" + title if title else "", tail)


def folder_name(instance: str, title: str, created_ms: int, session_id: str) -> str:
    """巡检_<实例名>_<会话标题>_<HHMMSS>_<会话号>。超长时先截标题,再截实例名;时刻与会话号不截(保证不重名)。"""
    sid = sanitize(str(session_id or "").strip())
    if not sid:
        raise NamingError("会话 ID 不能为空")
    tail = "_%s_%s" % (local_time(created_ms).strftime("%H%M%S"), sid[-SESSION_TAIL:])
    inst = sanitize(str(instance or "").strip()) or NO_INSTANCE
    head = sanitize(caller_title(title))[:TITLE_MAX]
    while head and not _fits(_compose(inst, head, tail)):
        head = head[:-1]
    while len(inst) > 1 and not _fits(_compose(inst, head, tail)):
        inst = inst[:-1]
    return _compose(inst, head, tail)


def folder_path(instance: str, title: str, created_ms: int, session_id: str) -> str:
    """<日期>/<子文件夹名>:状态注释与 report.json 的 folder 字段。"""
    return "%s/%s" % (date_dir(created_ms), folder_name(instance, title, created_ms, session_id))


# ---------------------------------------------------------------- 状态注释

def render_status_comment(status: Mapping[str, Any]) -> str:
    """状态 JSON → 正文最后一行的 HTML 注释(按 Markdown 显示时看不到)。"""
    return STATUS_OPEN + json.dumps(dict(status), ensure_ascii=False, separators=(",", ":")) + STATUS_CLOSE


def split_status_comment(text: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """正文 → (去掉状态注释的正文, 状态 JSON)。最后一个非空行不是合法的状态注释时返回 (原文, None)。

    只认最后一个非空行:正文中间引用的同样文字不算(例如正文在讲状态注释的格式)。
    """
    raw = str(text or "")
    lines = raw.rstrip("\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        return raw, None
    m = _STATUS_LINE.match(lines[-1].strip())
    if not m:
        return raw, None
    try:
        status = json.loads(m.group(1))
    except ValueError:
        return raw, None
    if not isinstance(status, dict):
        return raw, None
    return "\n".join(lines[:-1]).rstrip("\n"), status


# ---------------------------------------------------------------- report.json

def file_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _str_list(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v) for v in value if str(v).strip()]


def _findings(value: Any) -> List[Dict[str, str]]:
    if not isinstance(value, (list, tuple)):
        return []
    return [{"severity": _text(f.get("severity")), "title": _text(f.get("title")),
             "confidence": _text(f.get("confidence"))} for f in value if isinstance(f, Mapping)]


def _needs_human(status: Mapping[str, Any], details: Mapping[str, Any]) -> List[str]:
    """report.json 里是逐条的「待人工确认」;状态注释里只有条数。拿不到逐条时留一句指向正文,不丢掉条数。"""
    for value in (details.get("needs_human"), status.get("needs_human")):
        if isinstance(value, (list, tuple)):
            return _str_list(value)
    count = status.get("needs_human")
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        return ["正文「待人工确认」一节共 %d 项" % count]
    return []


def build_report(*, folder: str, session_id: str, session_title: str, trigger: Mapping[str, Any],
                 status: Mapping[str, Any], started_ms: int, finished_ms: int, files: Mapping[str, Any],
                 image: str, model: str = "", details: Optional[Mapping[str, Any]] = None,
                 fallback: bool = False) -> Dict[str, Any]:
    """组装 report.json(新对象,不改入参)。

    trigger   触发输入(trigger.json 解析出的对象;纯文本触发时为空对象)
    status    状态注释里的 JSON(或工作目录的 status.json)
    details   巡检编排另给的明细(role、level、db、findings、needs_human 逐条),没有就空
    """
    extra = dict(details or {})
    return {
        "schema": SCHEMA,
        "folder": folder,
        "session_id": str(session_id),
        "session_title": caller_title(session_title),
        "instance": _text(trigger.get("instance")),
        "db": _text(extra.get("db") or trigger.get("db")),
        "role": _text(extra.get("role")),
        "trigger": {"source": _text(trigger.get("source")),
                    "ref": _text(trigger.get("ref")),
                    "level": _text(extra.get("level"))},
        "started_at": iso_local(started_ms),
        "finished_at": iso_local(max(started_ms, finished_ms)),
        "elapsed_s": max(0, int(round((finished_ms - started_ms) / 1000))),
        "status": _text(status.get("status")) or "failed",
        "top_severity": _text(status.get("top_severity")),
        "alert_verdict": _text(status.get("alert_verdict")),
        "findings": _findings(extra.get("findings")),
        "needs_human": _needs_human(status, extra),
        "unchecked": _str_list(status.get("unchecked")),
        "fallback": bool(fallback or status.get("fallback") is True),
        "files": dict(files),
        "agent": {"image": _text(image), "model": _text(model)},
    }


def _check_str_fields(obj: Mapping[str, Any], keys: Sequence[str], where: str) -> List[str]:
    return ["%s%s 要是字符串" % (where, k) for k in keys if not isinstance(obj.get(k), str)]


def _check_list(obj: Mapping[str, Any], key: str) -> List[str]:
    value = obj.get(key)
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return ["%s 要是字符串列表" % key]
    return []


def _check_findings(value: Any) -> List[str]:
    if not isinstance(value, list):
        return ["findings 要是列表"]
    out: List[str] = []
    for i, item in enumerate(value):
        if not isinstance(item, Mapping):
            out.append("findings[%d] 要是对象" % i)
            continue
        out += _check_str_fields(item, ("severity", "title", "confidence"), "findings[%d]." % i)
    return out


def _check_files(value: Any) -> List[str]:
    if not isinstance(value, Mapping):
        return ["files 要是对象"]
    out = ["files[%s] 要是 sha256:<64 位十六进制>" % k for k in ("report.md", "trigger.json")
           if not _DIGEST.match(str(value.get(k) or ""))]
    count = value.get("ledger/")
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        out.append("files[ledger/] 要是非负整数(台账文件数)")
    return out


def _check_scalars(obj: Mapping[str, Any]) -> List[str]:
    out: List[str] = []
    if obj.get("schema") != SCHEMA:
        out.append("schema 要是 %s" % SCHEMA)
    if not _FOLDER.match(str(obj.get("folder") or "")):
        out.append("folder 要是 <YYYY-MM-DD>/%s_… 的形状" % PREFIX)
    if not str(obj.get("session_id") or "").startswith("ses"):
        out.append("session_id 要是 opencode 的会话 ID(ses 开头)")
    out += _check_str_fields(obj, ("session_title", "instance", "db", "role", "alert_verdict"), "")
    for key in ("started_at", "finished_at"):
        if not _LOCAL_ISO.match(str(obj.get(key) or "")):
            out.append("%s 要是带 +08:00 的时间(如 2026-12-11T09:45:12+08:00)" % key)
    elapsed = obj.get("elapsed_s")
    if not isinstance(elapsed, int) or isinstance(elapsed, bool) or elapsed < 0:
        out.append("elapsed_s 要是非负整数")
    if not _STATUS_WORD.match(str(obj.get("status") or "")):
        out.append("status 要是小写英文状态值(如 %s)" % "/".join(KNOWN_STATUSES))
    if obj.get("top_severity") not in SEVERITIES:
        out.append("top_severity 只能是 %s 或空" % "/".join(s for s in SEVERITIES if s))   # none/P0/P1/P2/P3
    if not isinstance(obj.get("fallback"), bool):
        out.append("fallback 要是布尔值")
    return out


def validate_report(obj: Any) -> List[str]:
    """不依赖第三方库的 inspect-report/v1 校验。返回问题列表,空 = 通过。"""
    if not isinstance(obj, Mapping):
        return ["report.json 要是 JSON 对象"]
    out = ["缺字段 %s" % k for k in REPORT_KEYS if k not in obj]
    out += ["多出不认识的字段 %s" % k for k in obj if k not in REPORT_KEYS]
    if out:
        return out
    out += _check_scalars(obj)
    trigger = obj.get("trigger")
    out += (_check_str_fields(trigger, ("source", "ref", "level"), "trigger.") if isinstance(trigger, Mapping)
            else ["trigger 要是对象"])
    out += _check_findings(obj.get("findings"))
    out += _check_list(obj, "needs_human") + _check_list(obj, "unchecked")
    out += _check_files(obj.get("files"))
    agent = obj.get("agent")
    if not isinstance(agent, Mapping) or not str(agent.get("image") or "").strip():
        out.append("agent.image 要写镜像名与标签")
    elif not isinstance(agent.get("model"), str):
        out.append("agent.model 要是字符串")
    return out


def dumps_report(obj: Mapping[str, Any]) -> bytes:
    """report.json 的落盘字节:UTF-8 无 BOM、两格缩进、LF 结尾。"""
    return (json.dumps(dict(obj), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
