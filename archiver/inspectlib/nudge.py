"""巡检停在半路时的自主续跑(v1.7.0):会话空闲、却还没收尾(工作目录里没有 status.json)。

**为什么要有。** 较弱的模型常在提交判断之前停下(读源码耗光步数、被权限拒绝后不再重试、只回一份「接下来怎么做」),
落盘守护进程原来只在看门狗超时后才兜底,中间这几分钟什么也不发生。现在:
  · 空闲后先续跑:以巡检智能体、沿用原来的模型,发一条续跑消息 —— 不是反问,是让它照提交块提交、收尾;
    消息里直接附上按台账预填好、在本地过了证据门的提交块(inspect.py submit),照抄就能交;
  · 最多续跑 MAX_NUDGES 次(按会话里已有的续跑消息数,守护进程重启也不会多发);剩余时间不足 MIN_LEFT_S
    (再走一轮来不及)时不续跑;
  · 续跑用完仍没收尾的,由调用方立刻按兜底落盘(status=failed、fallback=true、带已取到的事实),不再等到超时。
"""
from __future__ import annotations

import pathlib
import subprocess
from typing import Any, Dict, List, Mapping, Optional

MARK = "【巡检续跑】"
MAX_NUDGES = 2
MIN_LEFT_S = 45
SUBMIT_TIMEOUT_S = 60
AGENT = "inspector"
SUBMIT_SCRIPT = ("gaussdb-inspect", "scripts", "inspect.py")
TEXT = (MARK + "巡检还没收尾：工作目录里还没有巡检状态。不要读源码、不要先写文件，直接照抄执行下面的提交命令"
        "（判断 JSON 已按台账预填好，可按实测改写措辞，写在命令后的 <<'JSON' 输入块里）。第一次会返回同行复核清单（退出码 3），"
        "逐项自检后在同一条命令里加 --peer-reviewed 重交；通过后脚本自动收尾，再写正文，最后一行原样贴状态注释。")
NO_BLOCK = ("提交块这次没能预填：先跑 python3 \"$GSDB_SKILLS_DIR/gaussdb-inspect/scripts/inspect.py\" check，"
            "照它输出末尾的提交块执行。")


def _texts(message: Mapping[str, Any]) -> List[str]:
    return [str(p.get("text") or "") for p in message.get("parts") or [] if p.get("type") == "text"]


def count(messages: List[dict]) -> int:
    """会话里已经发过几次续跑(用户消息以 MARK 开头的条数)。"""
    return sum(1 for m in messages if (m.get("info") or {}).get("role") == "user"
               and any(t.startswith(MARK) for t in _texts(m)))


def model_of(messages: List[dict]) -> Optional[Dict[str, str]]:
    """沿用会话最后一条助手消息用的模型(续跑不换模型);取不到为 None(按智能体自己的配置)。"""
    for m in reversed(messages):
        info = m.get("info") or {}
        if info.get("role") == "assistant" and info.get("providerID") and info.get("modelID"):
            return {"providerID": str(info["providerID"]), "modelID": str(info["modelID"])}
    return None


def submit_block(skills_dir: str, workdir: pathlib.Path, env: Mapping[str, str],
                 timeout: int = SUBMIT_TIMEOUT_S) -> str:
    """inspect.py submit 给出的提交块;脚本不在、失败或超时为空串(续跑消息里改成指回 check)。"""
    script = pathlib.Path(skills_dir, *SUBMIT_SCRIPT)
    if not script.is_file():
        return ""
    try:
        done = subprocess.run(["python3", str(script), "submit", "--work", str(workdir)], capture_output=True,
                              timeout=timeout, env=dict(env), check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    text = done.stdout.decode("utf-8", "replace").strip()
    return text if done.returncode == 0 else ""


def body(block: str, model: Optional[Mapping[str, str]]) -> Dict[str, Any]:
    """prompt_async 的请求体:续跑说明 + 提交块,以巡检智能体发,沿用原模型。"""
    out: Dict[str, Any] = {"parts": [{"type": "text", "text": TEXT + "\n\n" + (block or NO_BLOCK)}], "agent": AGENT}
    if model:
        out["model"] = dict(model)
    return out


__all__ = ["MARK", "MAX_NUDGES", "MIN_LEFT_S", "body", "count", "model_of", "submit_block"]
