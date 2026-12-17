"""run 的取数结果短时复用:同一会话、同一条目、同样参数,10 分钟内再执行时不再请求 GRMP,直接在上次取回的行上做本地加工。

为什么:模型常对同一批行换着本地 SQL 看(先分组、再筛一组、再排序),每次都重新取数既白占中间件,也把每问 4 次的执行次数
耗在同一份数据上(实测轨迹:同一条目同样参数连跑 5 次,第 5 次被预算拒绝,真正要的结果没取到)。复用的结果照实写明
取数时刻(fetched_at 取上次的),不冒充新数据;要重新取加 --fresh。

文件 <state_dir>/wl-cache/<会话>-<键>.json(0600),键是条目编号、名称与参数(含 dbName)的摘要;超过 1 天的顺手删掉。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import io_util
from ..config import state_dir

SUBDIR = "wl-cache"
REUSE_SECONDS = 10 * 60
STALE_SECONDS = 24 * 3600
_SAFE = re.compile(r"[^A-Za-z0-9_-]")


def _path(session: str, entry_id: str, entry_name: str, values: Mapping[str, str]) -> pathlib.Path:
    raw = json.dumps([entry_id, entry_name, sorted((str(k), str(v)) for k, v in values.items())], ensure_ascii=False)
    key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return state_dir() / SUBDIR / ("%s-%s.json" % (_SAFE.sub("_", session or "nosession")[:40], key))


def load(session: str, entry_id: str, entry_name: str, values: Mapping[str, str],
         now: Optional[float] = None) -> Optional[Tuple[List[Dict[str, Any]], str]]:
    """(行, 取数时刻文字);没有、过期或读不了返回 None。"""
    now = time.time() if now is None else now
    try:
        data = json.loads(_path(session, entry_id, entry_name, values).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return None
    if now - float(data.get("at") or 0) >= REUSE_SECONDS:
        return None
    return [r for r in data["rows"] if isinstance(r, dict)], str(data.get("fetched_at") or "")


def save(session: str, entry_id: str, entry_name: str, values: Mapping[str, str], rows: List[Dict[str, Any]],
         fetched_at: str, now: Optional[float] = None) -> None:
    """记下这次取回的行;写不了不影响取数。"""
    now = time.time() if now is None else now
    path = _path(session, entry_id, entry_name, values)
    try:
        io_util.atomic_write_0600(path, json.dumps({"at": now, "fetched_at": fetched_at, "entry_id": entry_id,
                                                    "rows": rows}, ensure_ascii=False))
        for old in path.parent.glob("*.json"):
            if now - old.stat().st_mtime > STALE_SECONDS:
                old.unlink()
    except OSError:
        pass
