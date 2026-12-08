#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fuyao_loadtest.py run 的逐台分步计时:把每台沙箱从「发出进入请求」到「拿到 200」拆成 9 步,压完指出最慢的一步。

只用标准库,Python 3.6+。和 fuyao_loadtest.py 放在同一目录;缺了它 run 照常跑,只是不拆分步耗时。

时间点有三个来源,都换算到压测机的时钟(相对压测开始):
  - 平台:每 --trace-poll 秒经网关 /admin/fuyao 采一次 —— 这台沙箱出现、变成 Running;
  - 压测机直接探测沙箱:地址经 OpenSandbox 接口取(与网关同一个接口),envd(49983)/health 通、opencode(4096)有应答;
  - 压完经 envd 在每台**压测**沙箱里执行一段只读脚本:启动器留下的文件的修改时间(沙箱令牌、状态载入标记、
    知识库状态、agent.env)和 opencode 服务的启动时刻(systemd 单调时钟)。只看时间戳,不读文件内容,不改任何东西。

环境变量(loadtest-pod.yaml 已从网关的配置注入):
  GSDB_LT_ADMIN_TOKEN       网关运维令牌 —— 没有就不计时
  GSDB_LT_FUYAO_API         OpenSandbox 地址(网关的 FUYAO_API)—— 没有就只记平台状态,不探测、不进沙箱
  GSDB_LT_FUYAO_API_KEY     平台开了认证时的 API Key(Secret fuyao-api 的 API_KEY)
"""
import base64
import http.client
import json
import os
import struct
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

ENV_API, ENV_KEY, ENV_KEY_HEADER = "GSDB_LT_FUYAO_API", "GSDB_LT_FUYAO_API_KEY", "GSDB_LT_FUYAO_KEY_HEADER"
DEFAULT_KEY_HEADER = "OPEN-SANDBOX-API-KEY"            # 与 gateway/opensandbox.py 一致
ENVD_PORT, OPENCODE_PORT = 49983, 4096
PROBE_S, PROBE_TIMEOUT_S, RESOLVE_RETRY_S = 0.5, 2.0, 1.0
EXEC_TIMEOUT_S, EXEC_WORKERS = 20.0, 16
RELAUNCH_GAP_S = 30.0          # gateway/fuyaorouter.py 的同名常量:第一次启动失败后隔这么久才重试
GAP_SUSPECT_S = 25.0           # 「网关发起启动」超过它,按撞上了上面这个间隔说明
CLOCK_SLACK_S = (-1.0, 5.0)    # agent.env 写下 → opencode 服务启动,正常落在这个区间;超出说明沙箱里的时钟被校正过

# 时间点(按发生顺序)与相邻两点之间的一步:(键, 名称, 起止, 归属)
POINTS = ("req", "seen", "running", "envd", "token", "loaded", "kb", "agent", "oc", "ready")
STEPS = (
    ("create", "请求送达 + 平台建沙箱", "建出这台沙箱的那次请求发出 → 平台列表里出现它", "网关 / 平台"),
    ("running", "平台报 Running", "出现 → 状态变成 Running", "平台"),
    ("boot", "虚拟机可连", "Running → envd(49983)/health 通", "平台 / 宿主机"),
    ("launch", "网关发起启动", "envd 可连 → 启动器开始(写下沙箱令牌)", "网关"),
    ("state", "申请独占 + 载入本人状态", "写下令牌 → 本人状态载入完成", "状态服务 / NAS"),
    ("kb", "拉取知识库", "状态载入完成 → 知识库拉取完成", "状态服务 / NAS"),
    ("units", "拉起服务", "知识库拉取完成 → opencode 服务启动", "沙箱内 systemd"),
    ("opencode", "opencode 启动", "opencode 服务启动 → 4096 端口有应答", "沙箱 CPU / 宿主机"),
    ("reply", "网关确认并返回", "4096 有应答 → 压测用户拿到 200", "网关"),
)
STEP_NAME = {k: n for k, n, _, _ in STEPS}
HINTS = {
    "create": "请求送达网关或平台建沙箱慢:先看建连耗时(网关监听队列满会靠 TCP 重传才连上),再看网关日志"
              "「为 … 建诊断沙箱」一行(平台接口返回的时刻)",
    "running": "平台建好后迟迟不报 Running:承载 Pod 或调度器忙,请平台方查",
    "boot": "平台报 Running 后迟迟连不上 envd:虚拟机启动或网络挂接慢,请平台方查宿主机 CPU、磁盘",
    "launch": "虚拟机已经连得上,网关过了很久才调起启动器:看网关日志里有没有「启动失败」",
    "state": "申请本人目录独占、载入本人状态慢:看状态服务的 CPU(kubectl top pod)与 NAS",
    "kb": "拉知识库慢:状态服务给每台新沙箱现扫一遍、现打包一次知识库(单进程),看状态服务 CPU 与知识库大小",
    "units": "启动器拉起 systemd 服务慢:沙箱内 CPU 被占满",
    "opencode": "opencode 启动慢:沙箱 vCPU 少或宿主机 CPU 争抢,看节点 CPU,对比单人基线(--users 1)",
    "reply": "opencode 已有应答,网关过了很久才返回:看网关 CPU 与日志",
}

# 在沙箱里执行(经 envd,root):只取时间戳。GSDB_TRACE_ROOT 只给单测用(把路径挪到临时目录)
VM_SCRIPT = r"""
import json, os, subprocess, time
R = os.environ.get("GSDB_TRACE_ROOT", "")
FILES = {"token": "/run/gsdb/sandbox-token", "loaded": "/data/me/.state-loaded",
         "kb": "/var/lib/gsdb/kb-state.json", "agent_env": "/run/gsdb/agent.env"}
