"""单容器部署的模型中继。模型服务凭据只留在不可跟踪的代理进程，子进程使用独立环境。"""
from __future__ import annotations

import ctypes
import os
import signal
import sys
from urllib.parse import urlsplit

import credproxy


def protect_process():
    # 普通文件的 0600 不能隔离同一 uid。Linux 据 dumpable 判定 ptrace 与敏感 proc 文件的访问。
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0 or libc.prctl(3, 0, 0, 0, 0) != 0:
        raise OSError("系统无法隔离模型凭据进程")


def model_server(env, host="127.0.0.1", port=0):
    opts = {k: env[k] for k in ("MODEL_BASE_URL", "MODEL_API_KEY", credproxy.OVERFLOW_PATTERNS_ENV) if k in env}
    upstream = credproxy.Upstreams.from_env(opts)
    if not upstream.model_base:
        raise ValueError("模型凭据代理需要 MODEL_BASE_URL")
    proxy = credproxy.Proxy(upstream, lambda: ("local", ""))
    return credproxy.serve_tcp(port, proxy, host=host)


def launch(argv, *, harbor_job=False):
    if sys.platform.startswith("linux") or not harbor_job:
        protect_process()
    if not argv:
        raise ValueError("模型凭据代理缺少启动命令")
    env = dict(os.environ)
    key = env.pop("MODEL_API_KEY", None)
    env = {name: value for name, value in env.items() if value != key and name not in
           ("OPENAI_API_KEY", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY")}
    # 监听线程继承阻塞掩码。子进程在 POSIX spawn 内原子恢复原掩码。
    signals = (signal.SIGTERM, signal.SIGINT)
    old = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    try:
        if not env.get("MODEL_PROXY_URL"):
            server = model_server(dict(env, MODEL_API_KEY=key))
            # 只有本中继知道实际出站主机。向子进程传递公开服务名，不传该地址。
            if not env.get("MODEL_PROVIDER_NAME") and env.get("MODEL_ID") in ("deepseek-flash", "deepseek-v4-flash"):
                upstream = urlsplit(env["MODEL_BASE_URL"])
                if upstream.scheme == "https" and upstream.netloc.lower() in ("api.deepseek.com", "api.deepseek.com:443"):
                    env["MODEL_PROVIDER_NAME"] = "deepseek"
            # Harbor 的子进程运行在 Mac，使用代理的智能体运行在 Docker 容器。
            host = "host.docker.internal" if harbor_job else "127.0.0.1"
            env["MODEL_PROXY_URL"] = "http://%s:%d/model" % (host, server.server_port)
        env.pop("MODEL_BASE_URL", None)
        child = os.posix_spawnp(argv[0], argv, env, setsigmask=old)

        def forward(signum, _frame):
            try:
                os.kill(child, signum)
            except ProcessLookupError:
                pass

        for signum in signals:
            signal.signal(signum, forward)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)
    rc = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    try:
        harbor_job = sys.argv[1:2] == ["--harbor-job"]
        sys.exit(launch(sys.argv[2:] if harbor_job else sys.argv[1:], harbor_job=harbor_job))
    except (ValueError, OSError):
        sys.exit("无法启动隔离的模型凭据代理，请检查服务配置")
