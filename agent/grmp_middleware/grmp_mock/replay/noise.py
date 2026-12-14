"""确定性随机:同一场景、同一对象、同一时间桶,算出来的「随机」永远一样,便于复现。

- unit / rng:种子 = 各部分拼起来的 sha256,不依赖进程内的 hash 随机化。
- tail:剧本精度以下补自然尾数。补完四舍五入回剧本精度仍等于剧本的数。
- split_int:整数按权重拆成分项,分项之和严格等于总数(算术守恒)。
- warp:计数器的时间扭曲 φ(t)。φ 单调、在每个整小时(场景时刻)处严格等于 t,
  于是按整小时取的窗口增量与剧本一字不差,而短时间内的增速有自然起伏、计数器依然只增不减。
"""
from __future__ import annotations

import functools
import hashlib
import math
import random
import struct
from typing import List, Sequence, Tuple

WARP_BUCKET_S = 10.0
WARP_PERIOD_S = 3600.0
WARP_AMPLITUDE = 0.08


def _digest(parts: Sequence[object]) -> bytes:
    return hashlib.sha256("\x1f".join(str(p) for p in parts).encode("utf-8")).digest()


def unit(*parts: object) -> float:
    """[0, 1) 的确定性均匀数。"""
    return struct.unpack(">Q", _digest(parts)[:8])[0] / 2.0 ** 64


def rng(*parts: object) -> random.Random:
    return random.Random(int.from_bytes(_digest(parts)[:16], "big"))


def jitter(value: float, rel: float, *parts: object) -> float:
    """value × (1 ± rel) 的确定性抖动。"""
    return value * (1.0 + rel * (2.0 * unit(*parts) - 1.0))


def choose(weights: Sequence[float], *parts: object) -> int:
    """按权重确定性地选一个下标;权重全 0 时选 0。"""
    total = sum(w for w in weights if w > 0)
    if total <= 0:
        return 0
    x = unit(*parts) * total
    acc = 0.0
    for i, w in enumerate(weights):
        if w <= 0:
            continue
        acc += w
        if x < acc:
            return i
    return len(weights) - 1


def tail(value: float, precision: float, *parts: object) -> float:
    """在 precision 以下补确定性尾数:round(结果 / precision) * precision == value(value 本身落在精度格点上时)。"""
    if precision <= 0:
        return value
    return value + (unit(*parts) - 0.5) * precision * 0.98


def split_int(total: int, weights: Sequence[float], *parts: object) -> List[int]:
    """整数按权重拆分,最大余数法;余数的平局按确定性随机打破。分项之和 == total。"""
    if not weights:
        return []
    wsum = sum(max(w, 0.0) for w in weights)
    if wsum <= 0:
        return [total] + [0] * (len(weights) - 1)
    raw = [total * max(w, 0.0) / wsum for w in weights]
    base = [int(math.floor(x)) for x in raw]
    left = total - sum(base)
    order = sorted(range(len(raw)), key=lambda i: (-(raw[i] - base[i]), unit(*parts, i)))
    return [b + (1 if i in set(order[:left]) else 0) for i, b in enumerate(base)]


def poisson_round(expected: float, *parts: object) -> int:
    """期望值 → 确定性的整数个数(小期望值用泊松,大期望值用正态近似),不出负数。"""
    if expected <= 0:
        return 0
    r = rng("poisson", *parts)
    if expected < 30:
        limit, k, p = math.exp(-expected), 0, 1.0
        while True:
            p *= r.random()
            if p <= limit:
                return k
            k += 1
    return max(0, int(round(r.gauss(expected, math.sqrt(expected)))))


@functools.lru_cache(maxsize=4096)
def _warp_hour(key: str, hour: int) -> Tuple[float, ...]:
    """某个整小时内各 10 秒桶的累计扭曲时间(长度 361,首 0 尾 3600)。"""
    n = int(WARP_PERIOD_S / WARP_BUCKET_S)
    r = rng("warp", key, hour)
    u = [r.random() for _ in range(n)]
    mean = sum(u) / n
    slopes = [1.0 + WARP_AMPLITUDE * 2.0 * (x - mean) for x in u]
    acc, out = 0.0, [0.0]
    for s in slopes:
        acc += s * WARP_BUCKET_S
        out.append(acc)
    scale = WARP_PERIOD_S / out[-1]
    return tuple(v * scale for v in out)


def warp(key: str, t: float, phase: float = 0.0) -> float:
    """计数器的扭曲时间 φ(t):单调递增,每个整小时边界(t ≡ phase mod 3600)处 φ(t) == t。

    phase 让边界落在剧本钟点的整点上(WDR 快照按整点取),而不是 T 的整数小时上。
    """
    rel = t - phase
    hour = math.floor(rel / WARP_PERIOD_S)
    within = rel - hour * WARP_PERIOD_S
    cum = _warp_hour(key, hour)
    i = min(int(within // WARP_BUCKET_S), len(cum) - 2)
    frac = (within - i * WARP_BUCKET_S) / WARP_BUCKET_S
    return phase + hour * WARP_PERIOD_S + cum[i] + (cum[i + 1] - cum[i]) * frac