out = {"wall": time.time(), "mono": time.monotonic()}
for k, p in FILES.items():
    try:
        out[k] = os.stat(R + p).st_mtime
    except OSError:
        out[k] = None
try:
    r = subprocess.run(["systemctl", "show", "-p", "ExecMainStartTimestampMonotonic", "gsdb-agent"],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True, timeout=5)
    v = int((r.stdout.strip().split("=", 1) + ["0"])[1] or 0)
    out["agent_mono"] = v / 1e6 if v else None
except Exception:
    out["agent_mono"] = None
print(json.dumps(out))
"""


def _err(msg):
    print(msg, file=sys.stderr, flush=True)


# -- 平台、envd、opencode ------------------------------------------------------------------------------

class Platform:
    """OpenSandbox 接口:只用「取访问地址」一个接口(与网关的 opensandbox.Client.address 同一个)。"""

    def __init__(self, base, api_key="", key_header=DEFAULT_KEY_HEADER, timeout_s=10.0):
        u = urllib.parse.urlsplit(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("%s 要写成 http(s)://主机[:端口],收到 %r" % (ENV_API, base))
        self.scheme, self.host = u.scheme, u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.prefix, self.api_key, self.key_header, self.timeout_s = u.path.rstrip("/"), api_key, key_header, timeout_s

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        base = (env.get(ENV_API) or "").strip()
        if not base:
            return None
        return cls(base, (env.get(ENV_KEY) or "").strip(), (env.get(ENV_KEY_HEADER) or DEFAULT_KEY_HEADER).strip())

    def address(self, sandbox_id):
        cls = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.timeout_s)
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers[self.key_header] = self.api_key
        try:
            conn.request("GET", "%s/v1/sandboxes/%s/endpoints/%d" % (
                self.prefix, urllib.parse.quote(sandbox_id, safe=""), ENVD_PORT), headers=headers)
            r = conn.getresponse()
            body = r.read()
        finally:
            conn.close()
        if r.status != 200:
            raise RuntimeError("取地址回 %d" % r.status)
        ep = str((json.loads(body.decode("utf-8") or "{}") or {}).get("endpoint") or "")
        host = ep.rsplit(":", 1)[0] if ":" in ep else ep
        if not host or "/" in host:
            raise RuntimeError("看不懂的地址 %r" % ep)
        return host


def http_status(host, port, method="GET", path="/", timeout_s=PROBE_TIMEOUT_S):
    """一次 HTTP 请求的状态码;连不上 / 超时返回 None。"""
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    try:
        conn.request(method, path, headers={"User-Agent": "gsdb-loadtest/1"})
        r = conn.getresponse()
        r.read()
        return r.status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def envd_up(host, port=ENVD_PORT):
    return http_status(host, port, path="/health") in (200, 204)


def opencode_up(host, port=OPENCODE_PORT):
    """4096 有 HTTP 应答就算起来了(没带口令时 opencode 回 401)。"""
    st = http_status(host, port)
    return st is not None and st < 500


def _read_exact(resp, n):
    buf = b""
    while len(buf) < n:
        chunk = resp.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def envd_exec(host, argv, port=ENVD_PORT, timeout_s=EXEC_TIMEOUT_S, user="root"):
    """经 envd(Connect 协议,同 gateway/sandboxexec.py)执行命令,返回 (退出码, stdout)。出错抛 OSError / ValueError。"""
    msg = json.dumps({"process": {"cmd": argv[0], "args": list(argv[1:]), "envs": {}}}).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
    out, code = [], None
    try:
        conn.request("POST", "/process.Process/Start", body=struct.pack(">BI", 0, len(msg)) + msg,
                     headers={"Content-Type": "application/connect+json", "Connect-Protocol-Version": "1",
                              "Authorization": "Basic " + base64.b64encode(("%s:" % user).encode()).decode()})
        r = conn.getresponse()
        if r.status != 200:
            raise ValueError("envd 回 HTTP %d" % r.status)
        while True:
            head = _read_exact(r, 5)
            if len(head) < 5:
                break
            flags, n = struct.unpack(">BI", head)
            doc = json.loads(_read_exact(r, n) or b"{}")
            if flags & 0x02:
                break
            ev = (doc.get("event") or {}) if isinstance(doc, dict) else {}
            if "stdout" in (ev.get("data") or {}):
                out.append(base64.b64decode(ev["data"]["stdout"]).decode("utf-8", "replace"))
            if "end" in ev:
                code = int((ev["end"] or {}).get("exitCode", 0) or 0)
    except http.client.HTTPException as exc:
        raise OSError(str(exc))
    finally:
        conn.close()
    if code is None:
        raise ValueError("envd 没给出进程结束事件")
    return code, "".join(out)


# -- 沙箱里取到的时间戳 → 压测机时钟 -----------------------------------------------------------------------

def vm_points(vm, mid_wall, go_wall):
    """沙箱里的时间戳换算成「相对压测开始的秒数」,并核对沙箱时钟。

    vm:VM_SCRIPT 的输出;mid_wall:压测机上发出与收到这次执行的中点(当作沙箱取 wall / mono 的时刻)。
    单调时钟(opencode 服务启动)不受校时影响,按「此刻的单调时钟」倒推;文件修改时间是墙上时钟,按此刻两边的差换算。
    两者核对不上(agent.env 写下 → 服务启动 不在 CLOCK_SLACK_S 里)说明沙箱时钟中途被校正过,文件时间丢掉不用。
    返回 (点名 → 秒, 说明)。"""
    pts, note = {}, ""
    if vm.get("agent_mono") is not None and vm.get("mono") is not None:
        pts["agent"] = mid_wall - (vm["mono"] - vm["agent_mono"]) - go_wall
    offset = (vm.get("wall") or mid_wall) - mid_wall
    files = {k: vm[k] - offset - go_wall for k in ("token", "loaded", "kb", "agent_env") if vm.get(k) is not None}
    if "agent" in pts and "agent_env" in files:
        gap = pts["agent"] - files["agent_env"]
        if not CLOCK_SLACK_S[0] <= gap <= CLOCK_SLACK_S[1]:
            return pts, "沙箱时钟在启动后被校正过(agent.env → 服务启动 %.1f 秒),启动器各步的文件时间不可靠,已合并" % gap
    pts.update({k: v for k, v in files.items() if k != "agent_env"})
    return pts, note


# -- 分步与汇总(纯函数) ----------------------------------------------------------------------------------

def chain(points):
    """相邻两个**取到了的**时间点之间算一步;缺点时跨过去,名字用「+」连起来。后一点早于前一点(采样粒度)按 0 算。
    返回 [(步键, 秒)],步键形如 "boot" 或 "launch+state+kb"。"""
    have = [(i, points[p]) for i, p in enumerate(POINTS) if points.get(p) is not None]
    out, last = [], None
    for (i, t), (j, u) in zip(have, have[1:]):
        last = t if last is None else max(last, t)
        key = "+".join(STEPS[k][0] for k in range(i, j))
        out.append((key, round(max(0.0, u - last), 2)))
        last = max(last, u)
    return out


def step_label(key):
    return " + ".join(STEP_NAME.get(k, k) for k in key.split("+"))


def _median(xs):
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2.0


def _pct(xs, p):
    xs = sorted(xs)
    if not xs:
        return None
    return xs[max(0, min(len(xs) - 1, int(-(-p * len(xs) // 100)) - 1))]


def summarize_steps(rows):
    """rows:每台一条,含 points、steps([(键, 秒)])。返回汇总(按步骤顺序)与最慢的一步、附加说明。"""
    order = [k for k, _, _, _ in STEPS]
    by = {}
    for r in rows:
        for key, sec in r["steps"]:
            by.setdefault(key, []).append(sec)
    keys = sorted(by, key=lambda k: (order.index(k.split("+")[0]), k))
    total = _median([r["points"]["ready"] - r["points"]["req"] for r in rows
                     if r["points"].get("ready") is not None and r["points"].get("req") is not None]) or 0.0
    steps = [{"key": k, "name": step_label(k), "p50": round(_median(by[k]), 1), "p90": round(_pct(by[k], 90), 1),
              "max": round(max(by[k]), 1), "n": len(by[k]),
              "share": round(_median(by[k]) / total * 100) if total > 0 else None} for k in keys]
    slowest = max(steps, key=lambda s: s["p50"]) if steps else None
    return {"sandboxes": len(rows), "total_p50": round(total, 1), "steps": steps,
            "slowest": slowest["key"] if slowest else None, "notes": notes_for(rows, slowest)}


def notes_for(rows, slowest):
    if slowest is None:
        return []
    key = slowest["key"]
    notes = [HINTS.get(k, "") for k in key.split("+") if HINTS.get(k)]
    gap = [sec for r in rows for k, sec in r["steps"] if k.split("+")[0] == "launch" and sec >= GAP_SUSPECT_S]
    if gap:
        notes.append("%d 台在虚拟机已连得上之后还等了 %d 秒以上才开始启动:网关第一次调启动器时 envd 还连不上,"
                     "这次失败后要隔 RELAUNCH_GAP_S=%d 秒才重试(gateway/fuyaorouter.py);网关日志里每台会有一行"
                     "「…沙箱 sbx-… 启动失败:…」" % (len(gap), GAP_SUSPECT_S, RELAUNCH_GAP_S))
    trend = trend_note(rows, key)
    if trend:
        notes.append(trend)
    return notes


def trend_note(rows, key):
    """按沙箱出现的先后排,前 20% 与后 20% 这一步的中位数差得多 → 像共享资源在排队。"""
    timed = []
    for r in rows:
        t = r["points"].get("seen") if r["points"].get("seen") is not None else r["points"].get("req")
        v = dict(r["steps"]).get(key)
        if t is not None and v is not None:
            timed.append((t, v))
    vals = [v for _, v in sorted(timed)]
    n = len(vals) // 5
    if n < 2:
        return ""
    early, late = _median(vals[:n]), _median(vals[-n:])
    if late - early >= 5 and late >= 2 * max(early, 0.1):
        return "越晚建的沙箱这一步越久(前 20%% 中位数 %.1f 秒,后 20%% %.1f 秒):像是一个共享的资源在排队" % (early, late)
    return ""


def print_steps(s):
    if not s or not s["steps"]:
        return
    print("\n==== 每一步耗时(%d 台;秒:中位数 / p90 / 最大;占比 = 中位数 ÷ 总耗时中位数 %.1f 秒)====" % (
        s["sandboxes"], s["total_p50"]))
    for i, st in enumerate(s["steps"], 1):
        mark = "  ← 最慢" if st["key"] == s["slowest"] else ""
        share = "%3d%%" % st["share"] if st["share"] is not None else "  - "
        print("%2d. %-22s %6.1f / %6.1f / %6.1f  %s%s" % (i, st["name"], st["p50"], st["p90"], st["max"], share, mark))
    print("最慢的一步:%s" % step_label(s["slowest"]))
    for n in s["notes"]:
        print("  - " + n)


# -- 压测期间的采集 ---------------------------------------------------------------------------------------

class Tracer:
    """fetch_boxes():/admin/fuyao 里压测工号的沙箱([{sandbox, user_id, state}]);platform 为 None 时不探测、不进沙箱。"""

    def __init__(self, fetch_boxes, platform=None, poll_s=1.0, do_exec=True,
                 envd_port=ENVD_PORT, oc_port=OPENCODE_PORT):
        self.fetch_boxes, self.platform, self.poll_s, self.do_exec = fetch_boxes, platform, poll_s, do_exec
        self.envd_port, self.oc_port = envd_port, oc_port
        self._lock, self._stop = threading.Lock(), threading.Event()
        self._boxes, self._latest, self._threads, self.errors = {}, None, [], {}
        self.go_at = self.go_wall = None

    # 时钟:压测开始那一刻(monotonic)与对应的墙上时钟
    def start(self, go_at):
        self.go_at = go_at
        self.go_wall = time.time() - (time.monotonic() - go_at)
        t = threading.Thread(target=self._poll, daemon=True)
        t.start()
        self._threads.append(t)

    def _now(self):
        return time.monotonic() - self.go_at

    def latest(self):
        with self._lock:
            return self._latest

    def live_counts(self):
        with self._lock:
            bs = list(self._boxes.values())
        return {"envd通": sum(1 for b in bs if b.get("envd") is not None),
                "opencode通": sum(1 for b in bs if b.get("oc") is not None)}

    def _poll(self):
        while self.go_at is not None and time.monotonic() < self.go_at:
            time.sleep(0.05)
        while not self._stop.is_set():
            try:
                self._observe(self.fetch_boxes(), self._now())
            except Exception as exc:  # noqa: BLE001 —— 采样失败只记下,不影响压测
                self._note("平台采样", exc)
            self._stop.wait(self.poll_s)

    def _observe(self, boxes, now):
        spawn = []
        with self._lock:
            self._latest = boxes
            for b in boxes:
                sid = b.get("sandbox")
                cur = self._boxes.get(sid)
                if cur is None:
                    cur = {"sandbox": sid, "user": b.get("user_id"), "seen": now}
                    spawn.append(sid)
                if b.get("state") == "Running" and cur.get("running") is None:
                    cur = dict(cur, running=now)
                self._boxes = dict(self._boxes, **{sid: cur})
        if self.platform is not None:
            for sid in spawn:
                t = threading.Thread(target=self._watch, args=(sid,), daemon=True)
                t.start()
                self._threads.append(t)

    def _set(self, sid, **kw):
        with self._lock:
            self._boxes = dict(self._boxes, **{sid: dict(self._boxes[sid], **kw)})

    def _note(self, what, exc):
        with self._lock:
            if what not in self.errors:
                self.errors = dict(self.errors, **{what: "%s: %s" % (type(exc).__name__, str(exc)[:160])})
                _err("  (逐台计时:%s失败,%s)" % (what, self.errors[what]))

    def _watch(self, sid):
        host = None
        while host is None and not self._stop.is_set():
            try:
                host = self.platform.address(sid)
            except Exception as exc:  # noqa: BLE001
                self._note("取沙箱地址", exc)
                self._stop.wait(RESOLVE_RETRY_S)
        if host is None:
            return
        self._set(sid, host=host)
        for key, check, port in (("envd", envd_up, self.envd_port), ("oc", opencode_up, self.oc_port)):
            while not self._stop.is_set() and not check(host, port):
                self._stop.wait(PROBE_S)
            if self._stop.is_set():
                return
            self._set(sid, **{key: self._now()})

    def stop(self, grace_s=1.5):
        """等探测把最后几台的「opencode 有应答」记上,再停。"""
        time.sleep(grace_s)
        self._stop.set()
        for t in self._threads:
            t.join(timeout=PROBE_TIMEOUT_S + 1)

    # -- 压完:进沙箱取启动器的时间戳 --
    def collect(self):
        with self._lock:
            targets = [b for b in self._boxes.values() if b.get("host")]
        if not (self.do_exec and targets):
            return
        with ThreadPoolExecutor(max_workers=EXEC_WORKERS) as ex:
            for sid, pts, note in ex.map(self._forensic, targets):
                self._set(sid, vm=pts, vm_note=note)

    def _forensic(self, box):
        t0 = time.time()
        try:
            code, out = envd_exec(box["host"], ["python3", "-c", VM_SCRIPT], port=self.envd_port)
            vm = json.loads(out.strip().splitlines()[-1]) if code == 0 and out.strip() else None
        except (OSError, ValueError) as exc:
            self._note("进沙箱取启动器时间", exc)
            return box["sandbox"], {}, "进沙箱取时间失败"
        if not isinstance(vm, dict):
            return box["sandbox"], {}, "沙箱里的脚本退出码 %s" % code
        pts, note = vm_points(vm, (t0 + time.time()) / 2.0, self.go_wall)
        return box["sandbox"], pts, note

    # -- 与每人的结果合起来 --
    def rows(self, records):
        with self._lock:
            boxes = list(self._boxes.values())
        mine = {}
        for b in sorted(boxes, key=lambda b: b["seen"]):
            mine.setdefault(b["user"], b)                  # 同一人多台(重复建出又删掉的)认最早那台
        out = []
        for r in records:
            b = mine.get(r["user"])
            if b is None or r.get("ready_at_s") is None:
                continue
            pts = dict({k: b.get(k) for k in ("seen", "running", "envd", "oc")},
                       req=request_at(r, b["seen"], self.poll_s), ready=r.get("ready_at_s"), **(b.get("vm") or {}))
            out.append({"user": r["user"], "sandbox": b["sandbox"], "host": b.get("host") or "",
                        "points": pts, "steps": chain(pts), "note": b.get("vm_note") or ""})
        return out


def request_at(rec, seen, poll_s):
    """建出这台沙箱的是哪一次请求:平台列表里第一次看到它之前(放宽一个采样间隔)发出的最后一次。
    前面几次连不上 / 被重置的不算 —— 它们没到网关,算进去会把客户端重连的时间记成平台建沙箱。"""
    starts = rec.get("starts") or ([rec["enter_at_s"]] if rec.get("enter_at_s") is not None else [])
    before = [s for s in starts if s <= seen + poll_s]
    return max(before) if before else (starts[0] if starts else None)


def write_csv(path, rows):
    import csv
    keys = [k for k, _, _, _ in STEPS]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["user", "sandbox", "host"] + ["t_" + p for p in POINTS] + ["步骤(秒)", "说明"] + keys)
        for r in rows:
            d = dict(r["steps"])
            w.writerow([r["user"], r["sandbox"], r["host"]] +
                       ["" if r["points"].get(p) is None else round(r["points"][p], 2) for p in POINTS] +
                       ["; ".join("%s %.1f" % (step_label(k), v) for k, v in r["steps"]), r["note"]] +
                       ["" if d.get(k) is None else d[k] for k in keys])
