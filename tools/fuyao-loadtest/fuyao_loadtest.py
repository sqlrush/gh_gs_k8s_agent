#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fuyao 模式压测:模拟 N 个人(默认 200)同时登录,并各自建一台诊断沙箱。

只用标准库,Python 3.6+。四个子命令,按顺序用:
  prepare   给压测工号建占位 Secret grmp-token-<工号>(网关建沙箱前要查它,缺了回「您的环境尚未开通」)
  run       N 个虚拟用户同时(或按 --ramp 错开)登录、进入环境,记录每人的耗时、请求轨迹与结果
  status    看压测工号的沙箱各状态台数(--list 逐台列出)
  cleanup   删压测工号的沙箱(经 /admin/fuyao/delete),再删占位 Secret 与网关生成的 pod-auth-<工号>

完整用法、在集群里起压测 Pod 的做法与结果判读见《Fuyao压测手册》(docs/Fuyao压测手册.md)。

「登录」的模拟方式:直接带上游 SSO 注入的身份头(默认 X-Agent-User)+ 信任密钥头 X-Agent-Trust 访问网关,
跳过真实的 SSO / 短信登录页。所以压测机要能直连网关 Service(集群内 Pod、节点上,或能到网关的跳板机)。

密钥只从环境变量读,不进命令行、不打印:
  GSDB_LT_TRUST_SECRET   网关的 GATEWAY_TRUST_SECRET;网关按来源网段(GATEWAY_TRUST_CIDRS)信任压测机时可不设
  GSDB_LT_ADMIN_TOKEN    网关的 GATEWAY_ADMIN_TOKEN;status / cleanup 必需,run 用它采样平台台数、逐台计时(可不设)

