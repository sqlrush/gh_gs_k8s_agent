"""巡检并发保护(设计 §2.2):同一实例同时只跑一个,全局默认最多 4 个(环境变量可调);超出直接回「繁忙」。

一次巡检跨好几个短命令(start、record、check、render……),进程级文件锁在 start 退出时就放掉了,
所以这里用「租约文件」:$INSPECT_WORK/.locks/<会话号>.json 记实例、会话号、创建与过期时刻。
  - 正常收尾(finish / fallback)时删除租约;
  - 崩溃、会话被中止没人收尾时,租约到期(时限 + 宽限)自动作废,不留死锁;
  - 读改写整组租约时持有 .locks/.mutex 的 flock,并发的两个 start 不会都以为自己是第一个。
同一会话重复 start 视为同一次巡检,沿用自己的租约。
"""
from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import os
import pathlib
import time
from typing import Iterator, List, Mapping, Optional, Tuple

LOCK_DIR = ".locks"
MUTEX = ".mutex"
ENV_MAX_CONCURRENT = "INSPECT_MAX_CONCURRENT"
DEFAULT_MAX_CONCURRENT = 4
GRACE_S = 60.0                 # 租约在巡检时限之外多留的宽限(落盘守护进程的看门狗是时限 + 30 秒)
BUSY_INSTANCE = "same_instance"
BUSY_GLOBAL = "global_limit"


@dataclasses.dataclass(frozen=True)
class Lease:
    session_id: str
    instance: str
    created: float
    expires: float
    pid: int = 0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


@dataclasses.dataclass(frozen=True)
class LockResult:
    ok: bool
    reason: str = ""
    holder: Optional[Lease] = None
    active: int = 0

    def message(self, limit: int) -> str:
        if self.ok:
            return ""
        if self.reason == BUSY_INSTANCE:
            return "实例 %s 已有一次巡检在进行（会话 %s），本次不重复执行" % (
                self.holder.instance if self.holder else "", self.holder.session_id[-6:] if self.holder else "")
        return "当前已有 %d 个巡检在进行，达到全局上限 %d 个，本次不执行" % (self.active, limit)


def max_concurrent(env: Mapping[str, str] = os.environ) -> int:
    """全局并发上限:INSPECT_MAX_CONCURRENT 为正整数时用它,否则默认 4。"""
    try:
        value = int(str(env.get(ENV_MAX_CONCURRENT) or "").strip())
    except ValueError:
        return DEFAULT_MAX_CONCURRENT
    return value if value > 0 else DEFAULT_MAX_CONCURRENT


def instance_key(instance: str) -> str:
    return str(instance or "").strip().lower()


@contextlib.contextmanager
def _mutex(root: pathlib.Path) -> Iterator[pathlib.Path]:
    folder = pathlib.Path(root) / LOCK_DIR
    folder.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (folder / MUTEX).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield folder
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read(path: pathlib.Path) -> Optional[Lease]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Lease(str(data["session_id"]), str(data["instance"]), float(data["created"]),
                     float(data["expires"]), int(data.get("pid") or 0))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _active(folder: pathlib.Path, now: float) -> List[Tuple[pathlib.Path, Lease]]:
    """有效租约;过期的和坏掉的租约文件顺手删掉(坏文件不能永远占一个名额)。"""
    alive = []
    for path in sorted(folder.glob("*.json")):
        lease = _read(path)
        if lease is None or lease.expires <= now:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            continue
        alive.append((path, lease))
    return alive


def acquire(root: pathlib.Path, instance: str, session_id: str, ttl_s: float, *, limit: int,
            now: Optional[float] = None) -> LockResult:
    now = time.time() if now is None else float(now)
    key = instance_key(instance)
    with _mutex(root) as folder:
        alive = _active(folder, now)
        own = next((lease for _p, lease in alive if lease.session_id == session_id), None)
        if own is not None:
            return LockResult(True, holder=own, active=len(alive))
        same = next((lease for _p, lease in alive if instance_key(lease.instance) == key), None)
        if same is not None:
            return LockResult(False, BUSY_INSTANCE, same, len(alive))
        if len(alive) >= max(1, int(limit)):
            return LockResult(False, BUSY_GLOBAL, None, len(alive))
        lease = Lease(session_id, instance, now, now + max(1.0, float(ttl_s)) + GRACE_S, os.getpid())
        tmp = folder / (".%s.tmp" % session_id)
        tmp.write_text(json.dumps(lease.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, folder / ("%s.json" % session_id))
        return LockResult(True, holder=lease, active=len(alive) + 1)


def release(root: pathlib.Path, session_id: str) -> bool:
    """删掉本会话的租约;本来就没有(已过期、已释放)返回 False。"""
    with _mutex(root) as folder:
        path = folder / ("%s.json" % session_id)
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False
