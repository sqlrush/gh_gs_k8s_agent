"""载入时校验扩展开关(replay_ext)与各扩展的新键:开关写错、没开开关就用了新键、新键取值不对,一律当场报 WorldError。

只做校验,不改任何派生量;没写 replay_ext、也没用新键的世界(已有各题)这里什么也不做。
plan_cond_funcs 没有新键(条件照旧写在 plans 里),开关关着时函数调用条件按原来的口径处理,不报错。
"""
from __future__ import annotations

from typing import Any, List, Mapping

from ..world import WorldError
from . import replay_ext, sqlplan_mode

APP_KEYS = ("client",)


def _apps(doc) -> List[str]:
    apps = doc.raw.get("apps") or {}
    if not isinstance(apps, Mapping):
        return []
    return ["apps.%s.%s" % (name, key) for name, spec in apps.items() if isinstance(spec, Mapping)
            for key in APP_KEYS if spec.get(key) is not None]


def _holders(doc) -> List[str]:
    out = []
    for crowd in doc.raw.get("crowds") or []:
        behind = ((crowd or {}).get("wait") or {}).get("behind") if isinstance(crowd, Mapping) else None
        if isinstance(behind, Mapping) and "holder" in behind:
            out.append("crowds[id=%s].wait.behind.holder" % crowd.get("id"))
    return out


def _job_mems(doc) -> List[str]:
    return ["scheduled_jobs[name=%s].session_memory" % j.get("name") for j in doc.raw.get("scheduled_jobs") or []
            if isinstance(j, Mapping) and j.get("session_memory") is not None]


_NEEDS = (("app_identity", _apps), ("crowd_queue_holder", _holders), ("job_session_memory", _job_mems))


def _flag_problems(doc: Any) -> List[str]:
    problems = []
    for flag, find in _NEEDS:
        used = find(doc)
        if used and not replay_ext.on(doc, flag):
            problems.append("%s 要先打开 replay_ext.%s" % (" / ".join(used), flag))
    return problems


def validate(doc) -> None:
    replay_ext.spec_of(doc)
    sqlplan_mode.validate(doc)
    problems = _flag_problems(doc)
    if problems:
        raise WorldError(";".join(problems))
