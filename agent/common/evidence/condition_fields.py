"""确证条件写在根因顶层时移进 confirm_check(v1.7.7 P3)。

**为什么。** 模型有时把 time_match_ids、magnitude_ids 等直接写在根因上,
schema 只读 confirm_check 里的,四个条件全空,已确证的结论被压成潜在根因。这是可辨认的格式错误,
按格式修正处理:只移动提交里写明的编号,不补编号、不改编号;confirm_check 里已写了同名条件的不覆盖。
"""
from __future__ import annotations

from typing import Any, Callable, List, Mapping

KEYS = ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")
REASON = "确证条件写在了根因顶层，已移进 confirm_check（编号不变）"


def _ids(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v).strip()]
    return []


def nest(root: Mapping[str, Any], path: str, note: Callable[..., Any], changes: list) -> Mapping[str, Any]:
    """返回移好的根因(新字典);没有可移的原样返回。"""
    flat = {k: _ids(root.get(k)) for k in KEYS if k in root}
    flat = {k: v for k, v in flat.items() if v}
    if not flat:
        return root
    current = root.get("confirm_check")
    check = dict(current) if isinstance(current, Mapping) else {}
    moved = {k: v for k, v in flat.items() if not _ids(check.get(k))}
    if not moved:
        return root
    out = {k: v for k, v in root.items() if k not in moved}
    out["confirm_check"] = {**check, **moved}
    changes.append(note(path + ".confirm_check", {k: root.get(k) for k in moved}, out["confirm_check"], REASON,
                        tuple(dict.fromkeys(i for v in moved.values() for i in v))))
    return out


def nest_all(data: dict, note: Callable[..., Any], changes: list) -> dict:
    """root_causes 与 root_cause 里逐个根因处理;返回新字典。"""
    out = dict(data)
    roots = data.get("root_causes")
    if isinstance(roots, list):
        out["root_causes"] = [nest(r, "root_causes[%d]" % i, note, changes) if isinstance(r, Mapping) else r
                              for i, r in enumerate(roots)]
    single = data.get("root_cause")
    if isinstance(single, Mapping):
        out["root_cause"] = nest(single, "root_cause", note, changes)
    return out