逐台分步计时(run 默认开,见同目录的 fuyao_trace.py):把每台沙箱从发出请求到拿到 200 拆成 9 步,压完列出每步耗时、
点名最慢的一步。要探测沙箱、进沙箱取启动器时间,还需要 GSDB_LT_FUYAO_API(网关的 FUYAO_API)。
"""
import argparse
import csv
import http.client
import json
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import Counter, namedtuple
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import fuyao_trace                              # 逐台分步计时;没拷过来也能压,只是不拆分步
except ImportError:                                 # pragma: no cover
    fuyao_trace = None

USER_ID_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,52}[a-z0-9])?$")    # 与 gateway/identity.py 同一条规则
PREFIX_RE = re.compile(r"^[a-z][a-z0-9]{1,20}-$")                   # 字母开头、以 - 结尾:不会与真实工号撞
LABEL_KEY = "gsdb-loadtest"
ENV_TRUST, ENV_ADMIN, ENV_GATEWAY = "GSDB_LT_TRUST_SECRET", "GSDB_LT_ADMIN_TOKEN", "GSDB_LT_GATEWAY"
PLACEHOLDER_TOKEN = "loadtest-placeholder-not-a-real-token"
DEFAULT_GATEWAY = "http://gateway.gaussdb-agent.svc"
TRUST_HEADER = "X-Agent-Trust"
ADMIN_TIMEOUT_S = 200          # 不强删时网关要先在沙箱里收尾回写(启动器上限 150 秒)
KUBECTL_CHUNK = 50

OK, FULL, PREPARING, NOT_OPENED = "成功", "满员排队超时", "准备超时", "未开通"
AUTH, PREP_FAIL, CONN, CHECK_FAIL, OTHER = "身份校验失败", "环境准备失败", "连接失败", "进入后接口失败", "其他错误"
OUTCOMES = (OK, FULL, PREPARING, NOT_OPENED, AUTH, PREP_FAIL, CONN, CHECK_FAIL, OTHER)
WAIT_TOKENS = ("503满", "503备", "503停", "503")

Resp = namedtuple("Resp", "status headers body connect_s total_s")
Step = namedtuple("Step", "token outcome wait_s is_error total_s connect_s detail")
CSV_FIELDS = ("user", "outcome", "start_s", "enter_at_s", "login_status", "login_ms", "ready_s", "ready_at_s",
              "first_req_s", "attempts", "errors", "max_connect_ms", "check_status", "check_ms", "trail", "detail")


def die(msg):
    print("错误:" + msg, file=sys.stderr)
    sys.exit(2)


# -- 网关 HTTP ---------------------------------------------------------------------------------------

class Gateway:
    def __init__(self, base, timeout_s, insecure, user_header, trust_secret, admin_token):
        u = urllib.parse.urlsplit(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            die("网关地址要写成 http(s)://主机[:端口],收到 %r" % base)
        self.base, self.scheme, self.host = base, u.scheme, u.hostname
        self.port = u.port or (443 if u.scheme == "https" else 80)
        self.root = u.path.rstrip("/")
        self.timeout_s = timeout_s
        self.ctx = ssl._create_unverified_context() if (insecure and u.scheme == "https") else None
        self.user_header, self.trust_secret, self.admin_token = user_header, trust_secret, admin_token

    def _conn(self, timeout_s):
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=timeout_s, context=self.ctx)
        return http.client.HTTPConnection(self.host, self.port, timeout=timeout_s)

    def request(self, method, path, headers, body=None, timeout_s=None):
        """每个请求一条新连接(像浏览器首开),分开计建连耗时与总耗时。异常原样抛给调用方分类。"""
        conn = self._conn(timeout_s or self.timeout_s)
        t0 = time.monotonic()
        try:
            conn.connect()
            t1 = time.monotonic()
            conn.request(method, self.root + path, body=body, headers=headers)
            r = conn.getresponse()
            data = r.read()
            hdrs = {k.lower(): v for k, v in r.getheaders()}
            return Resp(r.status, hdrs, data, t1 - t0, time.monotonic() - t0)
        finally:
            conn.close()

    def user_headers(self, uid, accept="application/json"):
        h = {self.user_header: uid, "Accept": accept, "User-Agent": "gsdb-loadtest/1"}
        if self.trust_secret:
            h[TRUST_HEADER] = self.trust_secret
        return h

    def admin(self, method, path, doc=None, timeout_s=ADMIN_TIMEOUT_S):
        if not self.admin_token:
            raise RuntimeError("没有设环境变量 %s,调不了运维接口" % ENV_ADMIN)
        h = {"X-Admin-Token": self.admin_token, "Accept": "application/json"}
        body = None
        if doc is not None:
            body, h["Content-Type"] = json.dumps(doc).encode("utf-8"), "application/json"
        r = self.request(method, path, h, body, timeout_s=timeout_s)
        return r.status, _json_or(r.body, {"raw": _text(r.body, 300)})


def _text(body, limit=200):
    return body.decode("utf-8", "replace").strip().replace("\n", " ")[:limit]


def _json_or(body, default):
    try:
        return json.loads(body.decode("utf-8") or "null")
    except ValueError:
        return default


def fuyao_boxes(gw, ours, timeout_s=ADMIN_TIMEOUT_S):
    """/admin/fuyao 列出的沙箱里,工号严格匹配「前缀+数字」的那些。"""
    code, doc = gw.admin("GET", "/admin/fuyao", timeout_s=timeout_s)
    if code != 200 or not isinstance(doc, dict) or doc.get("mode") != "fuyao":
        raise RuntimeError("GET /admin/fuyao 回 %d:%s(网关不是 Fuyao 模式,或运维令牌不对)" % (code, str(doc)[:200]))
    return [b for b in doc.get("sandboxes") or [] if ours.fullmatch(b.get("user_id") or "")]


# -- 单个虚拟用户 -------------------------------------------------------------------------------------

def classify(r):
    """网关应答 → (记号, 终态结果)。终态为 None 表示还要等 / 重试。按 gateway/server.py 的应答写。"""
    s = r.status
    if 200 <= s < 400:
        return str(s), OK
    if s in (401, 403):
        return str(s), AUTH
    if s != 503:
        return str(s), (None if s >= 500 else OTHER)
    text = r.body.decode("utf-8", "replace")
    doc = _json_or(r.body, None)
    if isinstance(doc, dict) and doc.get("reason") == "waiting":
        return ("503满" if "人数已满" in (doc.get("error") or "") else "503备"), None
    if isinstance(doc, dict) and doc.get("reason") == "not_active":
        return "503停", None
    if "尚未开通" in text:
        return "503未开通", NOT_OPENED
    return ("503满" if "人数已满" in text else "503"), None


def retry_wait(r, opts):
    if opts.retry_wait is not None:
        return opts.retry_wait
    try:
        return max(1.0, float(r.headers.get("retry-after", "")))
    except ValueError:
        return 5.0


def enter_once(gw, uid, opts):
    t = time.monotonic()
    try:
        r = gw.request("GET", opts.enter_path, gw.user_headers(uid))
    except (OSError, http.client.HTTPException) as exc:
        timed_out = isinstance(exc, socket.timeout)
        token = "读超时" if timed_out else "连接异常"
        detail = ("%d 秒内没有回应" % opts.timeout) if timed_out else "%s: %s" % (type(exc).__name__, exc)
        return Step(token, None, opts.error_wait, True, time.monotonic() - t, None, detail[:200])
    token, outcome = classify(r)
    is_error = outcome is None and token not in WAIT_TOKENS
    wait = opts.error_wait if is_error else retry_wait(r, opts)
    detail = "" if outcome == OK else _text(r.body)
    return Step(token, outcome, wait, is_error, r.total_s, r.connect_s, detail)


def timeout_outcome(token):
    if token == "503满":
        return FULL
    if token in WAIT_TOKENS:
        return PREPARING
    return PREP_FAIL if token[:1] == "5" else CONN


def do_enter(gw, uid, opts, board, deadline):
    """反复请求进入环境,按 Retry-After 等,直到就绪 / 终态 / 超过个人时限 / 错误次数用完。"""
    tokens, errors, first_s, max_conn, detail, starts = [], 0, None, None, "", []
    begin = time.monotonic()
    while True:
        starts = starts + [time.monotonic()]
        step = enter_once(gw, uid, opts)
        tokens = tokens + [step.token]
        first_s = step.total_s if first_s is None else first_s
        if step.connect_s is not None:
            max_conn = step.connect_s if max_conn is None else max(max_conn, step.connect_s)
        detail = step.detail or detail
        outcome = step.outcome
        errors += 1 if step.is_error else 0
        now = time.monotonic()
        if outcome is None and step.is_error and errors >= opts.max_errors:
            outcome = timeout_outcome(step.token)
        elif outcome is None and now >= deadline:
            outcome = timeout_outcome(step.token)
        if outcome is not None:
            return {"outcome": outcome, "tokens": tokens, "errors": errors, "first_req_s": first_s, "starts": starts,
                    "max_connect_s": max_conn, "ready_s": (now - begin) if outcome == OK else None,
                    "detail": "" if outcome == OK else detail}
        board.set(uid, "满员排队" if step.token == "503满" else "建环境")
        time.sleep(max(0.0, min(step.wait_s, deadline - now)))


def do_get(gw, uid, path):
    """一次性请求:(状态码或 None, 毫秒, 说明)。"""
    t = time.monotonic()
    try:
        r = gw.request("GET", path, gw.user_headers(uid))
    except (OSError, http.client.HTTPException) as exc:
        return None, (time.monotonic() - t) * 1000, "%s: %s" % (type(exc).__name__, exc)
    if r.status == 200 and path.startswith("/dash/api/me"):
        got = (_json_or(r.body, {}) or {}).get("user_id")
        if got != uid:
            return r.status, r.total_s * 1000, "网关认出的工号是 %r,不是 %r" % (got, uid)
    return r.status, r.total_s * 1000, "" if r.status == 200 else _text(r.body)


def user_flow(gw, uid, opts, go_at, offset, board):
    _sleep_until(go_at + offset)
    t_start = time.monotonic()
    board.set(uid, "登录")
    st, ms, why = do_get(gw, uid, "/dash/api/me")
    base = {"user": uid, "start_s": t_start - go_at, "login_status": st, "login_ms": ms}
    if st != 200 or why:
        board.set(uid, "失败")
        outcome = AUTH if st in (401, 403) or (st == 200 and why) else (CONN if st is None else OTHER)
        return dict(base, outcome=outcome, tokens=["登录%s" % (st or "异常")], errors=1, detail=why)
    board.set(uid, "建环境")
    ent = do_enter(gw, uid, opts, board, deadline=t_start + opts.deadline)
    starts = [s - go_at for s in ent["starts"]]          # 每次「进入环境」请求发出的时刻(逐台计时找建出沙箱的那一次)
    rec = dict(base, **dict(ent, starts=starts, enter_at_s=starts[0]))
    if ent["outcome"] == OK:
        rec = dict(rec, ready_at_s=time.monotonic() - go_at)
        cst, cms, cwhy = do_get(gw, uid, opts.check_path) if opts.check_path else (200, 0.0, "")
        rec = dict(rec, check_status=cst, check_ms=cms)
        if cst != 200:
            rec = dict(rec, outcome=CHECK_FAIL, detail=cwhy)
    board.set(uid, "成功" if rec["outcome"] == OK else "失败")
    return rec


def _sleep_until(t):
    left = t - time.monotonic()
    if left > 0:
        time.sleep(left)


class Board:
    """各虚拟用户当前所处阶段(给进度行与时间线用)。"""

    def __init__(self, ids):
        self._phase = {u: "待开始" for u in ids}
        self._lock = threading.Lock()

    def set(self, uid, phase):
        with self._lock:
            self._phase = dict(self._phase, **{uid: phase})

    def counts(self):
        with self._lock:
            return Counter(self._phase.values())

    def size(self):
        with self._lock:
            return len(self._phase)


# -- run:并发、采样、汇总 ------------------------------------------------------------------------------

def monitor(gw, opts, board, go_at, stop, sink, ours, tracer=None):
    _sleep_until(go_at)                              # 起跑前不采样(时间线从 0 开始)
    while not stop.wait(opts.poll):
        row = {"t_s": round(time.monotonic() - go_at, 1)}
        row.update(board.counts())
        if gw.admin_token:
            try:
                # 逐台计时每秒都在采平台,这里直接用它最近一次的结果,不再多打一份
                boxes = tracer.latest() if tracer is not None and tracer.latest() is not None else \
                    fuyao_boxes(gw, ours, timeout_s=30)
                row.update({"平台_" + k: v for k, v in Counter(b.get("state") or "?" for b in boxes).items()})
            except (OSError, http.client.HTTPException, RuntimeError) as exc:
                row["平台_采样失败"] = 1
                print("  (平台台数采样失败:%s)" % str(exc)[:160], file=sys.stderr)
        if tracer is not None and tracer.platform is not None:
            row.update({"沙箱_" + k: v for k, v in tracer.live_counts().items()})
        sink.append(row)
        print(progress_line(row, board.size()), file=sys.stderr, flush=True)


def progress_line(row, n):
    phases = "  ".join("%s %d" % (k, row[k]) for k in ("登录", "建环境", "满员排队", "成功", "失败") if row.get(k))
    plat = "  ".join("%s %d" % (k[3:], v) for k, v in sorted(row.items()) if k.startswith("平台_"))
    probe = "  ".join("%s %d" % (k[3:], v) for k, v in sorted(row.items()) if k.startswith("沙箱_"))
    return "[%6.1fs] %d 人 | %s%s%s" % (row["t_s"], n, phases or "-", (" | 平台:" + plat) if plat else "",
                                        (" | 探测:" + probe) if probe else "")


def pct(values, p):
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    return xs[max(0, min(len(xs) - 1, int(math.ceil(p / 100.0 * len(xs))) - 1))]


def dist(values, scale=1.0, nd=1):
    xs = [v * scale for v in values if v is not None]
    if not xs:
        return None
    return dict({k: round(pct(xs, p), nd) for k, p in (("p50", 50), ("p90", 90), ("p99", 99))},
                max=round(max(xs), nd), n=len(xs))


def summarize(records, timeline, meta):
    ok = [r for r in records if r["outcome"] == OK]
    ready_at = [r["ready_at_s"] for r in ok]
    span = (max(ready_at) - min(ready_at)) if len(ready_at) > 1 else 0.0
    peak = {}
    for row in timeline:
        for k, v in row.items():
            if k.startswith("平台_"):
                peak = dict(peak, **{k[3:]: max(v, peak.get(k[3:], 0))})
    return dict(meta, outcomes={k: v for k, v in Counter(r["outcome"] for r in records).items()},
                login_ms=dist([r["login_ms"] for r in records if r["login_status"] == 200], nd=0),
                ready_s=dist([r["ready_s"] for r in ok]),
                first_request_s=dist([r.get("first_req_s") for r in records]),
                connect_ms=dist([r.get("max_connect_s") for r in records], scale=1000, nd=0),
                attempts=dist([len(r["tokens"]) for r in records], nd=0),
                first_ready_at_s=round(min(ready_at), 1) if ready_at else None,
                last_ready_at_s=round(max(ready_at), 1) if ready_at else None,
                ready_per_min=round(len(ok) / (span / 60.0), 1) if span > 0 else None,
                responses=dict(Counter(t for r in records for t in r["tokens"]).most_common()),
                platform_peak=peak)


def fmt_dist(d, unit):
    if not d:
        return "无数据"
    return "p50 %s / p90 %s / p99 %s / 最大 %s %s(%d 个样本)" % (d["p50"], d["p90"], d["p99"], d["max"], unit, d["n"])


def print_summary(s):
    print("\n==== 压测结果:%d 人,前缀 %s,网关 %s,总耗时 %.0f 秒 ====" % (s["users"], s["prefix"], s["gateway"],
                                                                 s["elapsed_s"]))
    print("结果分布:" + " | ".join("%s %d" % (k, s["outcomes"][k]) for k in OUTCOMES if k in s["outcomes"]))
    print("登录(/dash/api/me):" + fmt_dist(s["login_ms"], "ms"))
    print("进入环境(成功者,从首个请求到就绪):" + fmt_dist(s["ready_s"], "秒"))
    print("首个请求阻塞时长(网关在一个请求里建沙箱 + 启动):" + fmt_dist(s["first_request_s"], "秒"))
    print("建连耗时(每人最大值):" + fmt_dist(s["connect_ms"], "ms"))
    print("每人请求次数:" + fmt_dist(s["attempts"], "次"))
    if s["first_ready_at_s"] is not None:
        print("第一台就绪 t=%s 秒,最后一台就绪 t=%s 秒,就绪速率约 %s 台/分钟" % (
            s["first_ready_at_s"], s["last_ready_at_s"], s["ready_per_min"] or "-"))
    print("网关应答分布:" + ", ".join("%s×%d" % kv for kv in s["responses"].items()))
    if s["platform_peak"]:
        print("平台台数峰值(压测工号):" + ", ".join("%s %d" % kv for kv in sorted(s["platform_peak"].items())))


def write_outputs(out, records, timeline, summary):
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "users.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in records:
            w.writerow(csv_row(r))
    keys = ["t_s"] + sorted({k for row in timeline for k in row if k != "t_s"})
    with open(os.path.join(out, "timeline.csv"), "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys, restval=0)
        w.writeheader()
        w.writerows(timeline)
    with open(os.path.join(out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)


def csv_row(r):
    r2 = lambda v, k=1: None if v is None else round(v, k)          # noqa: E731
    return dict(r, start_s=r2(r.get("start_s"), 2), enter_at_s=r2(r.get("enter_at_s"), 2),
                login_ms=r2(r.get("login_ms"), 0), ready_s=r2(r.get("ready_s")), ready_at_s=r2(r.get("ready_at_s")),
                first_req_s=r2(r.get("first_req_s")),
                attempts=len(r["tokens"]), max_connect_ms=r2((r.get("max_connect_s") or 0) * 1000, 0),
                check_ms=r2(r.get("check_ms"), 0), trail=compress(r["tokens"]))


def compress(tokens):
    runs = []
    for t in tokens:
        runs = runs[:-1] + [(t, runs[-1][1] + 1)] if runs and runs[-1][0] == t else runs + [(t, 1)]
    return " > ".join(t if n == 1 else "%s×%d" % (t, n) for t, n in runs)


def cmd_run(opts, gw, ids, ours):
    try:
        hz = gw.request("GET", "/healthz", {"Accept": "application/json"}, timeout_s=10)
    except (OSError, http.client.HTTPException) as exc:
        die("连不上网关 %s:%s" % (gw.base, exc))
    if hz.status != 200:
        die("网关 /healthz 回 %d:%s" % (hz.status, _text(hz.body)))
    left = _leftovers(gw, ours)
    raise_nofile(len(ids) + 64)
    confirm(opts, ["压测目标:%s" % gw.base, "虚拟用户:%d 人(%s … %s),%s" % (
        len(ids), ids[0], ids[-1], "同时开始" if opts.ramp <= 0 else "在 %g 秒内错开开始" % opts.ramp),
        "每人时限 %d 秒,单请求超时 %d 秒,%s" % (opts.deadline, opts.timeout,
                                       "按网关的 Retry-After 重试" if opts.retry_wait is None else
                                       "每 %g 秒重试" % opts.retry_wait),
        "信任方式:%s;平台台数采样:%s" % ("共享密钥(%s)" % ENV_TRUST if gw.trust_secret else "来源网段(未设密钥)",
                                   "开" if gw.admin_token else "关(没设 %s)" % ENV_ADMIN),
        trace_line(opts, gw), left, "注意:每人会真的建一台沙箱(占平台沙箱组名额);结束后请跑 cleanup。"])
    return execute_run(opts, gw, ids, ours)


def make_tracer(opts, gw, ours):
    if fuyao_trace is None or opts.no_trace or not gw.admin_token:
        return None
    try:
        platform = fuyao_trace.Platform.from_env()
    except ValueError as exc:
        die(str(exc))
    return fuyao_trace.Tracer(lambda: fuyao_boxes(gw, ours, timeout_s=30), platform, poll_s=opts.trace_poll,
                              do_exec=not opts.no_trace_exec, envd_port=opts.trace_envd_port,
                              oc_port=opts.trace_opencode_port)


def trace_line(opts, gw):
    if fuyao_trace is None:
        return "逐台计时:关(同目录没有 fuyao_trace.py)"
    if opts.no_trace or not gw.admin_token:
        return "逐台计时:关(%s)" % ("--no-trace" if opts.no_trace else "没设 %s" % ENV_ADMIN)
    if not os.environ.get(fuyao_trace.ENV_API):
        return ("逐台计时:只记平台状态(没设 %s,不探测沙箱、不拆启动器各步)" % fuyao_trace.ENV_API)
    return "逐台计时:开(每 %g 秒采平台;探测 envd / opencode 端口;%s)" % (
        opts.trace_poll, "压完经 envd 只读查看每台压测沙箱里启动器的文件时间" if not opts.no_trace_exec
        else "--no-trace-exec:不进沙箱,启动器各步合并")


def finish_trace(tracer, records, out):
    """压完:停采集、进沙箱取启动器时间,与每人的结果合起来,写 trace.csv,返回分步汇总。"""
    if tracer is None:
        return None
    tracer.stop()
    tracer.collect()
    rows = tracer.rows(records)
    fuyao_trace.write_csv(os.path.join(out, "trace.csv"), rows)
    steps = fuyao_trace.summarize_steps(rows)
    return dict(steps, errors=dict(tracer.errors))


def execute_run(opts, gw, ids, ours):
    out = opts.out or time.strftime("fuyao-loadtest-%Y%m%d-%H%M%S")
    os.makedirs(out, exist_ok=True)
    board, timeline, stop = Board(ids), [], threading.Event()
    go_at = time.monotonic() + 2.0                       # 给 N 个线程留出起跑时间,再一起出发
    tracer = make_tracer(opts, gw, ours)
    if tracer is not None:
        tracer.start(go_at)
    mon = threading.Thread(target=monitor, args=(gw, opts, board, go_at, stop, timeline, ours, tracer), daemon=True)
    mon.start()
    step = opts.ramp / len(ids) if opts.ramp > 0 else 0.0
    with ThreadPoolExecutor(max_workers=len(ids)) as ex:
        futs = [ex.submit(user_flow, gw, uid, opts, go_at, i * step, board) for i, uid in enumerate(ids)]
        records = [f.result() for f in futs]
    elapsed = time.monotonic() - go_at
    stop.set()
    mon.join(timeout=35)
    meta = {"users": len(ids), "prefix": opts.prefix, "gateway": gw.base, "elapsed_s": round(elapsed, 1),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "ramp_s": opts.ramp, "deadline_s": opts.deadline}
    steps = finish_trace(tracer, records, out)
    summary = dict(summarize(records, timeline, meta), steps=steps)
    write_outputs(out, records, timeline, summary)
    print_summary(summary)
    if steps:
        fuyao_trace.print_steps(steps)
        for what, why in sorted(steps["errors"].items()):
            print("  (逐台计时:%s失败过,%s)" % (what, why))
    print("明细:%s/users.csv、timeline.csv、summary.json%s" % (out, "、trace.csv(逐台每一步)" if steps else ""))
    print("收尾:python3 %s cleanup --prefix %s --users %d" % (__file__, opts.prefix, len(ids)))
    return 0 if summary["outcomes"].get(OK, 0) == len(ids) else 1


def _leftovers(gw, ours):
    if not gw.admin_token:
        return "遗留沙箱:没设 %s,未检查" % ENV_ADMIN
    try:
        n = len(fuyao_boxes(gw, ours, timeout_s=60))
    except (OSError, http.client.HTTPException, RuntimeError) as exc:
        die("查遗留沙箱失败:%s" % exc)
    return ("遗留沙箱:无" if n == 0 else
            "⚠ 遗留沙箱:前缀下已有 %d 台,这些人这次会复用 / 恢复旧沙箱而不是新建,建议先 cleanup" % n)


def raise_nofile(need):
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < need:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(need * 2, hard), hard))
    except (ImportError, ValueError, OSError) as exc:
        print("提示:没能调高文件句柄上限(%s),人数多时可能报 Too many open files" % exc, file=sys.stderr)


# -- status / cleanup --------------------------------------------------------------------------------

def cmd_status(opts, gw, ours):
    boxes = fuyao_boxes(gw, ours)
    print("前缀 %s 的沙箱:%d 台;" % (opts.prefix, len(boxes)) +
          ", ".join("%s %d" % kv for kv in sorted(Counter(b.get("state") or "?" for b in boxes).items())))
    if opts.list:
        for b in sorted(boxes, key=lambda b: b.get("user_id") or ""):
            print("  %-16s %-24s %-10s %s" % (b.get("user_id"), b.get("sandbox"), b.get("state"), b.get("kind")))
    return 0


def delete_box(gw, box, force):
    try:
        code, doc = gw.admin("POST", "/admin/fuyao/delete", {"sandbox": box["sandbox"], "force": force})
    except (OSError, http.client.HTTPException) as exc:
        return box, None, "%s: %s" % (type(exc).__name__, exc)
    return box, code, "" if code == 200 else str(doc.get("error") if isinstance(doc, dict) else doc)[:200]


def cmd_cleanup(opts, gw, ids, ours):
    """先删沙箱(经网关运维接口),全部删掉后再删 Secret / NAS 目录(经 kubectl)。
    --secrets-only 不连网关、只做后半段;--keep-secrets 只做前半段(压测 Pod 里没有 kubectl 时)。"""
    boxes = [] if opts.secrets_only else fuyao_boxes(gw, ours)
    users = sorted(set(ids) | {b["user_id"] for b in boxes})
    kube_part = opts.purge_nas or not opts.keep_secrets
    confirm(opts, cleanup_plan(opts, gw, boxes, users))
    if not opts.secrets_only and not delete_boxes(opts, gw, ours, boxes):
        return 1
    if kube_part:
        cleanup_kube(opts, Kubectl(opts), users)
    return 0


def cleanup_plan(opts, gw, boxes, users):
    where = "只清 Secret / NAS,不连网关" if opts.secrets_only else "网关 %s" % gw.base
    return ["清理目标:%s,前缀 %s(只认工号完全匹配 %s<数字> 的)" % (where, opts.prefix, opts.prefix),
            "沙箱:%s" % ("不处理(请确认已在能连网关的地方删完)" if opts.secrets_only else "%d 台,%s" % (
                len(boxes), "强删(不等收尾回写)" if opts.force else "先收尾回写再删")),
            "Secret:%s" % ("保留" if opts.keep_secrets else "删带标签 %s=%s 的 grmp-token-*,及 %d 个 pod-auth-<工号>"
                           % (LABEL_KEY, label_value(opts.prefix), len(users))),
            "NAS:%s" % ("删 %s 下这 %d 个人的目录" % (opts.nas_root + "/users", len(users))
                        if opts.purge_nas else "不动(用户目录留在 NAS 上)")]


def delete_boxes(opts, gw, ours, boxes):
    with ThreadPoolExecutor(max_workers=max(1, opts.concurrency)) as ex:
        results = list(ex.map(lambda b: delete_box(gw, b, opts.force), boxes))
    bad = [(b, c, why) for b, c, why in results if c != 200]
    print("沙箱:删掉 %d 台,失败 %d 台" % (len(results) - len(bad), len(bad)))
    for b, c, why in bad[:20]:
        print("  %s(%s)回 %s:%s" % (b["sandbox"], b["user_id"], c, why))
    remain = fuyao_boxes(gw, ours)
    if remain:
        print("⚠ 还剩 %d 台沙箱;没回写成功的可加 --force 再跑一次。Secret 与 NAS 先不动。" % len(remain))
        return False
    return True


def cleanup_kube(opts, kc, users):
    if not opts.keep_secrets:
        kc.delete("secrets", sorted(kc.names("secrets", "%s=%s" % (LABEL_KEY, label_value(opts.prefix)))))
        kc.delete("secrets", ["pod-auth-%s" % u for u in users])
        print("Secret:已删压测用的 grmp-token-* 与 pod-auth-*")
    if opts.purge_nas:
        for chunk in _chunks(["%s/users/%s" % (opts.nas_root, u) for u in users], KUBECTL_CHUNK):
            kc.run(["exec", opts.statesvc, "--", "rm", "-rf", "--"] + chunk)
        print("NAS:已删 %d 个压测用户目录" % len(users))


# -- prepare 与 kubectl -------------------------------------------------------------------------------

class Kubectl:
    def __init__(self, opts):
        self.base = [opts.kubectl] + (["--context", opts.context] if opts.context else []) + ["-n", opts.namespace]

    def run(self, args, stdin=None):
        try:
            p = subprocess.run(self.base + args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               universal_newlines=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            die("执行 kubectl 失败:%s" % exc)
        if p.returncode != 0:
            die("kubectl %s 失败(退出码 %d):%s" % (" ".join(args[:2]), p.returncode, p.stderr.strip()[-400:]))
        return p.stdout

    def names(self, kind, selector=""):
        out = self.run(["get", kind, "-o", "name"] + (["-l", selector] if selector else []))
        return {line.split("/", 1)[1] for line in out.split() if "/" in line}

    def delete(self, kind, names):
        for chunk in _chunks(list(names), KUBECTL_CHUNK):
            self.run(["delete", kind, "--ignore-not-found", "--wait=false"] + chunk)


def _chunks(xs, n):
    return [xs[i:i + n] for i in range(0, len(xs), n)]


def label_value(prefix):
    return prefix.rstrip("-")


def grmp_manifest(names, namespace, prefix):
    item = lambda n: {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",           # noqa: E731
                      "metadata": {"name": n, "namespace": namespace, "labels": {LABEL_KEY: label_value(prefix)}},
                      "stringData": {"GRMP_AUTH_TOKEN": PLACEHOLDER_TOKEN}}
    return {"apiVersion": "v1", "kind": "List", "items": [item(n) for n in names]}


def cmd_prepare(opts, ids):
    kc = Kubectl(opts)
    wanted = {"grmp-token-" + u for u in ids}
    existing = kc.names("secrets")
    mine = kc.names("secrets", "%s=%s" % (LABEL_KEY, label_value(opts.prefix)))
    clash = sorted((wanted & existing) - mine)
    if clash:
        die("这些 Secret 已存在且不是压测建的,不覆盖:%s;请换 --prefix" % ", ".join(clash[:10]))
    missing = sorted(wanted - existing)
    confirm(opts, ["命名空间 %s:要建 %d 个占位 Secret grmp-token-<工号>(已有 %d 个)" % (
        opts.namespace, len(missing), len(wanted) - len(missing)),
        "内容是占位令牌,只让网关放行建沙箱;压测用户真去调 GRMP 中间件会鉴权失败(本压测不涉及)"])
    for chunk in _chunks(missing, KUBECTL_CHUNK * 4):
        kc.run(["create", "-f", "-"], stdin=json.dumps(grmp_manifest(chunk, opts.namespace, opts.prefix)))
    print("已就绪:%d 个占位 Secret(标签 %s=%s)" % (len(wanted), LABEL_KEY, label_value(opts.prefix)))
    return 0


# -- 入口 ---------------------------------------------------------------------------------------------

def confirm(opts, lines):
    print("\n".join(line for line in lines if line))
    if opts.yes:
        return
    if not sys.stdin.isatty():
        die("非交互运行请加 --yes")
    if input("确认执行?输入 yes 继续:").strip().lower() != "yes":
        die("已取消")


def user_ids(prefix, start, n):
    width = max(3, len(str(start + n - 1)))
    ids = ["%s%0*d" % (prefix, width, i) for i in range(start, start + n)]
    bad = [u for u in ids if not USER_ID_RE.match(u)]
    if bad:
        die("生成的工号不合网关规则:%s" % ", ".join(bad[:5]))
    return ids


def parse_args(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--gateway", default=os.environ.get(ENV_GATEWAY) or DEFAULT_GATEWAY,
                        help="网关地址(默认 $%s 或 %s)" % (ENV_GATEWAY, DEFAULT_GATEWAY))
    common.add_argument("--prefix", default="loadtest-", help="压测工号前缀,字母开头、以 - 结尾(默认 loadtest-)")
    common.add_argument("--users", type=int, default=200, help="人数(默认 200)")
    common.add_argument("--start", type=int, default=1, help="起始编号(默认 1)")
    common.add_argument("--user-header", default="X-Agent-User", help="身份头,与网关 GATEWAY_USER_HEADER 一致")
    common.add_argument("--insecure", action="store_true", help="https 时不校验证书")
    common.add_argument("--yes", action="store_true", help="不再交互确认")
    kube = argparse.ArgumentParser(add_help=False)
    kube.add_argument("--kubectl", default="kubectl")
    kube.add_argument("--context", default="", help="kubectl 上下文(默认当前)")
    kube.add_argument("--namespace", default="gaussdb-agent")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("prepare", parents=[common, kube], help="建占位 Secret grmp-token-<工号>")
    r = sub.add_parser("run", parents=[common], help="并发登录并建沙箱")
    r.add_argument("--ramp", type=float, default=0.0, help="在多少秒内错开开始(默认 0 = 同时)")
    r.add_argument("--deadline", type=int, default=900, help="每人最多等多久进到环境(秒,默认 900)")
    r.add_argument("--timeout", type=int, default=240, help="单个请求读超时(秒,默认 240;网关一个请求可能阻塞到建好)")
    r.add_argument("--enter-path", default="/", help="进入环境的请求路径(默认 /,即打开对话页)")
    r.add_argument("--check-path", default="/session", help="进入后再验一次的 opencode 接口(空串 = 不验)")
    r.add_argument("--retry-wait", type=float, default=None, help="等待时的重试间隔(默认按网关 Retry-After)")
    r.add_argument("--error-wait", type=float, default=5.0, help="出错后隔多久重试(秒)")
    r.add_argument("--max-errors", type=int, default=5, help="每人最多容忍几次错误应答 / 连接异常")
    r.add_argument("--poll", type=float, default=10.0, help="进度与平台台数采样间隔(秒)")
    r.add_argument("--out", default="", help="明细输出目录(默认 ./fuyao-loadtest-<时间>)")
    r.add_argument("--no-trace", action="store_true", help="不做逐台分步计时")
    r.add_argument("--no-trace-exec", action="store_true", help="逐台计时但压完不进沙箱(启动器各步合并成一步)")
    r.add_argument("--trace-poll", type=float, default=1.0, help="逐台计时采平台状态的间隔(秒,默认 1)")
    r.add_argument("--trace-envd-port", type=int, default=49983, help=argparse.SUPPRESS)
    r.add_argument("--trace-opencode-port", type=int, default=4096, help=argparse.SUPPRESS)
    s = sub.add_parser("status", parents=[common], help="看压测工号的沙箱状态")
    s.add_argument("--list", action="store_true", help="逐台列出")
    c = sub.add_parser("cleanup", parents=[common, kube], help="删压测沙箱与占位 Secret")
    c.add_argument("--force", action="store_true", help="强删,不等收尾回写")
    c.add_argument("--concurrency", type=int, default=8, help="并发删几台(默认 8)")
    c.add_argument("--keep-secrets", action="store_true",
                   help="不删 Secret(下一轮还要用,或压测 Pod 里没有 kubectl)")
    c.add_argument("--secrets-only", action="store_true",
                   help="不连网关、只删 Secret(与 --purge-nas 的 NAS 目录);沙箱已在别处删完后,在运维机上用")
    c.add_argument("--purge-nas", action="store_true", help="同时删 NAS 上压测用户的目录(经状态服务 Pod)")
    c.add_argument("--statesvc", default="deploy/statesvc", help="状态服务(kubectl exec 目标)")
    c.add_argument("--nas-root", default="/nas", help="状态服务里 NAS 的挂载点")
    opts = ap.parse_args(argv)
    if not opts.cmd:
        ap.print_help()
        sys.exit(2)
    return opts


def main(argv=None):
    opts = parse_args(argv)
    if not PREFIX_RE.match(opts.prefix):
        die("--prefix 要字母开头、2–21 个小写字母或数字、以 - 结尾(如 loadtest-),收到 %r" % opts.prefix)
    if not 1 <= opts.users <= 2000 or opts.start < 1:
        die("--users 要在 1–2000 之间,--start 至少 1")
    ids = user_ids(opts.prefix, opts.start, opts.users)
    ours = re.compile(re.escape(opts.prefix) + r"\d+")
    if opts.cmd == "prepare":
        return cmd_prepare(opts, ids)
    if opts.cmd == "cleanup" and opts.secrets_only and opts.keep_secrets and not opts.purge_nas:
        die("--secrets-only 与 --keep-secrets 同时给了,什么也不会做")
    gw = Gateway(opts.gateway, getattr(opts, "timeout", 60), opts.insecure, opts.user_header,
                 os.environ.get(ENV_TRUST, "").strip(), os.environ.get(ENV_ADMIN, "").strip())
    try:
        if opts.cmd == "run":
            return cmd_run(opts, gw, ids, ours)
        if opts.cmd == "status":
            return cmd_status(opts, gw, ours)
        return cmd_cleanup(opts, gw, ids, ours)
    except RuntimeError as exc:
        die(str(exc))
    except KeyboardInterrupt:
        die("被中断;已建的沙箱请用 cleanup 清理")


if __name__ == "__main__":
    sys.exit(main())
