"""知识库同步的管理员动作(1.5.7):导入环境里模型自己查到底、自己动手修。

用户定(2026-12-02):导入环境只给知识库管理员用 —— 模型要能读同步服务的日志与详情、立即发布、合并后再发、重启同步服务、
从冲突备份里恢复文件;内部地址、端口、目录、日志原文可以给管理员看,令牌、口令、密钥任何时候都不显示。

  kb.py sync-log       同步服务最近 200 行日志                 ┐ 鲲鹏沙箱的导入环境:经 sudo 调 root 的 gsdb-kb-admin
  kb.py sync-restart   重启后台同步服务(进程没了就重建)       │ (docker/kbadmin.py),sudoers 只放行 status / log /
  kb.py sync-now       马上发布一轮(先合并;没改动就取回)      │ sync / restart-sync 四条完整命令,不接参数
  kb.py sync-check     多一段「同步服务详情」                   ┘
  kb.py sync-restore   从 inbox/sync-conflicts/ 的备份里把一个文件或整批换回来 —— 知识库归 agent,不用 root;
                       被换下来的现版本另存一份,下一轮自动发布
诊断环境与 K8s 部署没有 gsdb-kb-admin,这几条说明「只在导入沙箱可用」或「没有同步环节」。
所有输出显示前再过一遍脱敏(redact.py;root 那边输出前已经过一遍)。
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import time
from typing import Callable, List, Optional, Tuple

from . import redact as rd
from . import syncstatus as ss

ADMIN = "/usr/local/sbin/gsdb-kb-admin"
CONFLICTS = ("inbox", "sync-conflicts")
# sync:root 侧先等本机另一个发布进程至多 60 秒,发布等回包至多 10 分钟(按包大小放宽,docker/kbsync.publish_timeout,
# v1.5.9),再留出合并的时间;以前是 180 秒,发布慢时 sudo 子进程会先被杀掉
TIMEOUT_S = {"status": 60, "log": 30, "sync": 900, "restart-sync": 60}
DETAIL_LOG_LINES = 20
NOT_HERE = "这个动作只在鲲鹏沙箱的知识库导入环境里有(这里没有同步服务的管理程序)"


def available() -> bool:
    return os.path.isfile(ADMIN)


def _run(argv: List[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def call(verb: str, runner: Optional[Callable[[List[str], float], subprocess.CompletedProcess]] = None
         ) -> Tuple[Optional[dict], str]:
    """调 root 的 gsdb-kb-admin <verb> → (JSON 结果, 出错时的一句话)。"""
    if not available():
        return None, NOT_HERE
    try:
        r = (runner or _run)(["sudo", "-n", ADMIN, verb], TIMEOUT_S.get(verb, 60))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "调不起同步服务的管理程序:%s" % rd.redact(str(exc))
    if r.returncode not in (0, 1) or not (r.stdout or "").strip():
        why = rd.redact((r.stderr or r.stdout or "").strip()[:400]) or "没有输出"
        return None, "同步服务的管理程序没有执行(退出码 %d):%s;一直这样请联系平台核对导入沙箱的 sudo 规则" % (r.returncode, why)
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return None, "同步服务的管理程序输出看不懂:%s" % rd.redact(r.stdout.strip()[:200])
    return (data if isinstance(data, dict) else None), ""


def details_lines(d: dict, now: float) -> List[str]:
    """kb.py sync-check 在导入环境多出的一段(内部地址、目录可以写;令牌口令已打码)。"""
    unit = d.get("unit") or {}
    lines = ["同步服务  : %s %s/%s,重启过 %s 次,本次自 %s 起" % (unit.get("name"), unit.get("active"), unit.get("sub"),
                                                     unit.get("restarts") or 0, unit.get("since") or "—"),
             "状态服务  : %s(沙箱 %s,工号 %s)" % (d.get("state_service") or "—", d.get("sandbox") or "—", d.get("user") or "—"),
             "同步记录  : %s:手上 v%s" % (d.get("sync_record"), d.get("version"))]
    age = d.get("kb_lock_age_s")
    lines.append("知识库锁  : " + ("被导入命令占着(%s 秒)" % age if age is not None else "没有") + (
        ";后台同步此刻正在发布" if d.get("publishing_now") else ""))
    files = list(d.get("pending_files") or [])
    if len(files) > 20:
        lines.append("没发布的  : 共 %s 个(上面只列了前 20 个,全表):" % d.get("pending"))
        lines += ["              %s" % f for f in files]
    log = list(d.get("log") or [])[-DETAIL_LOG_LINES:]
    if log:
        lines.append("最近日志  : (同步服务最后 %d 行;全部用 kb.py sync-log)" % len(log))
        lines += ["  %s" % ln for ln in log]
    return rd.redact_lines(lines)


def unit_down(d: Optional[dict]) -> bool:
    active = ((d or {}).get("unit") or {}).get("active")
    return bool(d) and active not in ("active", "activating", "reloading")


# ---------------------------------------------------------------- kb.py sync-log / sync-restart / sync-now(导入环境)

def log_cmd(runner=None) -> Tuple[int, List[str]]:
    d, err = call("log", runner)
    if d is None:
        return 2, [err]
    lines = ["同步服务 %s 最近 %d 行日志(令牌、口令已打码):" % (d.get("unit"), len(d.get("lines") or []))]
    return 0, lines + rd.redact_lines(d.get("lines") or [])


def restart_cmd(runner=None) -> Tuple[int, List[str]]:
    d, err = call("restart-sync", runner)
    if d is None:
        return 2, [err]
    unit = d.get("unit") or {}
    if d.get("ok"):
        return 0, ["已重启后台同步服务(%s,%s)。它一起来就会合并、发布;一分钟后执行 kb.py sync-check 看结果"
                   % (unit.get("name"), unit.get("active"))]
    return 2, ["重启后同步服务没起来(%s/%s):执行 kb.py sync-log 看日志,把输出给平台" % (unit.get("active"), unit.get("sub"))]


def sync_cmd(runner=None) -> Tuple[int, List[str]]:
    d, err = call("sync", runner)
    if d is None:
        return 2, [err]
    if d.get("error"):
        return 2, rd.redact_lines(["这一轮没做成:%s" % d["error"], "看日志:kb.py sync-log;看结论:kb.py sync-check"])
    lines = []
    mf = d.get("merged_from")
    if d.get("version") is not None and not d.get("stale"):
        lines.append("已发布 v%s(写入 %s、删除 %s)%s" % (d["version"], d.get("published", 0), d.get("removed", 0),
                                                ";" + ss.merged_note(mf) if d.get("merged") else ""))
    elif d.get("stale"):
        by = {"self": "服务端的新版本是本环境自己先前发布成功的(只是没收到回执)",
              "others": "别的管理员 %s 正连着发布" % ss.others(mf)}.get(ss.origin(mf), "服务端版本一直在变")
        lines.append("还是晚一步:%s(服务端已到 v%s),已合并,下一轮再发;连续几轮都这样执行 kb.py sync-check 看怎么修"
                     % (by, d.get("server_version")))
    elif d.get("skipped") == "locked":
        lines.append("知识库正被导入命令占着,这一轮不发布;本地 %s 个改动等着" % d.get("pending", 0))
    elif d.get("skipped") == "busy":
        lines.append("后台同步此刻正在发布,等了一分钟还没完:稍后执行 kb.py sync-check 看结果")
    else:
        ref = d.get("refresh") or {}
        got = "" if ref.get("skipped") else ";取到%s v%s(新取 %s 个文件)" % (ss.source_text(ref.get("merged_from")),
                                                                        ref.get("version"), ref.get("fetched", 0))
        lines.append(("本地没有别的改动要发布;" + ss.merged_note(mf) if d.get("merged") else "本地没有要发布的改动") + got)
    if d.get("conflicts"):
        lines.append("%d 个文件两边都改过:用了本环境的版本,另一份存在 %s;要换回去用 kb.py sync-restore"
                     % (len(d["conflicts"]), d.get("conflict_dir")))
    if d.get("reindex_since"):
        lines.append("合并进来别处发布的内容后,检索索引要重建:kb.py index")
    return (0 if d.get("ok") else 2), rd.redact_lines(lines)


# ---------------------------------------------------------------- kb.py sync-restore(不用 root)

def restore(kb: pathlib.Path, target: str, now: Optional[float] = None) -> Tuple[int, List[str]]:
    """把 inbox/sync-conflicts/<批次>/ 下的一个文件或整批换回知识库原位置;现版本另存到 <时间>-restore-replaced/。"""
    from . import lock as kblock
    kb = pathlib.Path(kb)
    root = kb.joinpath(*CONFLICTS)
    if not root.is_dir():
        return 2, ["没有冲突备份目录(%s)" % root]
    rroot = root.resolve()
    p = pathlib.Path(target)
    cand = [p] if p.is_absolute() else [kb / p, root / p]
    src = next((c for c in cand if os.path.lexists(c)), None)
    if src is None:
        return 2, ["找不到 %s:写冲突备份里的批次目录或文件(kb.py sync-check 的「同步冲突」行里有路径)" % target]
    real = src.resolve()
    try:
        rel = real.relative_to(rroot)
    except ValueError:
        return 2, ["只能从 %s 下恢复" % root]
    if not rel.parts or src.is_symlink():
        return 2, ["要写到具体的批次目录或文件(不能是整个冲突目录,也不能是链接)"]
    batch = rroot / rel.parts[0]
    files = sorted(f for f in (real.rglob("*") if real.is_dir() else [real]) if f.is_file() and not f.is_symlink())
    if not files:
        return 2, ["%s 下没有文件" % src]
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    keep = root / ("%s-restore-replaced" % stamp)
    done: List[str] = []
    try:
        with kblock.hold(kb):
            for f in files:
                orig = f.relative_to(batch)
                if ".." in orig.parts or orig.parts[:2] == CONFLICTS:
                    continue
                dest = kb / orig
                if dest.is_symlink():
                    return 2, ["原位置 %s 是链接,不往里写" % dest]
                if dest.exists():
                    (keep / orig).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(dest, keep / orig)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f, dest)
                done.append(str(orig))
    except kblock.KbLocked as exc:
        return 2, ["%s;等导入命令跑完再恢复" % exc]
    lines = ["已从 %s 换回 %d 个文件:" % (batch, len(done))] + ["  %s" % d for d in done[:50]]
    if keep.exists():
        lines.append("被换下来的现版本另存在 %s(想反悔就从那里再 sync-restore 回去)" % keep)
    lines.append("下一轮(一分钟内)自动发布,想马上发布执行 kb.py sync-now;内容变了,之后执行 kb.py index 重建检索索引")
    return 0, lines


__all__ = ["ADMIN", "available", "call", "details_lines", "unit_down", "log_cmd", "restart_cmd", "sync_cmd", "restore"]
