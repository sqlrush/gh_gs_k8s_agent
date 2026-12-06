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

import concurrent.futures
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HANDLE = re.compile(r"会话句柄：`([a-z0-9]{8,16})`")
SNAPSHOT_WINDOW = re.compile(r"建议窗口：`--begin ([0-9]+) --end ([0-9]+)`")
ROOT_SESSION = re.compile(r"\[(E\d+)\] 阻塞根会话 ([0-9]+)\(")


def commands(path: Path) -> list[str]:
    out = []
    lines = iter(path.read_text(encoding="utf-8").splitlines())
    for line in lines:
        line = line.strip()
        if line.startswith("# FANOUT:"):
            out.append(line[2:].strip())
        elif line.startswith("# EXPECT_EXIT "):
            out.append(line[2:])
        elif line and not line.startswith("#"):
            marker = re.search(r"<<'([A-Z_]+)'$", line)
            if marker:
                block = []
                for body in lines:
                    block.append(body)
                    if body == marker.group(1):
                        break
                else:
                    raise ValueError("标准解的输入缺少结束标记")
                line = "\n".join([line, *block])
            out.append(line)
    return out


def run(cmd: str) -> tuple[int, str]:
    try:
        res = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return 124, "标准解命令超时"
    return res.returncode, (res.stdout or "") + (res.stderr or "")


def bindings(output):
    # 只允许从本次成功工具输出取值，并限制可插入命令的字符。
    patterns = {
        "session": HANDLE,
        "ledger": r"台账文件：(/[-./0-9a-zA-Z_]+\.json)",
        "lock_eid": r"\[(E\d+)\] 阻塞根会话",
        "share_eid": r"\[(E\d+)\] 同次会话采样",
        "plan_eid": r"本次计划证据：\[(E\d+)\]",
    }
    found = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, output)
        if match:
            found[key] = match[1]
    root = ROOT_SESSION.search(output)
    if root:
        found["lock_eid"], found["root_session"] = root.groups()
    window = SNAPSHOT_WINDOW.search(output)
    if window:
        found["begin_snap"], found["end_snap"] = window.groups()
    return found


def run_commands(solve: Path, steps: list[dict]) -> list[str]:
    values = {}
    errors = []
    expected = 0
    for i, cmd in enumerate(commands(solve), 1):
        if cmd.startswith("EXPECT_EXIT "):
            expected = int(cmd.split()[1])
            continue
        missing_args = set(re.findall(r"\{(session|ledger|lock_eid|root_session|share_eid|plan_eid|begin_snap|end_snap)\}", cmd)) - values.keys()
        if missing_args:
            errors.append("前序实测未提供 " + "、".join(sorted(missing_args)))
            break
        for key, value in values.items():
            cmd = cmd.replace("{" + key + "}", shlex.quote(value))
        # 支持 `FANOUT: cmd1 ||| cmd2 [||| cmd3]` 在单步内真并发执行并记录为同一步多个 gsdb-worker task 调用
        if cmd.startswith("FANOUT:"):
            sub_cmds = [c.strip() for c in cmd[len("FANOUT:"):].split("|||") if c.strip()]
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(sub_cmds) or 1) as pool:
                outs = list(pool.map(run, sub_cmds))
            tcs, res_list = [], []
            for j, (sc, (rc, so)) in enumerate(zip(sub_cmds, outs), 1):
                if rc != 0:
                    errors.append("并行标准解返回码 %d" % rc)
                else:
                    values.update(bindings(so))
                cid = "oracle-%d-t%d" % (i, j)
                tcs.append({"tool_call_id": cid, "function_name": "task",
                            "arguments": {"subagent_type": "gsdb-worker", "description": "branch-%d" % j, "prompt": sc}})
                res_list.append({"source_call_id": cid, "content": so})
                print("[%d.%d FANOUT] %s → %d 字节" % (i, j, sc[:90], len(so.encode("utf-8"))))
            steps.append({"step_id": len(steps) + 1, "source": "agent", "timestamp": time.time(), "message": "",
                          "tool_calls": tcs, "observation": {"results": res_list}})
            continue
        rc, output = run(cmd)
        if rc != expected:
            errors.append("标准解第 %d 条返回 %d，预期 %d" % (i, rc, expected))
        if rc == 0:
            values.update(bindings(output))
        expected = 0
        call_id = "oracle-%d" % i
        steps.append({"step_id": len(steps) + 1, "source": "agent", "timestamp": time.time(), "message": "",
                      "tool_calls": [{"tool_call_id": call_id, "function_name": "bash", "arguments": {"command": cmd}}],
                      "observation": {"results": [{"source_call_id": call_id, "content": output}]}})
        print("[%d] %s → %d 字节" % (i, cmd[:120], len(output.encode("utf-8"))))
        if errors:
            break
    return errors


def main(argv: list[str]) -> int:
    solve, answer, instruction, out = (Path(a) for a in argv[1:5])
    t_start = time.time()
    steps = [{"step_id": 1, "source": "user", "timestamp": t_start,
              "message": instruction.read_text(encoding="utf-8").strip()}]
    errors = run_commands(solve, steps)
    outputs = "\n".join(r["content"] for st in steps for r in (st.get("observation") or {}).get("results", []))

    missing = []

    def fill(m: re.Match) -> str:
        found = re.search(m.group(1), outputs)
        if not found:
            print("标准回答里的 {{re:%s}} 在输出里没匹配到" % m.group(1), file=sys.stderr)
            missing.append(m.group(1))
            return ""
        return found.group(1)

    text = re.sub(r"\{\{re:(.+?)\}\}", fill, answer.read_text(encoding="utf-8").strip())
    if "{{" in text:
        errors.append("回答含有未解析的证据占位符")
    t_end = time.time()
    steps.append({"step_id": len(steps) + 1, "source": "agent", "timestamp": t_end, "message": text})
    traj = {"schema_version": "ATIF-v1.7", "session_id": "oracle", "elapsed_s": round(t_end - t_start, 2),
            "agent": {"name": "oracle", "version": "0", "model_name": "oracle"}, "steps": steps}
    if errors:
        print("；".join(errors), file=sys.stderr)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(traj, ensure_ascii=False, indent=1), encoding="utf-8")
    return 2 if missing or errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
