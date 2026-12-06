"""通用安全原子落盘与守护线程并发工具(仅依赖标准库,归属 COMMON["shared"])。

提供两项核心原语:
  1. atomic_write_0600: 通过 O_CREAT|O_EXCL 0600 原子创建临时文件再 os.replace,消除权限 TOCTOU 窗口与同进程多线程命名竞态;
  2. run_daemon_tasks: 基于 daemon=True 工作线程与单一单调截止时间的并发执行器,超时后不阻塞 Python atexit 退出。
"""
from __future__ import annotations

import os
import pathlib
import queue
import threading
import time
import uuid
from typing import Callable, Dict, Mapping, Optional, Tuple, TypeVar

T = TypeVar("T")


def atomic_write_0600(
    path: pathlib.Path,
    content: str,
    *,
    dir_mode: Optional[int] = 0o700,
) -> pathlib.Path:
    """以 0600 权限无 TOCTOU 竞态原子写入 UTF-8 文件。"""
    target = pathlib.Path(path)
    if dir_mode is not None:
        target.parent.mkdir(mode=dir_mode, parents=True, exist_ok=True)
        try:
            os.chmod(target.parent, dir_mode)
        except OSError:
            pass
    data = content.encode("utf-8")
    tmp = target.with_name(
        ".%s.%d.%d.%s.tmp" % (target.name, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    )
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
        finally:
            os.close(fd)
        os.replace(str(tmp), str(target))
        return target
    except Exception:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _run_queued_tasks(work_q, done_q, deadline, on_error) -> None:
    while True:
        if time.monotonic() >= deadline:
            return
        try:
            name, fn = work_q.get_nowait()
        except queue.Empty:
            return
        try:
            val = fn()
        except Exception as exc:  # noqa: BLE001 — 单项异常转交调用方降级
            val = on_error(name, exc)
        done_q.put((name, val))


def run_daemon_tasks(
    tasks: Mapping[str, Callable[[], T]],
    *,
    max_workers: int,
    timeout_s: float,
    on_error: Callable[[str, Exception], T],
    on_timeout: Callable[[str, float], T],
) -> Tuple[Dict[str, T], Tuple[str, ...]]:
    """使用守护线程并发执行 tasks,严格遵守单一总截止时间,超时项不阻塞进程退出。"""
    items = list(tasks.items())
    if not items:
        return {}, ()
    budget_s = max(0.0, float(timeout_s))
    deadline = time.monotonic() + budget_s
    worker_cnt = max(1, min(int(max_workers), len(items)))

    work_q: "queue.Queue[Tuple[str, Callable[[], T]]]" = queue.Queue()
    done_q: "queue.Queue[Tuple[str, T]]" = queue.Queue()
    for pair in items:
        work_q.put(pair)

    for i in range(worker_cnt):
        t = threading.Thread(target=_run_queued_tasks, args=(work_q, done_q, deadline, on_error),
                             name="gsdb-daemon-%d" % i, daemon=True)
        t.start()

    results: Dict[str, T] = {}
    while len(results) < len(items):
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        try:
            name, val = done_q.get(timeout=min(remain, 0.05))
            results[name] = val
        except queue.Empty:
            continue

    timed_out = []
    for name, _ in items:
        if name not in results:
            results[name] = on_timeout(name, budget_s)
            timed_out.append(name)
    return results, tuple(timed_out)
