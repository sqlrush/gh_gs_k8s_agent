"""别名:与 model/env_tablestats.py 同一份实现(此刻存在的表、表级参数 reloptions、建表人)。

两个名字都有家族在用(vacuum 家族用 env_tablestats,realtime 家族用 env_tables),这里只转出,不另算。
"""
from __future__ import annotations

from .env_tablestats import creator, dropped_at, reloptions, tables_of

__all__ = ("creator", "dropped_at", "reloptions", "tables_of")
