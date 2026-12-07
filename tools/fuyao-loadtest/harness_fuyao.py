#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地验证压测脚本用的假环境:真网关(Fuyao 模式 HTTP 层 + 真 FuyaoRouter / FuyaoSweeper)+ 测试替身。

假的部分:OpenSandbox 平台(gateway/tests/fake_fuyao.py,沙箱组容量可设)、envd(启动器按设定耗时成功)、
K8s(内存里的 Secret,预置压测工号的 grmp-token)、opencode(任何请求回 200 JSON,检查网关注入了 Basic 口令)。
沙箱地址 10.244.9.x 本机连不到,所以只把「转发目标」改指向本机的假 opencode,其余路由逻辑原样。

  export GSDB_LT_TRUST_SECRET=<随便 16 位以上> GSDB_LT_ADMIN_TOKEN=<随便 16 位以上>
  python3 tools/fuyao-loadtest/harness_fuyao.py --port 18080 --capacity 150 --grmp-users 195
  python3 tools/fuyao-loadtest/fuyao_loadtest.py run --gateway http://127.0.0.1:18080 --users 200 --deadline 120 --yes
"""
import argparse
import base64
import dataclasses
import json
import os
import pathlib
import random
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PREFIX = "loadtest-"
DEFAULT_REPO = pathlib.Path(__file__).resolve().parents[2]      # 本文件在 <仓库>/tools/fuyao-loadtest/ 下


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=str(DEFAULT_REPO), help="仓库根目录(取 gateway/ 源码,默认本文件所在仓库)")
    ap.add_argument("--port", type=int, default=18080)
    ap.add_argument("--capacity", type=int, default=150, help="诊断沙箱组容量(运行中的台数上限)")
    ap.add_argument("--grmp-users", type=int, default=200, help="预置 grmp-token 的压测工号个数(从 001 起)")
    ap.add_argument("--create-delay", default="0.5,2.0", help="平台建沙箱耗时区间(秒)")
    ap.add_argument("--launch-delay", default="3,8", help="沙箱里启动器耗时区间(秒)")
    ap.add_argument("--log", default="harness.log")
    ap.add_argument("--gateway-backlog", type=int, default=0,
                    help="对照实验:把网关的监听队列改成这么长(0 = 保持网关代码原样,ThreadingHTTPServer 默认 5)")
    return ap.parse_args()


def span(text):
    lo, hi = (float(x) for x in text.split(","))
    return lo, hi


class FakeKube:
    """内存里的 K8s:stringData 落成 data(与真 API 一致),网关的 ensure_password 才能读回同一个口令。"""

    def __init__(self, objects):
        self.objects, self._lock = dict(objects), threading.Lock()

    def get(self, api, kind, name):
        with self._lock:
            return self.objects.get((kind, name))

    def list(self, api, kind, label_selector="", field_selector=""):
        with self._lock:
            return {"items": [v for (k, _n), v in self.objects.items() if k == kind]}

    def apply(self, api, kind, name, manifest):
        sd = manifest.get("stringData") or {}
        data = dict(manifest.get("data") or {}, **{k: base64.b64encode(v.encode()).decode() for k, v in sd.items()})
        stored = dict({k: v for k, v in manifest.items() if k != "stringData"}, data=data)
        with self._lock:
            self.objects = {**self.objects, (kind, name): stored}
        return stored

    def patch(self, api, kind, name, patch):
        return {}

    def delete(self, api, kind, name):
        with self._lock:
            found = (kind, name) in self.objects
            self.objects = {k: v for k, v in self.objects.items() if k != (kind, name)}
        return found


def grmp_objects(n):
    tok = base64.b64encode(b"placeholder").decode()
    objs = {("secrets", "grmp-token-%s%03d" % (PREFIX, i)): {"data": {"GRMP_AUTH_TOKEN": tok}} for i in range(1, n + 1)}
    objs[("configmaps", "agent-roles")] = {"data": {"kb-admins": "", "ops-admins": ""}}
    return objs


class _Opencode(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        ok = (self.headers.get("Authorization") or "").startswith("Basic ")
        body = json.dumps([] if ok else {"error": "no auth"}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *a):
        pass


def build(args, log):
    sys.path.insert(0, str(pathlib.Path(args.repo).expanduser().resolve()))
    from gateway import config as gwconfig, fuyaorouter as fr, fuyaosweeper, opensandbox as osb, pods, server
    from gateway.tests.fake_fuyao import FakeEnvd, FakeOpenSandbox

    create_delay, launch_delay = span(args.create_delay), span(args.launch_delay)
    fake = FakeOpenSandbox(capacity={"g-run": args.capacity, "g-imp": 10})
    fake.srv.socket.listen(512)                     # 假平台不该成为瓶颈(网关自己的监听队列保持原样)
    oc = ThreadingHTTPServer(("127.0.0.1", 0), _Opencode)
    oc.daemon_threads = True
    oc.socket.listen(512)
    threading.Thread(target=oc.serve_forever, daemon=True).start()

    class SlowClient(osb.Client):
        def create(self, *a, **kw):
            time.sleep(random.uniform(*create_delay))
            return super().create(*a, **kw)

    class SlowEnvd(FakeEnvd):
        def run(self, host, argv, user="root", envs=None, cwd=None, timeout_s=120.0):
            if argv and argv[-1] in ("fuyao-start", "fuyao-stop"):
                time.sleep(random.uniform(*launch_delay))
            with self.platform._lock:                # 替身原本单线程用:并发下与平台共用一把锁
                return super().run(host, argv, user=user, envs=envs, cwd=cwd, timeout_s=timeout_s)

        def prober(self, host, password):
            return host in self.ready and bool(password)

    class LocalRouter(fr.FuyaoRouter):
        def _target(self, sandbox_id, host, password):
            t = super()._target(sandbox_id, host, password)
            return dataclasses.replace(t, host="127.0.0.1", port=oc.server_address[1])

    env = {"GATEWAY_NAMESPACE": "gaussdb-agent", "GATEWAY_IMAGE_TAG": "local", "GATEWAY_RUNTIME_MODE": "fuyao",
           "GATEWAY_TRUST_SECRET": os.environ["GSDB_LT_TRUST_SECRET"],
           "GATEWAY_ADMIN_TOKEN": os.environ["GSDB_LT_ADMIN_TOKEN"],
           "GATEWAY_POOL_CONTROL_KEY": secrets.token_hex(16), "GATEWAY_FUYAO_API": fake.url,
           "GATEWAY_FUYAO_RUNTIME_TEMPLATE": "tpl-run", "GATEWAY_FUYAO_RUNTIME_GROUP": "g-run",
           "GATEWAY_FUYAO_IMPORT_TEMPLATE": "tpl-imp", "GATEWAY_FUYAO_IMPORT_GROUP": "g-imp"}
    cfg = dataclasses.replace(gwconfig.load(env), port=args.port)
    kube = FakeKube(grmp_objects(args.grmp_users))
    mgr = pods.Manager(kube, namespace="gaussdb-agent", image_tag="local", pull_policy="IfNotPresent",
                       templates=pathlib.Path(args.repo).expanduser() / "k8s" / "templates", runtime_on_demand=False)
    policy = fr.Policy(templates={pods.KIND_RUNTIME: "tpl-run", pods.KIND_KB_IMPORT: "tpl-imp"},
                       groups={pods.KIND_RUNTIME: "g-run", pods.KIND_KB_IMPORT: "g-imp"},
                       idle_s=cfg.fuyao_idle_seconds, retain_s=cfg.fuyao_retain_days * 86400,
                       wait_s=float(cfg.fuyao_wait_seconds))
    key = cfg.pool_control_key.encode()
    envd = SlowEnvd(fake, key)

    def prereq(user_id, kind):
        if kind == pods.KIND_RUNTIME:
            sec = kube.get(pods.CORE, "secrets", "grmp-token-%s" % user_id)
            if not ((sec or {}).get("data") or {}).get("GRMP_AUTH_TOKEN"):
                raise pods.PrerequisiteMissing("缺 Secret grmp-token-%s" % user_id)

    router = LocalRouter(SlowClient(fake.url, timeout_s=30), envd, policy, key, password_for=mgr.ensure_password,
                         launch_env=lambda u, k: {}, prereq=prereq, prober=envd.prober, log=log)
    app = server.App(cfg, mgr, log=log, pool=router)
    sweeper = fuyaosweeper.FuyaoSweeper(router, sweep_s=cfg.fuyao_sweep_seconds, busy_check=lambda h, p: False,
                                        log=log)
    app.fuyao_admin = sweeper
    sweeper.start()
    return server.serve(app), fake


def main():
    args = parse_args()
    for k in ("GSDB_LT_TRUST_SECRET", "GSDB_LT_ADMIN_TOKEN"):
        if len(os.environ.get(k, "")) < 16:
            sys.exit("先设环境变量 %s(至少 16 个字符)" % k)
    lock, fh = threading.Lock(), open(args.log, "a", encoding="utf-8")

    def log(msg):
        with lock:
            fh.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
            fh.flush()

    httpd, fake = build(args, log)
    if args.gateway_backlog > 0:
        httpd.socket.listen(args.gateway_backlog)
    print("READY http://127.0.0.1:%d 容量 %d,预置 grmp-token %d 个,网关监听队列 %s" % (
        args.port, args.capacity, args.grmp_users, args.gateway_backlog or "原样(5)"), flush=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        while True:
            time.sleep(10)
            with fake._lock:
                states = {}
                for b in fake.boxes.values():
                    states[b["state"]] = states.get(b["state"], 0) + 1
            creates = sum(1 for m, p, *_ in list(fake.requests) if m == "POST" and p == "/v1/sandboxes")
            log("平台:%s,建沙箱请求累计 %d 次" % (states, creates))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
