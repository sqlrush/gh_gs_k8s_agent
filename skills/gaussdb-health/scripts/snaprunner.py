"""同一次巡检里,同一条「此刻快照」脚本、同样参数只取一次(v1.6.2)。

慢 SQL 维度(running_sql.py)取过 health.long_xact,备库回放落后时复制维度(replblock.py)要的是同一份会话快照 ——
再取一次既多一次中间件往返(备库全量体检本来就慢),两维看到的「此刻」也会差几秒、对不上。

**只缓存登记在 SNAPSHOT_SCRIPTS 里的脚本。** 采样类脚本绝不能缓存:WAL 维度隔几秒取两次 health.xlog_position
算生成速度,缓存了速率恒为 0。取数出错不缓存(下一次照常去取、照常报错)。
返回的是行的副本,一维改了行不影响另一维。其余属性(found、client 等)原样透传给被包住的取数器。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Dict, FrozenSet, Tuple

# health.overview:概览维度取过,WAL 维度判角色(in_recovery)时复用 —— 备库上就不去调必然报错的 xlog_position
SNAPSHOT_SCRIPTS: FrozenSet[str] = frozenset({"health.long_xact", "health.overview"})


def _key(name: str, params) -> Tuple[str, Tuple]:
    items = sorted((str(k), str(v)) for k, v in (params or {}).items())
    return name, tuple(items)


def _copy(rows):
    if not isinstance(rows, list):
        return rows
    return [dict(r) if isinstance(r, dict) else r for r in rows]


class SnapshotRunner:
    def __init__(self, inner, scripts: FrozenSet[str] = SNAPSHOT_SCRIPTS):
        self._inner = inner
        self._scripts = scripts
        self._cache: Dict[Tuple[str, Tuple], object] = {}

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def run(self, name: str, params=None):
        if name not in self._scripts:
            return self._inner.run(name, params)
        key = _key(name, params)
        if key not in self._cache:
            self._cache[key] = self._inner.run(name, params)
        return _copy(self._cache[key])
