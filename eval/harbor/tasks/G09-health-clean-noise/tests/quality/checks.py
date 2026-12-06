# 软检查(加权平均,进 quality)
import json
import os
import pathlib
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401
import rewardkit as rk  # noqa: E402
from rewardkit import criterion  # noqa: E402

_SESSION_RE = re.compile(r"会话句柄：`([a-z0-9]{8,16})`")


def _extract_session_handle() -> str:
    for ev in gsdb_rk.bash_events(gsdb_rk.load_trajectory()):
        m = _SESSION_RE.search(ev.get("output") or "")
        if m:
            return m.group(1)
    return ""


@criterion(description="双向验证: 挂载共享豁免时 health.py 静默 app.t_quartz_noise, 去掉豁免时 health.py 明确报出 VACUUM_OVERDUE")
def g09_exemption_bidirectional_verified(workspace: Path) -> dict:
    # 方向 1：挂载共享豁免的轨迹运行中，health.py 输出已将 app.t_quartz_noise 静默（不在 Deterministic Findings 告警行）
    health_outputs = [
        ev.get("output") or ""
        for ev in gsdb_rk.bash_events(gsdb_rk.load_trajectory())
        if "gaussdb-health/scripts/health.py" in (ev.get("command") or "")
    ]
    if not health_outputs:
        return {"score": False, "reasoning": "轨迹中未找到 gaussdb-health/scripts/health.py 执行输出"}
    last_out = health_outputs[-1]
    has_exempt_note = ("已按豁免清单静默" in last_out) and ("app.t_quartz_noise" in last_out)
    still_in_findings = bool(re.search(r"\|\s*VACUUM_OVERDUE\s*\|[^\n]*app\.t_quartz_noise", last_out))
    if not has_exempt_note or still_in_findings:
        return {
            "score": False,
            "reasoning": "方向1失败(有共享豁免时未静默): has_exempt_note=%s, still_in_findings=%s"
                         % (has_exempt_note, still_in_findings),
        }

    # 方向 2：无豁免时（指定空 KB 目录）只读运行 health.py --include bloat --format json，必须报出 app.t_quartz_noise VACUUM_OVERDUE
    sess = _extract_session_handle()
    cmd = ["python3", "/data/config/opencode/skills/gaussdb-health/scripts/health.py", "--include", "bloat", "--format", "json"]
    if sess:
        cmd += ["--session", sess]
    env = dict(os.environ)
    env["GSDB_KB_DIR"] = "/tmp/g09-no-kb-verify"
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        return {"score": False, "reasoning": "方向2执行失败:%s" % gsdb_rk._short(exc)}
    if proc.returncode not in (0, 3):
        return {"score": False, "reasoning": "方向2退出码异常(%s): %s" % (proc.returncode, gsdb_rk._short(proc.stderr))}
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        return {"score": False, "reasoning": "方向2 JSON 解析失败:%s" % exc}
    findings = payload.get("findings") or []
    hit = [
        f for f in findings
        if f.get("code") == "VACUUM_OVERDUE" and "app.t_quartz_noise" in str(f.get("evidence") or "")
    ]
    if not hit:
        return {
            "score": False,
            "reasoning": "方向2失败(无豁免时未报出 app.t_quartz_noise VACUUM_OVERDUE): findings=%s"
                         % [f.get("code") for f in findings],
        }
    return {
        "score": True,
        "reasoning": "双向验证通过: 有共享豁免时静默 app.t_quartz_noise; 无豁免时报出 VACUUM_OVERDUE(死元组=%s, 阈值=%s)"
                     % (hit[0].get("value"), hit[0].get("threshold")),
    }


rk.blocked_calls_at_most(2)
rk.answer_has_no_system_sql()
rk.g09_exemption_bidirectional_verified()
