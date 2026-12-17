"""部署自检汇总:白名单规模、清单是否带正文、可执行 / 不予执行条目数(按原因)、条目来源。

whitelist.py doctor 与 gaussdb-login 的自检都调 summarize(runner),输出与 doctor 的 JSON 相同。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from . import catalog as cat
from .settings import WlSettings, load


def summarize_catalog(c: cat.Catalog) -> Dict[str, Any]:
    return {"total": len(c.entries), "by_type": cat.type_counts(c.entries), "with_body": c.with_body,
            "runnable": len(c.runnable), "not_runnable": cat.not_runnable_counts(c.entries),
            "origin": cat.origin_counts(c.entries)}


def summarize(runner: Any, settings: Optional[WlSettings] = None, refresh: bool = False) -> Dict[str, Any]:
    """按取数器(GrmpRunner 或其底层 GrmpClient)取清单并汇总。直连取数器没有白名单,抛 ValueError。"""
    client = getattr(runner, "client", runner)
    if not hasattr(client, "operations"):
        raise ValueError("直连环境没有 GRMP 白名单，无需白名单取数自检")
    return summarize_catalog(cat.load(client, settings or load(), refresh=refresh))
