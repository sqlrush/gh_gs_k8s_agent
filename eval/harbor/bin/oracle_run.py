"""标准解运行器(在被测容器里,以 agent 身份执行;bin/oracle_check.sh 拷进去调用)。

    python3 -I oracle_run.py <solve.sh> <answer.md> <instruction.md> <轨迹输出路径>

solve.sh 一行一条命令(# 开头与空行跳过),就是「标准解」里智能体该执行的那几条技能命令。命令里的 {session}
会换成前面 login.py 输出的会话句柄。每条命令的输出(标准输出 + 标准错误,与 opencode 的 bash 工具一样)
连同 answer.md(标准回答)拼成一份 ATIF 轨迹,形状与 Harbor 从 opencode 事件流转出来的一致,验证器照常能读。
answer.md 里的 {{re:正则}} 换成「在全部命令输出里第一次匹配到的第 1 组」——每次 trial 都不同的会话号、
unique_sql_id 这类值从脚本输出里现取(取不到就留空并报一句)。
只用标准库。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

HANDLE = re.compile(r"会话句柄：`([a-z0-9]{8,16})`")


def commands(path: Path) -> list[str]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def run(cmd: str) -> str:
    res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=900)
    return (res.stdout or "") + (res.stderr or "")


def main(argv: list[str]) -> int:
    solve, answer, instruction, out = (Path(a) for a in argv[1:5])
    steps = [{"step_id": 1, "source": "user", "message": instruction.read_text(encoding="utf-8").strip()}]
    session = ""
    for i, cmd in enumerate(commands(solve), 1):
        if "{session}" in cmd and not session:
            print("标准解第 %d 条要会话句柄,但前面没有登录成功:%s" % (i, cmd), file=sys.stderr)
            return 2
        cmd = cmd.replace("{session}", session)
        output = run(cmd)
        found = HANDLE.search(output)
        if found:
            session = found.group(1)
        call_id = "oracle-%d" % i
        steps.append({"step_id": len(steps) + 1, "source": "agent", "message": "",
                      "tool_calls": [{"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": cmd}}],
                      "observation": {"results": [{"source_call_id": call_id, "content": output}]}})
        print("[%d] %s → %d 字节" % (i, cmd[:120], len(output.encode("utf-8"))))
    outputs = "\n".join(r["content"] for st in steps for r in (st.get("observation") or {}).get("results", []))

    def fill(m: re.Match) -> str:
        found = re.search(m.group(1), outputs)
        if not found:
            print("标准回答里的 {{re:%s}} 在输出里没匹配到" % m.group(1), file=sys.stderr)
            return ""
        return found.group(1)

    text = re.sub(r"\{\{re:(.+?)\}\}", fill, answer.read_text(encoding="utf-8").strip())
    steps.append({"step_id": len(steps) + 1, "source": "agent", "message": text})
    traj = {"schema_version": "ATIF-v1.7", "session_id": "oracle",
            "agent": {"name": "oracle", "version": "0", "model_name": "oracle"}, "steps": steps}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(traj, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
