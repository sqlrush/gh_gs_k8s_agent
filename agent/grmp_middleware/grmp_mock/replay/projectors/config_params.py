"""运行参数:config.settings(全量 pg_settings)、config.db_role_settings(库级 / 用户级覆盖)。

- settings:参数表取 model/env_params.py —— 元数据来自真库 pg_settings 全量行(统一环境 param_meta),
  现值来自世界 params / param_changes,来源按「配置文件 / 默认 / 客户端连接参数 / 库级用户级覆盖」区分;
  本条脚本在 postgres 库、以 GRMP 采集账号执行,作用于别的库、别的用户的覆盖在这里看不到(与真库一致)。
- db_role_settings:st.model.identity.overrides_at(此刻)(param_changes 里 scope 为 database / role 的,
  同一对象同一参数取最后一次,值为空表示 RESET 掉了)。pg_db_role_setting 是共享系统表,备库上一样。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..model import env_params
from . import projector


@projector("config.settings")
def settings(st, params):
    return [r.as_dict() for r in env_params.session_rows(st, st.t)]


def _override_row(ch) -> Dict[str, Any]:
    return {"db_name": ch.db or "", "role_name": ch.role or "", "per_db": 1 if ch.db else 0,
            "per_role": 1 if ch.role else 0, "setting": "%s=%s" % (ch.name, ch.value)}


@projector("config.db_role_settings")
def db_role_settings(st, params):
    rows: List[Dict[str, Any]] = [_override_row(c) for c in st.model.identity.overrides_at(st.t)]
    rows.sort(key=lambda r: (r["per_db"], r["per_role"], r["db_name"], r["role_name"], r["setting"]))
    return rows[:500]
