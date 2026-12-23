"""每个问题的白名单取数次数上限(默认检索 3、执行 4、申请 2,GSDB_WL_BUDGET 可调)。

按「会话 + 当前问题」计数。诊断插件传入本次提问标识，首诊生成台账前后共用。巡检与无标识的命令行用台账编号，缺失时用 30 分钟窗口。
计数文件 <state_dir>/wl-budget/<会话句柄>-<台账编号 或 window>.json(0600)。只在真的要发请求 / 生成申请时记一次;
参数不合法、开关关闭这类在发出前就退回的不记。
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import pathlib
import re
import time
from typing import Dict, Optional, Tuple

try:
    import fcntl
except ImportError:                     # pragma: no cover —— 非 POSIX 平台:不加锁
    fcntl = None  # type: ignore[assignment]

from .. import io_util
from ..config import state_dir

KINDS = ("search", "run", "propose")
WINDOW_SECONDS = 30 * 60
SUBDIR = "wl-budget"
STALE_SECONDS = 24 * 3600
_SAFE = re.compile(r"[^A-Za-z0-9._-]")
_LEDGER_SLUG = re.compile(r"[^A-Za-z0-9_.-]+")      # 与 common/evidence/ledger.py 的目录名规则相同
EXHAUSTED = "本问题的白名单%s次数已用完（上限 %d 次），请基于现有证据作答"
_LABEL = {"search": "检索", "run": "执行", "propose": "申请"}


class BudgetExceeded(RuntimeError):
    """次数用完:请求没有发出。"""


@dataclasses.dataclass(frozen=True)
class Budget:
    path: pathlib.Path
    limits: Tuple[int, int, int]
    counts: Tuple[int, int, int] = (0, 0, 0)
    windowed: bool = True

    def left(self) -> Dict[str, int]:
        return {"%s_left" % k: max(0, lim - used) for k, lim, used in zip(KINDS, self.limits, self.counts)}

    def remaining(self, kind: str) -> int:
        i = KINDS.index(kind)
        return max(0, self.limits[i] - self.counts[i])


def ledger_key(ledger: str) -> str:
    """台账参数(路径或编号)→ 文件名里用的编号。"""
    text = (ledger or "").strip()
    if not text:
        return ""
    name = pathlib.Path(text).name
    stem = name[:-5] if name.endswith(".json") else name
    return _SAFE.sub("_", stem)[:80]


def _path(session: str, ledger: str) -> pathlib.Path:
    who = _SAFE.sub("_", session or "nosession")[:40]
    key = ledger_key(ledger) or "window"
    return state_dir() / SUBDIR / ("%s-%s.json" % (who, key))


def _read(path: pathlib.Path, windowed: bool, now: float) -> Tuple[int, int, int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return (0, 0, 0)
    if not isinstance(data, dict):
        return (0, 0, 0)
    if windowed and now - float(data.get("started") or 0) >= WINDOW_SECONDS:
        return (0, 0, 0)
    counts = data.get("counts") or {}
    return tuple(int(counts.get(k) or 0) for k in KINDS)  # type: ignore[return-value]


CURRENT_LEDGER_MAX_AGE = 2 * 3600


def current_ledger(instance_key: str, now: Optional[float] = None) -> str:
    """这个实例「当前问题」的台账编号:首诊写的 latest.json(近 2 小时内有更新的才算)。读不到返回空串。

    命令里没带 --ledger 时(直接执行、检索)按它计数,与 record 自动补 --ledger 的执行落在同一个计数里 ——
    原先没带的按 30 分钟窗口、带了的按台账,同一个问题被分成两份次数。"""
    if not instance_key:
        return ""
    now = time.time() if now is None else now
    path = state_dir() / "evidence" / (_LEDGER_SLUG.sub("-", instance_key.strip()).strip("-.") or "default") / "latest.json"
    try:
        if now - path.stat().st_mtime > CURRENT_LEDGER_MAX_AGE:
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return ""
    return str(data.get("ledger_id") or "") if isinstance(data, dict) else ""


def load(session: str, ledger: str, limits: Tuple[int, int, int], now: Optional[float] = None,
         instance_key: str = "") -> Budget:
    """ledger 没给时用这个实例当前问题的台账(current_ledger);都没有才按 30 分钟窗口计。"""
    now = time.time() if now is None else now
    from .runcache import reading_scope
    # 本轮首诊还未落盘时已有补查，生成台账不能再领一份额度。
    ledger = reading_scope(session, "wl-budget") or ledger or current_ledger(instance_key, now)
    path = _path(session, ledger)
    windowed = not ledger_key(ledger)
    return Budget(path, tuple(limits), _read(path, windowed, now), windowed)  # type: ignore[arg-type]


def check(b: Budget, kind: str) -> None:
    """用完了抛 BudgetExceeded(请求不发)。"""
    if b.remaining(kind) <= 0:
        note = EXHAUSTED % (_LABEL[kind], b.limits[KINDS.index(kind)])
        if kind == "search":
            note += "。禁止再次 search。已核对候选按剩余权限和次数执行，缺口会改变结论且可申请时按上次模板申请，否则直接收尾。"
        raise BudgetExceeded(note)


@contextlib.contextmanager
def _locked(path: pathlib.Path):
    """同一个计数文件的读改写串行化(模型常在一步里并发发几条命令;不加锁时后写的会盖掉先写的计数)。
    拿不到锁(只读盘、没有 fcntl)时照常往下走,与原来一样只是不串行。"""
    handle = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle = open(str(path) + ".lock", "a")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    except OSError:
        handle = None
    try:
        yield
    finally:
        if handle is not None:
            handle.close()                      # 关文件即释放锁


def _write(b: Budget, counts: Tuple[int, int, int], now: float) -> None:
    started = now
    try:
        old = json.loads(b.path.read_text(encoding="utf-8"))
        if isinstance(old, dict) and any(_read(b.path, b.windowed, now)):
            started = float(old.get("started") or now)
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    payload = {"started": started, "updated": now, "counts": dict(zip(KINDS, counts))}
    try:
        io_util.atomic_write_0600(b.path, json.dumps(payload, ensure_ascii=False))
        _prune(b.path.parent, now)
    except OSError:
        pass


def _bump(b: Budget, kind: str, now: float, strict: bool) -> Budget:
    with _locked(b.path):
        current = _read(b.path, b.windowed, now)           # 以盘上的最新计数为准,不用调用方手里的旧值
        fresh = dataclasses.replace(b, counts=current)
        if strict:
            check(fresh, kind)
        i = KINDS.index(kind)
        counts = tuple(c + (1 if j == i else 0) for j, c in enumerate(current))
        _write(fresh, counts, now)                         # type: ignore[arg-type]
    return dataclasses.replace(b, counts=counts)           # type: ignore[arg-type]


def reserve(b: Budget, kind: str, now: Optional[float] = None) -> Budget:
    """查次数并记一次,一步完成(加锁):用完了抛 BudgetExceeded。发请求之前调。"""
    return _bump(b, kind, time.time() if now is None else now, strict=True)


def take(b: Budget, kind: str, now: Optional[float] = None) -> Budget:
    """记一次(不查上限),返回新的 Budget;写盘失败不挡取数。"""
    return _bump(b, kind, time.time() if now is None else now, strict=False)


def _prune(folder: pathlib.Path, now: float) -> None:
    for path in folder.glob("*.json"):
        try:
            if now - path.stat().st_mtime > STALE_SECONDS:
                path.unlink()
        except OSError:
            continue
