"""沙箱里的启动器(Fuyao 运行模式,2026-11-17):网关经 envd 以 root 调用。

`podctl fuyao-start`(配置经 envd 的进程环境变量传入;创建沙箱时给的 env 不进虚拟机,平台实测):
  1. 已在运行且口令探活通过 → 直接返回(幂等,网关可以重试);
  2. 删掉模板里撑磁盘用的占位文件(平台按镜像大小定磁盘,见设计文档 §2);
  3. 沙箱令牌写进只有 root 可读的文件;跑 opencode 的 agent 用户读不到它;
  4. 向状态服务取得本人目录的独占(上一台沙箱的标记要过期才能接管,最多等 60 秒)→ 载入状态 → 知识库:
     导入环境照旧在这里拉(重启时是合并,要有完整可写的副本);诊断环境**不等**(v1.6.1),交给后台同步首轮去拉
     (新沙箱取状态服务按版本缓存的全量包),拉完之前知识库技能说「知识库同步中」—— 启动耗时与知识库大小无关;
  5. 用虚拟机里的 systemd 起三个服务(envd 会等子进程结束,后台服务不能用 &):
     gsdb-credrelay(root)  credproxy.sock + 模型端口,加令牌转给集群凭据代理服务;
     gsdb-statesync(root)  每 30 秒续独占、每 60 秒回写、诊断环境拉知识库 / 导入环境发布知识库
                           (Restart=always;每一步各自兜住异常,结果写进 agent 读得到的状态文件,见 syncstatus.py);
     gsdb-agent(agent)     entrypoint.sh(FUYAO=1):opencode、报告端口(带报告令牌)、导入环境的剪藏接收;
  6. 等 opencode 用本人口令探活通过才返回(网关据此认为就绪)。
`podctl fuyao-stop [--release]`(网关在暂停 / 删除之前调用;删除时带 --release 放开独占):
  导入环境先发布知识库 → 以 agent 身份备份对话库 → 完整回写并清 dirty 标记。
  知识库没发布成(本地还有没发出去的改动)时照常收尾,但退出码非 0:网关据此不删这台沙箱(下一轮再试)。
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Mapping, Optional

import fdtree
import remotesync as rs
import sbxtoken
import syncstatus

DATA = "/data"
ME, KB = DATA + "/me", DATA + "/kb"                 # 按需模式的 $NAS_ME / $NAS_KB 在沙箱里的替身(本地盘)
RUN = "/run/gsdb"
TOKEN_FILE, ROOT_ENV, AGENT_ENV = RUN + "/sandbox-token", RUN + "/root.env", RUN + "/agent.env"
VAR = "/var/lib/gsdb"
KB_STATE, RESERVE = VAR + "/kb-state.json", VAR + "/disk-reserve"
UNIT_AGENT, UNIT_RELAY, UNIT_SYNC = "gsdb-agent", "gsdb-credrelay", "gsdb-statesync"
PODCTL = ["python3", "-u", "/opt/agent/podctl.py"]
OPENCODE_PORT = 4096
LEASE_WAIT_S, READY_WAIT_S = 60, 90
SYNC_S, LEASE_S, KB_S, TICK_S = 60, 30, 60, 5
STOP_PUBLISH_WAIT_S = 120                            # 收尾时等后台同步手上那次发布做完
# 给 agent 的环境变量:agent-config 的键(GRMP_*、MODEL_*、KB_*)与网关给的 GSDB_* / OPENCODE_*;
# 沙箱令牌与两个集群服务的地址只给 root(agent 用不着,也不该拿到)
_AGENT_PREFIXES = ("GRMP_", "MODEL_", "KB_", "GSDB_", "OPENCODE_")
_ROOT_ONLY = ("GSDB_SANDBOX_TOKEN", "GSDB_STATE_URL", "GSDB_CREDPROXY_URL")
# 镜像里 Dockerfile 的 ENV 在 systemd 起的服务里不生效,这里补上
_IMAGE_ENV = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "TZ": "Asia/Shanghai", "LANG": "C.UTF-8",
              "GSDB_ROOTSPEC_HOME": "/workspace", "BASH_ENV": "/opt/agent/readonly-env.sh",
              # 关闭 opencode 运行时联网安装插件依赖(同 docker/Dockerfile,v1.5.7)
              "npm_config_offline": "true", "npm_config_audit": "false", "npm_config_fund": "false",
              "npm_config_update_notifier": "false"}


def log(msg: str) -> None:
    print("启动器:%s" % msg, flush=True)


def _ids(env: Mapping[str, str]):
    return int(env.get("GSDB_AGENT_UID") or 1000), int(env.get("GSDB_AGENT_GID") or 1000)


def _as_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _write(path: str, text: str, mode: int, gid: Optional[int] = None) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fchmod(fd, mode)
        if gid is not None and _as_root():
            os.fchown(fd, 0, gid)
    finally:
        os.close(fd)
    os.replace(tmp, path)


# 多行值:systemd 的环境文件一行一个变量。这些键本身认「;」分隔(podctl.parse_instance_aliases 先按行、再按「;」切),
# 合成一行语义不变;其余多行值写不进去,记日志说清楚(不悄悄丢)
_JOIN_LINES = ("GRMP_INSTANCE_ALIASES",)


def env_file(mapping: Mapping[str, str]) -> str:
    """systemd EnvironmentFile 格式:KEY="值",反斜杠与双引号转义。"""
    lines, dropped = [], []
    for k in sorted(mapping):
        v = str(mapping[k])
        if k in _JOIN_LINES:
            v = "; ".join(s.strip() for s in v.splitlines() if s.strip())
        if not k.replace("_", "").isalnum():
            dropped.append(k)
            continue
        if "\n" in v or "\r" in v:
            dropped.append(k)
            continue
        lines.append('%s="%s"' % (k, v.replace("\\", "\\\\").replace('"', '\\"')))
    if dropped:
        log("这些变量是多行值或名字不合法,写不进 systemd 环境文件,没有下发:%s" % "、".join(dropped))
    return "\n".join(lines) + "\n"


def read_env_file(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = pathlib.Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        k, _s, v = line.partition("=")
        if k and v.startswith('"') and v.endswith('"'):
            out[k] = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return out


def agent_env(env: Mapping[str, str], kind: str) -> Dict[str, str]:
    out = dict(_IMAGE_ENV)
    out.update({k: v for k, v in env.items() if k.startswith(_AGENT_PREFIXES) and k not in _ROOT_ONLY})
    out.update({
        "FUYAO": "1", "NAS_ME": ME, "NAS_KB": KB, "STATE_LOCAL": ME, "HOME": DATA + "/home",
        "POD_NAME": env.get("GSDB_SANDBOX_ID", ""),
        "MODEL_PROXY_URL": "http://127.0.0.1:4099/model",          # 与按需模式的 Pod 模板相同
        "GRMP_PROXY_SOCKET": "/run/credproxy/credproxy.sock",
        "REPORTS_TOKEN": env.get("GSDB_REPORTS_TOKEN", ""),
        syncstatus.ENV: syncstatus.path(),                       # kb.py health / sync-check 与大盘读知识库同步的状态
        syncstatus.REQUEST_ENV: os.path.join(DATA, syncstatus.REQUEST),   # kb.py sync-now:请后台同步马上做一轮
    })
    if kind == "kb-import":
        out.update({"KB_CLIP_RECEIVER": "1", "AGENT_ROLE": "kb-import", "GSDB_KB_INBOX": KB + "/inbox/uploads"})
    out.pop("MODEL_API_KEY", None)
    out.pop("GRMP_AUTH_TOKEN", None)
    return out


def _systemctl(*args: str) -> int:
    return subprocess.run(["systemctl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode


def run_unit(name: str, argv: List[str], env_path: Optional[str] = None, uid: Optional[int] = None,
             gid: Optional[int] = None, restart: str = "on-failure", workdir: str = "/data") -> None:
    """起一个 systemd 服务。同名的先停掉并清掉失败记录(重试启动器时不报「unit 已存在」)。"""
    _systemctl("stop", name)
    _systemctl("reset-failed", name)
    cmd = ["systemd-run", "--unit", name, "--collect", "--property", "Restart=%s" % restart,
           "--property", "RestartSec=3", "--property", "WorkingDirectory=%s" % workdir]
    if env_path:
        cmd += ["--property", "EnvironmentFile=%s" % env_path]
    if uid is not None:
        cmd += ["--uid", str(uid), "--gid", str(gid if gid is not None else uid)]
    subprocess.run(cmd + argv, check=True, stdout=subprocess.DEVNULL)


def active(name: str) -> bool:
    return _systemctl("is-active", "--quiet", name) == 0


def healthy(password: str, timeout: float = 3.0) -> bool:
    req = urllib.request.Request("http://127.0.0.1:%d/global/health" % OPENCODE_PORT, headers={
        "Authorization": "Basic " + base64.b64encode(("opencode:%s" % password).encode()).decode()})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def _journal(name: str, n: int = 8) -> str:
    try:
        out = subprocess.run(["journalctl", "-u", name, "-n", str(n), "--no-pager", "-o", "cat"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return " / ".join(l.strip() for l in out.splitlines() if l.strip())[-600:]


# -- 启动 ---------------------------------------------------------------------------------------------

def _owner_sandbox() -> Optional[str]:
    """这台虚拟机已经属于哪台沙箱(第一次启动时写下的令牌);还没启动过返回 None。"""
    try:
        text = pathlib.Path(TOKEN_FILE).read_text().strip()
    except FileNotFoundError:
        return None
    return sbxtoken.sandbox_of(text) or "(令牌损坏)"


def start(env: Mapping[str, str] = os.environ) -> int:
    need = [k for k in ("GSDB_USER_ID", "GSDB_KIND", "GSDB_SANDBOX_TOKEN", "GSDB_STATE_URL", "GSDB_CREDPROXY_URL",
                        "OPENCODE_SERVER_PASSWORD") if not env.get(k)]
    if need:
        log("缺环境变量:%s(网关经 envd 下发)" % "、".join(need))
        return 2
    mine = _owner_sandbox()
    asked = sbxtoken.sandbox_of(env["GSDB_SANDBOX_TOKEN"])
    if mine is not None and mine != asked:
        # 第二道防线:网关认错了地址(恢复后平台回旧地址、旧地址已分给别人),不能把别人的令牌和口令写进来
        log("这台虚拟机属于沙箱 %s,拒绝以沙箱 %s 的身份启动(网关把地址认错了),什么都不改" % (mine, asked))
        return 6
    kind, password = env["GSDB_KIND"], env["OPENCODE_SERVER_PASSWORD"]
    uid, gid = _ids(env)
    if active(UNIT_AGENT) and healthy(password):
        log("已在运行,不重复启动")
        return 0
    try:
        os.unlink(RESERVE)
        log("已删除磁盘占位文件,空出空间给用户状态")
    except FileNotFoundError:
        pass
    os.makedirs(RUN, mode=0o700, exist_ok=True)
    os.makedirs(VAR, mode=0o700, exist_ok=True)
    _write(TOKEN_FILE, env["GSDB_SANDBOX_TOKEN"], 0o600)
    # 工号与沙箱 ID(v1.5.9):后台同步据工号说清合并进来的是不是本人发布的(回执丢了 ≠ 别的管理员先发布了);
    # gsdb-kb-admin status 也读这份 —— 以前没写,kb.py sync-check 的详情里工号、沙箱一直是「—」
    _write(ROOT_ENV, env_file({"GSDB_STATE_URL": env["GSDB_STATE_URL"], "GSDB_CREDPROXY_URL": env["GSDB_CREDPROXY_URL"],
                               "GSDB_KIND": kind, "GSDB_SANDBOX_TOKEN_FILE": TOKEN_FILE,
                               "GSDB_USER_ID": env["GSDB_USER_ID"], "GSDB_SANDBOX_ID": env.get("GSDB_SANDBOX_ID", ""),
                               "GSDB_AGENT_UID": str(uid), "GSDB_AGENT_GID": str(gid)}), 0o600)
    client = rs.Client(env["GSDB_STATE_URL"], env["GSDB_SANDBOX_TOKEN"])
    deadline = time.time() + LEASE_WAIT_S
    while True:
        try:
            got = rs.lease(client, "acquire")
            if got.get("took_over"):
                log("接管了上一台沙箱的过期独占(%s)" % got["took_over"])
            break
        except rs.LeaseLost as exc:
            if time.time() >= deadline:
                log("本人目录仍被另一台沙箱持有,不启动:%s" % exc)
                return 3
            time.sleep(5)
        except rs.StateError as exc:
            log("连不上状态服务:%s" % exc)
            return 4
    try:
        if not os.path.exists(os.path.join(ME, rs.statesync.MARK_LOADED)):
            n = rs.load(client, ME, owner=(uid, gid))
            log("已载入本人状态(%d 个文件)" % n)
        # 导入环境重启时这一步是「合并」:不盖掉、不吞掉本地还没发布出去的改动(remotesync.kb_pull → kbsync)
        kb = rs.kb_pull(client, KB, KB_STATE, writable_by=(uid, gid)) if kind == "kb-import" else None
    except rs.StateError as exc:
        log("载入失败:%s" % exc)
        return 4
    if kb is None:
        _note_kb_deferred(kind)
    else:
        _note_start_pull(kind, kb)
    for name in ("home", "config", "cache", "oc"):
        d = os.path.join(DATA, name)
        os.makedirs(d, exist_ok=True)
        if _as_root():
            os.chown(d, uid, gid)
    _write(AGENT_ENV, env_file(agent_env(env, kind)), 0o640, gid=gid)
    run_unit(UNIT_RELAY, PODCTL + ["serve-credrelay"], env_path=ROOT_ENV, restart="always")
    # always:同步进程不论以什么退出码退出都要被拉起(以前是 on-failure,以 0 退出就再也不同步了)
    run_unit(UNIT_SYNC, PODCTL + ["fuyao-syncloop"], env_path=ROOT_ENV, restart="always")
    run_unit(UNIT_AGENT, ["/opt/agent/entrypoint.sh"], env_path=AGENT_ENV, uid=uid, gid=gid, workdir=DATA)
    deadline = time.time() + READY_WAIT_S
    while time.time() < deadline:
        if healthy(password):
            log("就绪(%s)" % kind)
            return 0
        if not active(UNIT_AGENT) and _systemctl("is-failed", "--quiet", UNIT_AGENT) == 0:
            break
        time.sleep(1)
    log("opencode 没有就绪:%s" % _journal(UNIT_AGENT))
    return 5


# -- 后台同步 -----------------------------------------------------------------------------------------

def _note_kb_deferred(kind: str) -> None:
    """诊断环境:知识库不在启动时拉(v1.6.1)。这台虚拟机还没拉成过(没有同步记录)就在状态文件里记下「首轮同步中」,
    知识库技能据此如实说「知识库同步中」;启动器重跑(已经拉过)时不改状态。后台同步起来后第一拍就拉。"""
    status = syncstatus.Status(kind, log=log)
    status.resume()
    if "server" in rs._read_json(KB_STATE):
        log("知识库:本机已有副本,照常由后台同步增量更新")
    else:
        status.kb_waiting()
        log("知识库交给后台同步首轮拉取,不等它(拉完之前知识库技能说「知识库同步中」)")
    status.write()


def _note_start_pull(kind: str, kb: Mapping[str, object]) -> None:
    """启动时那次拉取(导入环境重启时是合并)的结果:记日志、写状态文件(后台同步接着往里写)。"""
    if kb.get("skipped"):
        log("知识库正被导入命令占着,这次不合并服务端的新内容;后台同步发布时会再合并")
    else:
        log("知识库 v%s(新取 %d、删除 %d%s)" % (kb.get("version"), kb.get("fetched", 0), kb.get("removed", 0),
                                          ";本地还没发布的改动 %d 个,已保留" % kb["kept_local"] if kb.get("kept_local") else ""))
        if kb.get("conflicts"):
            log("知识库有 %d 个文件两边都改过:用本环境的版本,服务端那份另存在 %s"
                % (len(kb["conflicts"]), kb.get("conflict_dir")))
    status = syncstatus.Status(kind, log=log)
    status.kb_done("pull", kb if not kb.get("skipped") else {})
    status.write()


_LABELS = {"lease": "续独占 / 报到", "sync": "回写本人目录", "kb": "知识库同步"}


class _Loop:
    """syncloop 的一拍。每一步各自兜住异常:记日志(同样的错误只记一次)、写状态文件、下一轮再试 ——
    一处出错不停掉别的步骤,更不让进程退出(2026-12-02 现场:以前独占丢了就以 0 退出、单元又是 Restart=on-failure,
    之后再也不发布、不拉取;别的异常则让进程每 3 秒崩溃重启一次,界面上什么都看不到)。"""

    def __init__(self, client: rs.Client, kind: str, owner, status: syncstatus.Status):
        self.client, self.kind, self.owner, self.status = client, kind, owner, status
        self.last = {"lease": 0.0, "sync": 0.0, "kb": 0.0}
        self.lease_lost = False
        self.said: Dict[str, str] = {}

    def _requested(self) -> bool:
        """kb.py sync-now 留下的请求文件(agent 能写的数据目录下一个固定名字)。只认「立即同步一次」这一个动作:
        不读内容、不带参数;按目录描述符 lstat 一下、删掉,不跟随链接;不是普通文件(目录、链接)一律不认。"""
        try:
            dfd = fdtree.open_root(DATA)
        except OSError:
            return False
        try:
            st = os.stat(syncstatus.REQUEST, dir_fd=dfd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                return False
            os.unlink(syncstatus.REQUEST, dir_fd=dfd)
            return True
        except OSError:
            return False
        finally:
            os.close(dfd)

    def tick(self, now: float) -> None:
        if self._requested():
            self.last["kb"] = 0.0                    # 这一拍马上做知识库那一步
            self.status.request_served()
            log("收到 kb.py sync-now 的请求:马上同步一轮")
        self._step("lease", lambda: self._lease(now))
        if not self.lease_lost and now - self.last["sync"] >= SYNC_S:
            self._step("sync", lambda: self._writeback(now))
        if now - self.last["kb"] >= KB_S:
            self.last["kb"] = now                    # 失败了也等下一个周期再来,不每 5 秒重试一次大操作
            with self._heartbeat():
                self._step("kb", self._kb)
        self.status.touch()                          # 状态文件的更新时间 = 同步进程还活着
        self.status.write()

    @contextlib.contextmanager
    def _heartbeat(self):
        """知识库这一步可能等很久(发布等回包最多 10 分钟,见 kbsync.publish_timeout):期间另起一个线程照常报到、
        续独占、刷新状态文件 —— 独占 90 秒没续就算过期,状态文件 5 分钟没动 kb.py health 就说「同步进程停了」(v1.5.9)。"""
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(TICK_S):
                self._step("lease", lambda: self._lease(time.time()))
                self.status.touch()
                self.status.write()

        t = threading.Thread(target=beat, name="kb-heartbeat", daemon=True)
        t.start()
        try:
            yield
        finally:
            stop.set()
            t.join(timeout=2.0)                      # 心跳正卡在一次报到上也不等它:下一拍主循环照常报到

    def _step(self, name: str, fn: Callable[[], None]) -> None:
        try:
            fn()
            if self.said.pop(name, None) is not None:
                log("%s 恢复正常" % _LABELS[name])
        except rs.LeaseLost as exc:
            if not self.lease_lost:
                self.lease_lost = True
                self.status.lease_lost()
                log("独占已不在本沙箱手里:停止回写本人目录(不能拿旧副本盖掉另一台沙箱写的),知识库照常同步:%s" % exc)
        except Exception as exc:                     # noqa: BLE001 —— 任何意外都只算这一轮失败
            msg = "%s: %s" % (type(exc).__name__, exc)
            if self.said.get(name) != msg:
                log("%s 这一轮失败,下一轮再试:%s" % (_LABELS[name], msg))
                self.said[name] = msg
            if name == "kb":
                pending = None
                if self.kind == "kb-import":
                    try:
                        pending = rs.kb_pending_list(KB, KB_STATE)
                    except Exception:                # noqa: BLE001 —— 列不出来就不列
                        pending = None
                self.status.kb_failed("publish" if self.kind == "kb-import" else "pull", exc, pending)
            elif name == "sync":
                self.status.writeback_failed(exc)

    def _lease(self, now: float) -> None:
        if self.lease_lost or now - self.last["lease"] < LEASE_S:
            # 每一拍(5 秒)报到一次:平台恢复暂停的沙箱后不回新地址,网关从状态服务取 —— 报得勤,恢复后几秒就能连上
            rs.hello(self.client)
            return
        rs.lease(self.client, "refresh")
        self.last["lease"] = now

    def _writeback(self, now: float) -> None:
        out = rs.sync(self.client, ME)
        self.last["sync"] = now
        self.status.writeback_done()
        if not out.get("skipped"):
            log("回写:%s" % json.dumps({k: out.get(k) for k in ("uploaded", "deleted", "errors")}, ensure_ascii=False))

    def _kb(self) -> None:
        if self.kind != "kb-import":
            t0 = time.monotonic()
            out = rs.kb_pull(self.client, KB, KB_STATE)
            self.status.kb_done("pull", out)
            failed = (";%d 个文件没写成,下一轮再试:%s" % (out["failed"], "; ".join(out.get("errors") or []))
                      if out.get("failed") else "")
            if out.get("full_error"):
                log("知识库全量包没取成(%s),这一轮已按清单拉取" % out["full_error"])
            if out.get("full"):                      # 首轮:取全量包(cache = 状态服务缓存的,live = 现压的)再补齐
                log("知识库首轮同步完成:v%s,%d 个文件(全量包 %s),用时 %.1f 秒%s" % (
                    out.get("version"), out.get("fetched", 0), out["full"], time.monotonic() - t0, failed))
            elif out.get("fetched") or out.get("removed") or out.get("failed"):
                log("知识库已同步到 v%s(新取 %d、删除 %d%s)" % (out.get("version"), out.get("fetched", 0), out.get("removed", 0),
                                                       failed))
            return
        out = rs.kb_publish(self.client, KB, KB_STATE, owner=self.owner)
        self.status.kb_done("publish", out)
        if out.get("skipped") == "unchanged":
            # 本地没有要发的:顺带把别的管理员发布的新内容并进来,每位管理员看到的知识库不越走越远(1.5.7)
            got = rs.kb_refresh(self.client, KB, KB_STATE, owner=self.owner)
            if got.get("server") and got.get("skipped"):
                self.status.server_seen(got["server"])
            if not got.get("skipped"):
                self.status.kb_done("refresh", got)
                log("已取到%s知识库 v%s(新取 %d、删除 %d)%s" % (
                    syncstatus.source_text(got.get("merged_from"), self.status.me), got.get("version"), got.get("fetched", 0),
                    got.get("removed", 0), ";本地检索索引要重建" if got.get("reindex") else ""))
        self._log_publish(out)

    def _log_publish(self, out: Mapping[str, object]) -> None:
        """发布这一轮的结果写日志。合并进来的是谁发布的说清楚:全是本人 = 上次发布其实成功了、只是没收到回执(v1.5.9)。"""
        extra = (";%d 个文件两边都改过,用本环境的版本,服务端那份另存在 %s" % (len(out["conflicts"]), out.get("conflict_dir"))
                 if out.get("conflicts") else "")
        if out.get("reindex"):
            extra += ";合并进来别处发布的内容后,本地检索索引要重建(kb.py index)"
        note = ("(%s,合并 %d 轮)" % (syncstatus.merged_note(out.get("merged_from"), self.status.me), out["merged"])
                if out.get("merged") else "")
        if out.get("stale"):
            log("知识库发布晚了一步:%s%s" % (syncstatus.stale_error(out.get("merged_from"), self.status.me), extra))
        elif out.get("version") is not None:
            log("知识库已发布 v%s(写入 %d、删除 %d)%s%s" % (out["version"], out.get("published", 0), out.get("removed", 0),
                                                    note, extra))
        elif out.get("merged"):                      # 合并完没有别的要发(典型:上次发布其实成功了、只是没收到回执)
            log("知识库已对齐到 v%s,本地没有别的改动要发布%s%s" % (out.get("at_version"), note, extra))
        bad = int(out.get("skipped_names") or 0)
        if bad and self.said.get("names") != str(bad):
            log("知识库里有 %d 个文件名不是 UTF-8,发布时跳过了:请改成正常的文件名" % bad)
            self.said["names"] = str(bad)


def syncloop(env: Mapping[str, str] = os.environ, once: bool = False) -> int:
    """后台同步(root,systemd 单元 gsdb-statesync,Restart=always)。每一拍 5 秒:续独占(30 秒)或报到;
    回写本人目录(60 秒);知识库 —— 导入环境发布、诊断环境拉取(60 秒)。独占丢了只停本人目录的回写,
    知识库与本人目录的独占无关,照常同步。只有缺沙箱令牌 / 状态服务地址这种起不来的情况才以非 0 退出(systemd 再拉起)。"""
    try:
        token = pathlib.Path(env.get("GSDB_SANDBOX_TOKEN_FILE") or TOKEN_FILE).read_text().strip()
        client = rs.Client(env["GSDB_STATE_URL"], token)
    except (OSError, KeyError, ValueError) as exc:
        log("后台同步起不来(缺沙箱令牌或状态服务地址):%s" % exc)
        return 2
    kind = env.get("GSDB_KIND", "runtime")
    status = syncstatus.Status(kind, clock=lambda: time.time(), log=log, me=env.get("GSDB_USER_ID", ""))
    status.resume()
    loop = _Loop(client, kind, _ids(env), status)
    while True:
        loop.tick(time.time())
        if once:
            return 0
        time.sleep(TICK_S)


# -- 收尾 ---------------------------------------------------------------------------------------------

def _publish_before_stop(client: rs.Client, env: Mapping[str, str]) -> bool:
    """导入环境收尾前发布知识库(等后台同步手上那次发完再发)。发出去了、或本来就没有要发的 → True;
    否则 False —— 本地还有没发出去的改动,这台沙箱先别删(下一轮收尾再试)。"""
    try:
        out = rs.kb_publish(client, KB, KB_STATE, owner=_ids(env), wait_s=STOP_PUBLISH_WAIT_S)
    except Exception as exc:                         # noqa: BLE001 —— 收尾不能因为它中断,本人目录照样回写
        log("收尾前发布知识库失败:%s" % exc)
        return False
    log("收尾前发布知识库:%s" % json.dumps(out, ensure_ascii=False))
    if out.get("version") is not None and not out.get("stale"):
        return True
    return out.get("skipped") == "unchanged" or (out.get("skipped") == "locked" and not out.get("pending"))


def stop(release: bool = False) -> int:
    env = read_env_file(ROOT_ENV)
    if not env.get("GSDB_STATE_URL"):
        log("沙箱还没启动过(没有 %s),不用收尾" % ROOT_ENV)
        return 0
    client = rs.Client(env["GSDB_STATE_URL"], pathlib.Path(TOKEN_FILE).read_text().strip())
    uid = str(_ids(env)[0])
    try:
        kb_ok = env.get("GSDB_KIND") != "kb-import" or _publish_before_stop(client, env)
        db = os.path.join(ME, "xdg-data", "opencode", "opencode.db")
        if os.path.exists(db):
            try:                                     # 以 agent 身份备份(root 来做会留下 agent 动不了的文件)
                subprocess.run(["runuser", "-u", _user(uid), "--"] + PODCTL +
                               ["db-backup", "--db", db, "--backup-dir", os.path.join(ME, "backup"), "--keep", "3"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            except (OSError, subprocess.SubprocessError) as exc:
                log("对话库备份没做成(不影响收尾同步):%s" % exc)
        out = rs.finish(client, ME, release=release)
        log("收尾同步完成:%s" % json.dumps({k: out.get(k) for k in ("uploaded", "deleted", "finished")},
                                          ensure_ascii=False))
        if not kb_ok:
            log("知识库还有没发布出去的改动:收尾记为失败,网关不会删这台沙箱,下一轮再试")
            return 1
        return 0
    except rs.LeaseLost as exc:
        log("收尾时独占已不在本沙箱手里,不回写:%s" % exc)
        return 3
    except rs.StateError as exc:
        log("收尾同步失败:%s" % exc)
        return 1


def kb_restore(bundle: str) -> int:
    """`podctl fuyao-kb-restore --bundle <包>`:在本人的**新**导入沙箱里(root)把旧沙箱救出来的改动并进来
    (包由 scripts/fuyao-kb-rescue-save.py 在旧沙箱里存;规则见 kbsync.restore_bundle)。后台同步随后照常发布。"""
    import kbsync
    env = read_env_file(ROOT_ENV)
    if env.get("GSDB_KIND") != "kb-import":
        log("只在知识库导入沙箱里用(这台是 %s)" % (env.get("GSDB_KIND") or "还没启动过的沙箱"))
        return 2
    try:
        out = kbsync.restore_bundle(KB, KB_STATE, bundle, owner=_ids(env))
    except (rs.StateError, OSError, ValueError) as exc:
        log("恢复没做成,知识库没有改动:%s" % exc)
        return 1
    log("已并进旧沙箱 v%s 之后的改动:写回 %d 个文件、删掉 %d 个;索引产物 %d 个没恢复(内容并齐后重建)"
        % (out["version"], out["applied"], out["deleted"], out["skipped_derived"]))
    if out["conflicts"]:
        log("其中 %d 个文件别人后来也改过:用旧沙箱的版本,服务端那份另存在 %s/%s"
            % (len(out["conflicts"]), KB, out["conflict_dir"]))
    log("后台同步一分钟内发布;之后请知识库管理员在导入环境执行 kb.py index 重建检索索引")
    return 0


def _user(uid: str) -> str:
    import pwd
    try:
        return pwd.getpwuid(int(uid)).pw_name
    except KeyError:
        return "agent"


if __name__ == "__main__":
    sys.exit(start())
