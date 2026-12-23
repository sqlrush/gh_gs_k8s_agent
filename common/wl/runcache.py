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
import os
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import io_util
from ..config import state_dir

SUBDIR = "wl-cache"
REUSE_SECONDS = 10 * 60
STALE_SECONDS = 24 * 3600
_SAFE = re.compile(r"[^A-Za-z0-9_-]")


def reading_scope(who: str, instance: str) -> str:
    """技能内复用限于同一真实提问、登录句柄和实例。无轮次标识或巡检时直接取数。"""
    turn = os.environ.get("GSDB_EVIDENCE_TURN", "").strip()
    if (not turn or not who or not instance or os.environ.get("INSPECT_HOME") or
            os.environ.get("AGENT_ROLE") == "inspect"):
        return ""
    key = json.dumps([turn, who, instance]).encode("utf-8")
    return "read-" + hashlib.sha256(key).hexdigest()[:32]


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
                                                    "values": {str(k): str(v) for k, v in values.items()},
                                                    "rows": rows}, ensure_ascii=False))
        for old in path.parent.glob("*.json"):
            if now - old.stat().st_mtime > STALE_SECONDS:
                old.unlink()
    except OSError:
        pass


def runs(session: str, now: Optional[float] = None) -> Tuple[Tuple[str, Dict[str, str]], ...]:
    """本会话一天内成功取过数的 (条目编号, 参数),按缓存文件认;读不了的跳过,早先没记参数的文件参数为空。
    v1.7.3 rc9:申请前查「覆盖同一对象的登记条目执行过没有」用(propose_ext.executed_same)。"""
    now = time.time() if now is None else now
    folder = state_dir() / SUBDIR
    prefix = "%s-" % _SAFE.sub("_", session or "nosession")[:40]
    found: List[Tuple[str, Dict[str, str]]] = []
    try:
        paths = sorted(folder.glob(prefix + "*.json"))
    except OSError:
        return ()
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict) and now - float(data.get("at") or 0) < STALE_SECONDS and data.get("entry_id"):
            values = data.get("values") if isinstance(data.get("values"), dict) else {}
            found.append((str(data["entry_id"]), {str(k): str(v) for k, v in values.items()}))
    return tuple(found)


def entries_run(session: str, now: Optional[float] = None) -> Tuple[str, ...]:
    """本会话一天内取过数的条目编号(按缓存文件认;读不了的跳过)。v1.7.3 rc7,申请前查「登记条目执行过没有」用。"""
    return tuple(dict.fromkeys(entry for entry, _values in runs(session, now)))
