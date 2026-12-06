"""从 ATIF 的根会话中分别提取用户可见消息和最后一轮的可评分答复。"""
import re


# 早期 OpenCode 把自动压缩摘要写成普通助手消息。保留对其已知控制格式的识别。
COMPACTION_SUMMARY = re.compile(r"^\s*## (Objective|Goal|目标)\b|## (Important Details|Accomplished|Relevant files|重要细节|工作状态|相关文件)", re.M)
_UNFINISHED = {"tool_calls", "tool_use", "function_call", "length", "max_tokens", "error",
               "timeout", "timed_out", "cancelled", "canceled", "aborted", "interrupted", "failed"}


def _root_steps(traj):
    traj = traj or {}
    session = traj.get("session_id")
    for step in traj.get("steps", []):
        extra = step.get("extra") or {}
        owner = step.get("session_id") or extra.get("session_id")
        if step.get("is_copied_context") or (session and owner and owner != session):
            continue
        yield step


def _text(step):
    content = step.get("message")
    if isinstance(content, list):
        content = "\n".join(p["text"] for p in content if isinstance(p, dict) and p.get("type") == "text"
                            and isinstance(p.get("text"), str) and p["text"].strip())
    if not isinstance(content, str):
        return ""
    extra = step.get("extra") or {}
    if extra.get("is_compaction") or extra.get("type") == "compaction" or COMPACTION_SUMMARY.search(content):
        return ""
    return content.strip()


def visible_messages(traj):
    """覆盖根助手给用户看见的正文，供整个会话的泄露检查使用。"""
    return [text for step in _root_steps(traj) if step.get("source") == "agent" and (text := _text(step))]


def _unfinished(record):
    for data in (record, record.get("extra") or {}):
        for key in ("finish_reason", "stop_reason", "termination_reason", "status"):
            if str(data.get(key) or "").lower() in _UNFINISHED:
                return True
    return False


def final_answer(traj):
    """保留最后一个用户轮中、最后一次根工具调用之后交付的各段正文。"""
    messages = []
    if _unfinished(traj or {}):
        return ""
    for step in _root_steps(traj):
        source = step.get("source")
        result = (step.get("observation") or {}).get("results")
        if source == "user" or step.get("tool_calls") or result or (source == "agent" and _unfinished(step)):
            messages.clear()
        elif source == "agent" and (text := _text(step)):
            messages.append(text)
    return "\n\n".join(messages)
