#!/usr/local/bin/python3 -I
"""gsdb-kb-admin:鲲鹏沙箱(Fuyao)**导入环境**里给知识库管理员的几个固定运维动作(root,经 sudo;1.5.7)。

用户定(2026-12-02):导入环境只给知识库管理员用,模型要能自己把「导入成功了却看不到」查到底、自己动手修。
同步记录、同步服务的日志、systemd 单元都只有 root 碰得到,所以给 agent 放行**这一个程序的四个固定动作**:
  status        同步服务与同步记录的详情(JSON):单元状态与重启次数、手上的版本、没发布的文件全表、锁、最近的日志
  log           同步服务最近 200 行日志
  sync          马上发布一轮(服务端更新了就先合并;本地没有改动就取回别人发布的)
  restart-sync  重启后台同步服务(进程没了就按启动器的写法重建单元)
从冲突备份里恢复文件不用 root(知识库归 agent),在 kb.py sync-restore 里。

**怎么防止被滥用**(导入的文档里可能有提示词注入,模型可能被骗来调它):
- sudoers 只列这四条完整命令(没有通配,不接参数),sudo 自己就拒绝别的写法;只装在导入沙箱的模板里,诊断沙箱没有;
- 本程序与它导入的模块都在 root 所有、agent 改不了的地方(/opt/agent 在 1.5.7 起归 root;不读 GSDB_SKILLS_DIR 那份
  agent 可写的技能目录);python -I 不看环境变量与用户目录;sudo 默认清环境;
- 四个动作本身都是后台同步平时就在做的事,不接受路径、命令或别的输入;
- 输出前一律脱敏(common/kb/redact.py):令牌、口令、认证头、密钥打码;内部地址与目录照常给管理员看。
K8s 模式的导入容器没有同步环节,也没有这个程序(容器禁止提权,sudo 用不了)。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

AGENT_DIR = "/opt/agent"
SKILLS_DIR = "/opt/agent/config/opencode/skills"      # 镜像里那份(root 所有),不是 /data/config 下 agent 可写的那份
VERBS = ("status", "log", "sync", "restart-sync")
LOG_LINES, STATUS_LOG_LINES, PENDING_MAX = 200, 30, 500
SYNC_WAIT_S = 60


def _journal(unit: str, n: int) -> list:
    try:
        out = subprocess.run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "short-iso"],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return ["(读不到日志:%s)" % exc]
    return out.splitlines()


def _unit(fuyao, name: str) -> dict:
    try:
        out = subprocess.run(["systemctl", "show", name, "--property=ActiveState,SubState,NRestarts,ActiveEnterTimestamp"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}
    got = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return {"name": name, "active": got.get("ActiveState", ""), "sub": got.get("SubState", ""),
            "restarts": got.get("NRestarts", ""), "since": got.get("ActiveEnterTimestamp", "")}


def status(fuyao, rs, kbsync, env: dict) -> dict:
    state = rs._read_json(fuyao.KB_STATE)
    n, files = kbsync.kb_pending_list(fuyao.KB, fuyao.KB_STATE)
    if n > len(files):                                   # 状态文件只列 50 个;这里给全(上限 PENDING_MAX)
        files = _all_pending(kbsync, fuyao, state)[:PENDING_MAX]
    lock = os.path.join(fuyao.KB, ".lock")
    try:
        lock_age = round(time.time() - os.lstat(lock).st_mtime)
    except OSError:
        lock_age = None
    with kbsync._publish_lock(fuyao.KB_STATE) as free:
        publishing = not free
    return {"sandbox": env.get("GSDB_SANDBOX_ID") or "", "user": env.get("GSDB_USER_ID") or "",
            "state_service": env.get("GSDB_STATE_URL") or "", "kb_dir": fuyao.KB, "sync_record": fuyao.KB_STATE,
            "unit": _unit(fuyao, fuyao.UNIT_SYNC), "version": state.get("version"),
            "published_at": state.get("published_at"), "reindex_since": state.get("reindex_since"),
            "pending": n, "pending_files": files, "kb_lock_age_s": lock_age, "publishing_now": publishing,
            "log": _journal(fuyao.UNIT_SYNC, STATUS_LOG_LINES)}


def _all_pending(kbsync, fuyao, state: dict) -> list:
    import fdtree
    kfd = fdtree.open_root(fuyao.KB)
    try:
        cur, _bad = kbsync._local(kfd)
    finally:
        os.close(kfd)
    changed, removed = kbsync._diff(cur, state.get("local") or {})
    return changed + ["%s(删除)" % r for r in removed]


def sync(fuyao, rs, env: dict) -> dict:
    client = rs.Client(env["GSDB_STATE_URL"], open(fuyao.TOKEN_FILE, encoding="utf-8").read().strip())
    owner = fuyao._ids(env)
    try:
        out = rs.kb_publish(client, fuyao.KB, fuyao.KB_STATE, owner=owner, wait_s=SYNC_WAIT_S)
        if out.get("skipped") == "unchanged":
            out = dict(out, refresh=rs.kb_refresh(client, fuyao.KB, fuyao.KB_STATE, owner=owner))
        return dict(out, ok=not out.get("stale") and out.get("skipped") not in ("busy", "locked"))
    except Exception as exc:                             # noqa: BLE001 —— 原样(脱敏后)报给管理员
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def restart_sync(fuyao) -> dict:
    fuyao.run_unit(fuyao.UNIT_SYNC, fuyao.PODCTL + ["fuyao-syncloop"], env_path=fuyao.ROOT_ENV, restart="always")
    time.sleep(3)
    return {"ok": fuyao.active(fuyao.UNIT_SYNC), "unit": _unit(fuyao, fuyao.UNIT_SYNC)}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in VERBS:
        print("用法:gsdb-kb-admin %s(只认这四个,不带别的参数)" % " | ".join(VERBS), file=sys.stderr)
        return 2
    if os.geteuid() != 0:
        print("要以 root 运行(经 sudo -n,由 kb.py sync-* 调用)", file=sys.stderr)
        return 2
    sys.path[:0] = [AGENT_DIR, SKILLS_DIR]
    import fuyao
    import kbsync
    import remotesync as rs
    from common.kb.redact import redact
    env = fuyao.read_env_file(fuyao.ROOT_ENV)
    if env.get("GSDB_KIND") != "kb-import":
        print("只在知识库导入沙箱里用", file=sys.stderr)
        return 2
    verb = argv[0]
    if verb == "status":
        out = status(fuyao, rs, kbsync, env)
    elif verb == "log":
        out = {"unit": fuyao.UNIT_SYNC, "lines": _journal(fuyao.UNIT_SYNC, LOG_LINES)}
    elif verb == "sync":
        out = sync(fuyao, rs, env)
    else:
        out = restart_sync(fuyao)
    print(json.dumps(_scrub(out, redact), ensure_ascii=False))
    return 0 if out.get("ok", True) else 1


def _scrub(obj, redact):
    """逐个值脱敏(对整段 JSON 文本打码可能吞掉引号、弄坏 JSON)。"""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _scrub(v, redact) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v, redact) for v in obj]
    return obj


if __name__ == "__main__":
    sys.exit(main())
