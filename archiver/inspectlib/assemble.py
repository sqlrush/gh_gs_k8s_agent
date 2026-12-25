"""一次巡检 → 要落盘的内容。读 opencode 的会话与消息、巡检编排的工作目录,组出 Archive(不碰 NAS)。

来源与取舍(设计 §2.3、§2.4):
  report.md     最后一条助手回复的最终正文,再附分界线、总结和状态注释，后两行与接口返回逐字相同;写文件不交给模型。
                取法(reply_of):
                  · 先去掉 opencode 上下文压缩留下的消息(is_compaction):用户侧的 compaction 标记、助手侧的压缩摘要
                    (「## 目标 …」,summary 为真、mode / agent 为 compaction)。回复之后上下文超限也会压缩,
                    压缩摘要排在最后,插件还会给它补上状态注释 —— 绝不能把它当正文;
                  · 剩下的消息里,最后一条完成的助手消息末行是状态注释就取它;不是(答完后又补了一句短话)而更早有一条
                    末行是状态注释的助手消息,取那条;都没有就取最后一条(由落盘守护进程判续跑 / 兜底)。
  状态          正文最后一行的 <!-- inspect-status {…} -->;没有时取工作目录的 status.json(只有约定的 8 个键;
                两者对不上时由插件 inspect-turn.js 确定性改正正文,这里不再比对)
  明细          工作目录的 state.json(巡检编排的过程状态):role、level、db、findings、needs_human 逐条 → report.json
  trigger.json  第一条用户消息就是触发方发来的原文:是 JSON 就原样保存;纯文本触发取巡检编排写的 trigger.json,
                都没有时包成 {"text": 原文}
  ledger/       工作目录 ledger/ 原样拷贝(只拷普通文件,不跟符号链接)
  文件夹名      状态注释里的 folder 合法且属于本会话时以它为准(接口返回里调用方看到的就是它),否则按
                naming.folder_path 现算 —— 两边用的是同一份 common/inspect/naming.py,正常情况下本来就一致
  兜底          会话出错、超时被中止、被调用方删掉时还没结束:调巡检编排的兜底命令
                python3 $GSDB_SKILLS_DIR/gaussdb-inspect/scripts/inspect.py fallback --work <工作目录>
                (它打印兜底正文和状态注释);命令不在或失败时写一段最小兜底正文,status=failed
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import subprocess
from typing import Any, Dict, List, Mapping, Optional, Tuple

from common.inspect import naming, status as schema
from . import brief

DEADLINE_DEFAULT_S = 300
DEADLINE_MAX_S = 600
FALLBACK_TIMEOUT_S = 60
FALLBACK_SCRIPT = ("gaussdb-inspect", "scripts", "inspect.py")
STATUS_FILE = "status.json"         # 约定的 8 个键,与正文末行的状态注释同内容
STATE_FILE = "state.json"           # 巡检编排的过程状态;report.json 的明细从这里取
NOT_DONE = ("tool-calls", "unknown")
COMPACTION = "compaction"

# 会话的四种状态
EMPTY, RUNNING, DONE, ERROR = "empty", "running", "done", "error"


@dataclasses.dataclass(frozen=True)
class Reply:
    state: str
    text: str = ""
    finished_ms: int = 0
    model: str = ""


@dataclasses.dataclass(frozen=True)
class Archive:
    folder: str                       # <日期>/<子文件夹名>
    files: Mapping[str, bytes]        # report.md / report.json / trigger.json
    ledger: Optional[pathlib.Path]    # 工作目录的 ledger/(没有就 None,落盘时建空目录)
    report: Mapping[str, Any]

    @property
    def name(self) -> str:
        return self.folder.split("/", 1)[1]


def _texts(message: Mapping[str, Any]) -> List[str]:
    return [str(p.get("text") or "") for p in message.get("parts") or []
            if isinstance(p, dict) and p.get("type") == "text" and not p.get("synthetic") and not p.get("ignored")]


def is_compaction(message: Mapping[str, Any]) -> bool:
    """opencode 上下文压缩留下的消息:助手侧的摘要(info.summary 为真,或 mode / agent 是 compaction),
    用户侧只有 compaction 标记的那条。"""
    info = message.get("info") or {}
    if info.get("role") == "assistant":
        return info.get("summary") is True or COMPACTION in (info.get("mode"), info.get("agent"))
    parts = [p for p in message.get("parts") or [] if isinstance(p, dict)]
    return bool(parts) and all(p.get("type") == COMPACTION for p in parts)


def _body(message: Mapping[str, Any]) -> str:
    return "\n\n".join(t for t in _texts(message) if t)


def _completed_assistant(message: Mapping[str, Any]) -> bool:
    info = message.get("info") or {}
    return info.get("role") == "assistant" and bool((info.get("time") or {}).get("completed"))


def _with_status(message: Mapping[str, Any]) -> bool:
    # 状态注释在 text-end 时就可能补齐，随后 finish-step 才报告输出截断。
    info = message.get("info") or {}
    return (_completed_assistant(message) and info.get("finish") != "length"
            and naming.split_status_comment(_body(message))[1] is not None)


def final_message(messages: List[dict]) -> Mapping[str, Any]:
    """压缩消息去掉之后,作正文的那条:最后一条末行是状态注释就是它;否则更早一条末行是状态注释的助手消息;
    都没有就是最后一条。"""
    last = messages[-1]
    if _with_status(last):
        return last
    return next((m for m in reversed(messages) if _with_status(m)), last)


def reply_of(messages: List[dict], busy: bool) -> Reply:
    """会话现在的状态与最终正文。忙着、或最后一条还是用户消息(刚发出去),都算还在跑。
    压缩留下的消息不算回复(is_compaction);最后一条不是收尾正文时取更早那条收尾正文(final_message)。"""
    messages = [m for m in messages if not is_compaction(m)]
    if not messages:
        return Reply(EMPTY)
    info = messages[-1].get("info") or {}
    if busy or info.get("role") != "assistant" or not (info.get("time") or {}).get("completed"):
        return Reply(RUNNING)
    chosen = final_message(messages)
    info = chosen.get("info") or {}
    text = _body(chosen)
    model = "/".join(x for x in (info.get("providerID"), info.get("modelID")) if x)
    finished = int((info.get("time") or {}).get("completed") or 0)
    if info.get("error") or info.get("finish") == "length" or not text.strip():
        return Reply(ERROR, text, finished, model)
    return Reply(DONE, text, finished, model)


def first_user_text(messages: List[dict]) -> str:
    for message in messages:
        if (message.get("info") or {}).get("role") == "user":
            return "\n".join(_texts(message))
    return ""


def _read_json(path: pathlib.Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def trigger_of(raw_text: str, workdir: pathlib.Path) -> Tuple[bytes, Dict[str, Any]]:
    """→ (trigger.json 的字节, 解析出的对象)。原文是 JSON 对象就原样保存。"""
    try:
        obj = json.loads(raw_text)
    except ValueError:
        obj = None
    if isinstance(obj, str):
        # 发题链路多编码了一层(整段是 JSON 字符串字面量):拆开里面那层,是 JSON 对象就按它存,ref 照常回填
        try:
            inner = json.loads(obj)
        except ValueError:
            inner = None
        if isinstance(inner, dict):
            return obj.strip().encode("utf-8"), inner
    if isinstance(obj, dict):
        return raw_text.encode("utf-8"), obj
    saved = workdir / "trigger.json"
    if saved.is_file():
        data = saved.read_bytes()
        parsed = _read_json(saved)
        return data, parsed if isinstance(parsed, dict) else {}
    return (json.dumps({"text": raw_text}, ensure_ascii=False) + "\n").encode("utf-8"), {}


def deadline_s(trigger: Mapping[str, Any]) -> int:
    """触发输入的 deadline_s:默认 300,最长 600;写错或不写都按默认。"""
    value = trigger.get("deadline_s")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return DEADLINE_DEFAULT_S
    return int(min(value, DEADLINE_MAX_S))


def own_folder(folder: Any, created_ms: int, session_id: str) -> bool:
    """状态注释里的 folder 是不是本会话的:日期对、以「巡检_」开头、以本会话的时刻与会话号结尾、字符与长度合规。"""
    if not isinstance(folder, str) or folder.count("/") != 1:
        return False
    day, name = folder.split("/")
    tail = "_%s_%s" % (naming.local_time(created_ms).strftime("%H%M%S"), naming.sanitize(session_id)[-naming.SESSION_TAIL:])
    return (day == naming.date_dir(created_ms) and name.startswith(naming.PREFIX + "_") and name.endswith(tail)
            and naming.sanitize(name[len(naming.PREFIX):]) == name[len(naming.PREFIX):]
            and len(name) <= naming.NAME_MAX and len(name.encode("utf-8")) <= naming.NAME_MAX_BYTES)


def minimal_fallback(folder: str, reason: str, elapsed_s: int) -> str:
    """兜底命令不在或失败时的最小兜底正文:说清没有结论、输入在哪、该怎么办。"""
    status = {"folder": folder, "status": "failed", "top_severity": "none", "alert_verdict": "n/a", "needs_human": 1,
              "unchecked": ["本次巡检未完成,全部检查项"], "elapsed_s": elapsed_s, "fallback": True}
    return ("# 巡检未完成\n\n本次巡检没有正常结束(%s),也没能生成兜底结论。触发输入已原样保存在同一文件夹的 "
            "trigger.json,已取到的证据在 ledger/。\n\n## 待人工确认\n\n请人工复核该实例,或重新触发一次巡检。\n%s\n"
            % (reason, naming.render_status_comment(status)))


def run_fallback(skills_dir: str, workdir: pathlib.Path, env: Mapping[str, str],
                 timeout: int = FALLBACK_TIMEOUT_S) -> Tuple[str, str]:
    """调巡检编排的兜底命令 → (正文, 失败原因)。成功时失败原因为空。"""
    script = pathlib.Path(skills_dir, *FALLBACK_SCRIPT)
    if not script.is_file():
        return "", "兜底命令不存在(%s)" % script
    try:
        done = subprocess.run(["python3", str(script), "fallback", "--work", str(workdir)], capture_output=True,
                              timeout=timeout, env=dict(env), check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return "", "兜底命令没跑成:%s" % exc
    text = done.stdout.decode("utf-8", "replace")
    if done.returncode != 0 or not text.strip():
        return "", "兜底命令退出码 %d" % done.returncode
    return text, ""


def _ledger_files(ledger: Optional[pathlib.Path]) -> int:
    if ledger is None or not ledger.is_dir():
        return 0
    return sum(1 for p in ledger.rglob("*") if p.is_file() and not p.is_symlink())


def compose(*, session: Mapping[str, Any], messages: List[dict], body: str, workdir: pathlib.Path,
            finished_ms: int, image: str, model: str, fallback: bool) -> Archive:
    """会话 + 正文 + 工作目录 → Archive。保留详细正文，重新组装报告尾部。"""
    sid, created = str(session["id"]), int((session.get("time") or {}).get("created") or 0)
    trigger_bytes, trigger = trigger_of(first_user_text(messages), workdir)
    saved = _read_json(workdir / STATUS_FILE)
    details = _read_json(workdir / STATE_FILE)
    details = details if isinstance(details, dict) else {}
    detail, comment = naming.split_status_comment(body)
    # 中止时兜底命令的新结果优先，旧的正常状态不能覆盖本次失败。
    status = comment if fallback or not (workdir / STATUS_FILE).exists() else saved
    status = status if isinstance(status, dict) else {}
    instance = trigger.get("instance") or details.get("instance") or ""
    folder = status.get("folder")
    if not own_folder(folder, created, sid):
        folder = naming.folder_path(str(instance), str(session.get("title") or ""), created, sid)
    ledger = workdir / "ledger"
    try:
        status = dict(status, folder=folder)
        if fallback:
            status["fallback"] = True
        # 早期拒绝受理的回包用空串表示没有级别，保留拒绝原因并按现行协议输出。
        if status.get("status") == "rejected" and status.get("top_severity") == "":
            status["top_severity"] = "none"
        value = schema.InspectStatus.from_dict(status)
        if (not detail.strip() or set(status) != set(schema.KEYS) or
                not isinstance(status["unchecked"], list) or not isinstance(status["fallback"], bool) or
                not all(isinstance(x, str) for x in status["unchecked"]) or
                any(type(status[k]) is not int or status[k] < 0 for k in ("elapsed_s", "needs_human"))):
            raise ValueError("无有效正文或状态")
        status = value.to_dict()
    except (ValueError, TypeError, OverflowError):
        failure, status = naming.split_status_comment(minimal_fallback(
            folder, "收尾状态缺失或格式错误", max(0, (finished_ms - created) // 1000)))
        detail = (detail.rstrip() + "\n\n" + failure).lstrip()
        fallback = True
    report_md = brief.render(detail, status, details).encode("utf-8")
    files = {"report.md": naming.file_digest(report_md), "trigger.json": naming.file_digest(trigger_bytes),
             "ledger/": _ledger_files(ledger)}
    report = naming.build_report(folder=folder, session_id=sid, session_title=str(session.get("title") or ""),
                                 trigger=dict(trigger, instance=instance), status=status, started_ms=created,
                                 finished_ms=finished_ms or created, files=files, image=image, model=model,
                                 details=details, fallback=fallback)
    problems = naming.validate_report(report)
    if problems:
        raise ValueError("report.json 没通过校验:%s" % ";".join(problems))
    return Archive(folder=folder, report=report, ledger=ledger if ledger.is_dir() else None,
                   files={"report.md": report_md, "trigger.json": trigger_bytes,
                          "report.json": naming.dumps_report(report)})


def fallback_body(*, session: Mapping[str, Any], messages: List[dict], workdir: pathlib.Path, reason: str,
                  skills_dir: str, now_ms: int, env: Mapping[str, str]) -> Tuple[str, str]:
    """兜底正文 → (正文, 说明)。先调巡检编排的兜底命令,不行再写最小兜底正文。"""
    sid, created = str(session["id"]), int((session.get("time") or {}).get("created") or 0)
    run_env = dict(env, INSPECT_SESSION_ID=sid, INSPECT_SESSION_TITLE=str(session.get("title") or ""),
                   INSPECT_SESSION_CREATED_MS=str(created), INSPECT_FALLBACK_REASON=reason)
    text, why = run_fallback(skills_dir, workdir, run_env)
    if text:
        return text, "兜底命令"
    _bytes, trigger = trigger_of(first_user_text(messages), workdir)
    folder = naming.folder_path(str(trigger.get("instance") or ""), str(session.get("title") or ""), created, sid)
    elapsed = max(0, int(round((now_ms - created) / 1000)))
    return minimal_fallback(folder, reason, elapsed), "最小兜底正文(%s)" % why


def workdir_of(root: str, session_id: str) -> pathlib.Path:
    """巡检编排的工作目录 $INSPECT_WORK/<会话 ID>/;会话 ID 只取文件名安全的部分,防止拼出别处的路径。"""
    safe = "".join(ch for ch in str(session_id) if ch.isalnum() or ch in "_-")
    return pathlib.Path(root) / (safe or "_")
