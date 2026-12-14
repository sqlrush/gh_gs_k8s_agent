"""实例记忆存储(<state_dir>/memory/<instance_key>.json, 0600 原子写)。

记录每个实例的:
  1. 近期诊断结论摘要(recent_conclusions,滚动保留近 20 条),支撑复发识别与复查追溯;
  2. 近期核心指标基线快照(baseline_snapshots,滚动保留近 14 条),支撑跨时段趋势参照;
  3. 实例已知常态备注(known_patterns,如周期性跑批窗口)。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import re
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .. import config as gconfig
from ..evidence.pack import ConclusionPack

MEMORY_DIR = "memory"
DEFAULT_MAX_CONCLUSIONS = 20
DEFAULT_MAX_SNAPSHOTS = 14
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


def _now_str() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class MemoryConclusion:
    pack_id: str
    created_at: str
    status: str
    root_cause_title: str = ""
    primary_object: str = ""
    actions_summary: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "created_at": self.created_at,
            "status": self.status,
            "root_cause_title": self.root_cause_title,
            "primary_object": self.primary_object,
            "actions_summary": list(self.actions_summary),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "MemoryConclusion":
        acts = tuple(str(x).strip() for x in (data.get("actions_summary") or ()) if str(x).strip())
        return cls(
            pack_id=str(data.get("pack_id") or "").strip(),
            created_at=str(data.get("created_at") or "").strip(),
            status=str(data.get("status") or "").strip(),
            root_cause_title=str(data.get("root_cause_title") or "").strip(),
            primary_object=str(data.get("primary_object") or "").strip(),
            actions_summary=acts,
        )


@dataclass(frozen=True)
class BaselineSnapshot:
    captured_at: str
    metrics: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {"captured_at": self.captured_at, "metrics": dict(self.metrics)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BaselineSnapshot":
        m = data.get("metrics") if isinstance(data.get("metrics"), Mapping) else {}
        return cls(
            captured_at=str(data.get("captured_at") or "").strip(),
            metrics=dict(m),
        )


@dataclass(frozen=True)
class InstanceMemory:
    instance_key: str
    updated_at: str = ""
    recent_conclusions: Tuple[MemoryConclusion, ...] = ()
    baseline_snapshots: Tuple[BaselineSnapshot, ...] = ()
    known_patterns: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "instance_key": self.instance_key,
            "updated_at": self.updated_at,
            "recent_conclusions": [c.to_dict() for c in self.recent_conclusions],
            "baseline_snapshots": [s.to_dict() for s in self.baseline_snapshots],
            "known_patterns": list(self.known_patterns),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "InstanceMemory":
        concs = tuple(
            MemoryConclusion.from_dict(x) for x in (data.get("recent_conclusions") or ())
            if isinstance(x, Mapping)
        )
        snaps = tuple(
            BaselineSnapshot.from_dict(x) for x in (data.get("baseline_snapshots") or ())
            if isinstance(x, Mapping)
        )
        pats = tuple(str(x).strip() for x in (data.get("known_patterns") or ()) if str(x).strip())
        return cls(
            instance_key=str(data.get("instance_key") or "default").strip(),
            updated_at=str(data.get("updated_at") or "").strip(),
            recent_conclusions=concs,
            baseline_snapshots=snaps,
            known_patterns=pats,
        )


def memory_path(instance_key: str) -> pathlib.Path:
    return gconfig.state_dir() / MEMORY_DIR / ("%s.json" % _slug(instance_key))


def load_memory(instance_key: str) -> InstanceMemory:
    """加载实例记忆;文件不存在或损坏时返回空 InstanceMemory。"""
    key = instance_key.strip() or "default"
    path = memory_path(key)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, UnicodeDecodeError, ValueError):
        return InstanceMemory(instance_key=key)
    if not isinstance(raw, dict):
        return InstanceMemory(instance_key=key)
    return InstanceMemory.from_dict(raw)


def save_memory(memory: InstanceMemory) -> pathlib.Path:
    """以 0600 权限原子落盘实例记忆。"""
    from .. import io_util
    path = memory_path(memory.instance_key)
    return io_util.atomic_write_0600(path, json.dumps(memory.to_dict(), ensure_ascii=False, indent=2) + "\n")


def record_conclusion(
    instance_key: str,
    pack: ConclusionPack,
    *,
    max_history: int = DEFAULT_MAX_CONCLUSIONS,
) -> InstanceMemory:
    """将一次诊断结论写入实例记忆并滚动保留近 max_history 条。"""
    cur = load_memory(instance_key)
    rc_title = ""
    primary_obj = ""
    acts: List[str] = []
    if pack.judgment is not None:
        roots = pack.judgment.confirmed_root_causes()
        if roots:
            rc_title = "；".join(r.title for r in roots[:2] if r.title)
            primary_obj = "、".join(r.primary_object for r in roots[:2] if r.primary_object)
        acts = ["[%s] %s" % (a.priority, a.text[:60]) for a in pack.judgment.actions[:3]]

    entry = MemoryConclusion(
        pack_id=pack.pack_id,
        created_at=pack.created_at or _now_str(),
        status=pack.status,
        root_cause_title=rc_title,
        primary_object=primary_obj,
        actions_summary=tuple(acts),
    )
    items = (entry,) + tuple(c for c in cur.recent_conclusions if c.pack_id != entry.pack_id)
    updated = InstanceMemory(
        instance_key=cur.instance_key,
        updated_at=_now_str(),
        recent_conclusions=items[:max(1, int(max_history))],
        baseline_snapshots=cur.baseline_snapshots,
        known_patterns=cur.known_patterns,
    )
    save_memory(updated)
    return updated


def record_baseline_snapshot(
    instance_key: str,
    metrics: Mapping[str, Any],
    *,
    captured_at: str = "",
    max_snapshots: int = DEFAULT_MAX_SNAPSHOTS,
) -> InstanceMemory:
    """记录一条核心指标基线快照(滚动保留近 max_snapshots 条)。"""
    cur = load_memory(instance_key)
    snap = BaselineSnapshot(captured_at=captured_at or _now_str(), metrics=dict(metrics))
    snaps = (snap,) + cur.baseline_snapshots
    updated = InstanceMemory(
        instance_key=cur.instance_key,
        updated_at=_now_str(),
        recent_conclusions=cur.recent_conclusions,
        baseline_snapshots=snaps[:max(1, int(max_snapshots))],
        known_patterns=cur.known_patterns,
    )
    save_memory(updated)
    return updated
