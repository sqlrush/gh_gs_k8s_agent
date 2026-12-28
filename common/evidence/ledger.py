"""通用证据台账(EvidenceLedger)与子代理分支结果合并(≤1 KB 硬截断)。

职责:
  1. 统一承载首诊包(TriagePack)、专项子代理分支与确证检查产生的全部带编号证据(E1..En);
  2. 维护响应纪律起点(started_at,分析类 180 秒 / 搜索类 60 秒)与证据门退回计数(retry_count);
  3. 强制校验/裁剪子代理分支返回体 ≤1024 字节,避免主代理上下文膨胀;
  4. 原子 0600 落盘 <state_dir>/evidence/<instance_key>/<ledger_id>.json,并保留最近 30 份。
"""
from __future__ import annotations

import datetime as _dt
import errno
import fcntl
import hashlib
import json
import os
import pathlib
import re
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import config as gconfig
from ..triage.pack import TriagePack

EVIDENCE_DIR = "evidence"
MAX_LEDGER_FILES = 30
MAX_BRANCH_BYTES = 1024
VALID_KINDS = ("measured", "kb_fact", "inferred")
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


def _str_tuple(raw: Any) -> Tuple[str, ...]:
    if isinstance(raw, str):
        return (raw.strip(),) if raw.strip() else ()
    return tuple(str(x).strip() for x in (raw or ()) if str(x).strip())


def _opt_float(val: Any) -> Optional[float]:
    if val is None or str(val).strip() == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class EvidenceItem:
    """台账中的单条证据(E1..En)。仅 kind=='measured' 且 confirmed==True 可用于根因确证。"""
    id: str
    source: str
    summary: str
    kind: str = "measured"
    category: str = ""
    metric: str = ""
    value: Any = None
    baseline: Any = None
    contribution_pct: Optional[float] = None
    objects: Tuple[str, ...] = ()
    confirmed: bool = True
    ts: str = ""
    waiter_pairs: Tuple[Dict[str, str], ...] = ()
    waiter_statements: Tuple[Dict[str, Any], ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            **({"waiter_pairs": list(self.waiter_pairs)} if self.waiter_pairs else {}),
            **({"waiter_statements": list(self.waiter_statements)} if self.waiter_statements else {}),
            "id": self.id,
            "source": self.source,
            "kind": self.kind,
            "category": self.category,
            "metric": self.metric,
            "value": self.value,
            "baseline": self.baseline,
            "contribution_pct": self.contribution_pct,
            "summary": self.summary,
            "objects": list(self.objects),
            "confirmed": self.confirmed,
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceItem":
        kind = str(data.get("kind") or "measured").strip()
        if kind not in VALID_KINDS:
            kind = "inferred"
        return cls(
            id=str(data.get("id") or "").strip(),
            source=str(data.get("source") or "").strip(),
            kind=kind,
            category=str(data.get("category") or "").strip(),
            metric=str(data.get("metric") or "").strip(),
            value=data.get("value"),
            baseline=data.get("baseline"),
            contribution_pct=_opt_float(data.get("contribution_pct")),
            summary=str(data.get("summary") or "").strip(),
            objects=_str_tuple(data.get("objects")),
            confirmed=data.get("confirmed", True) is True,
            ts=str(data.get("ts") or "").strip(),
            waiter_pairs=tuple(dict(pair) for pair in data.get("waiter_pairs") or () if isinstance(pair, Mapping)),
            waiter_statements=tuple(dict(s) for s in data.get("waiter_statements") or () if isinstance(s, Mapping)),
        )


@dataclass(frozen=True)
class BranchResult:
    """子代理单支查证返回包(裁剪后严格 ≤1024 字节)。"""
    branch_id: str
    skill: str
    status: str = "ok"              # ok / error / timeout / skipped
    hypothesis_verdict: str = "inconclusive"  # supported / refuted / inconclusive
    summary: str = ""
    evidence: Tuple[EvidenceItem, ...] = ()
    raw_bytes: int = 0
    truncated: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "skill": self.skill,
            "status": self.status,
            "hypothesis_verdict": self.hypothesis_verdict,
            "summary": self.summary,
            "evidence": [e.to_dict() for e in self.evidence],
            "raw_bytes": self.raw_bytes,
            "truncated": self.truncated,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BranchResult":
        evs = tuple(
            EvidenceItem.from_dict(x) for x in (data.get("evidence") or ())
            if isinstance(x, Mapping)
        )
        return cls(
            branch_id=str(data.get("branch_id") or "").strip() or "B0",
            skill=str(data.get("skill") or "").strip(),
            status=str(data.get("status") or "ok").strip(),
            hypothesis_verdict=str(data.get("hypothesis_verdict") or "inconclusive").strip(),
            summary=str(data.get("summary") or "").strip(),
            evidence=evs,
            raw_bytes=int(data.get("raw_bytes") or 0),
            truncated=bool(data.get("truncated", False)),
        )


def _trim_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= 4:
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    return raw[: max_bytes - 3].decode("utf-8", errors="ignore").rstrip() + "…"


def _branch_items(raw_evs, branch_id, truncated):
    items: List[EvidenceItem] = []
    for x in raw_evs[:6]:
        ev_sum = str(x.get("summary") or "").strip()
        if truncated:
            ev_sum = _trim_utf8(ev_sum, 120)
        source = str(x.get("source") or f"branch:{branch_id}").strip()
        kind = str(x.get("kind") or "measured").strip()
        # 父首诊锁链、原生风险采样和 record 执行技能记下的实测(source 以「record:」开头)均不可由分支自报登记。
        native_claim = (source in ("triage.lock_chain", "confirm.xact_rollback_risk")
                        or source.startswith("record:")
                        or x.get("metric") == "rollback_observation")
        items.append(EvidenceItem(
            id=str(x.get("id") or "").strip(),
            source=f"branch:{branch_id}" if native_claim else source,
            kind=kind if kind in VALID_KINDS and not native_claim else "inferred",
            category=str(x.get("category") or "").strip(),
            metric=str(x.get("metric") or "").strip(),
            value=x.get("value"),
            baseline=x.get("baseline"),
            contribution_pct=_opt_float(x.get("contribution_pct")),
            summary=ev_sum,
            objects=_str_tuple(x.get("objects"))[:4],
            confirmed=x.get("confirmed", True) is True and not native_claim,
            ts=str(x.get("ts") or "").strip(),
        ))
    return items


def parse_branch_result(raw: Mapping[str, Any], *, max_bytes: int = MAX_BRANCH_BYTES) -> BranchResult:
    """解析并强制裁剪子代理单支返回包至 ≤max_bytes(默认 1024 字节)。"""
    encoded = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    raw_len = len(encoded)
    branch_id = str(raw.get("branch_id") or raw.get("id") or "B0").strip()
    skill = str(raw.get("skill") or "").strip()
    status = str(raw.get("status") or "ok").strip()
    verdict = str(raw.get("hypothesis_verdict") or raw.get("verdict") or "inconclusive").strip()
    summary = str(raw.get("summary") or "").strip()
    raw_evs = [x for x in (raw.get("evidence") or ()) if isinstance(x, Mapping)]

    truncated = raw_len > max_bytes
    items = _branch_items(raw_evs, branch_id, truncated)
    if truncated:
        summary = _trim_utf8(summary, 220)

    res = BranchResult(
        branch_id=branch_id,
        skill=skill,
        status=status,
        hypothesis_verdict=verdict,
        summary=summary,
        evidence=tuple(items),
        raw_bytes=raw_len,
        truncated=truncated,
    )
    # 二次兜底:确保序列化后的有效负载严格不超过 max_bytes
    while len(json.dumps(res.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > max_bytes:
        truncated = True
        if len(items) > 1:
            items.pop()
        elif len(summary.encode("utf-8")) > 80:
            summary = _trim_utf8(summary, max(40, len(summary.encode("utf-8")) // 2))
        elif items:
            first = items[0]
            items = [EvidenceItem(
                id=first.id, source=first.source, kind=first.kind,
                summary=_trim_utf8(first.summary, 48), confirmed=first.confirmed,
            )]
            break
        else:
            break
        res = BranchResult(
            branch_id=branch_id, skill=skill, status=status,
            hypothesis_verdict=verdict, summary=summary,
            evidence=tuple(items), raw_bytes=raw_len, truncated=truncated,
        )
    return res


@dataclass(frozen=True)
class EvidenceLedger:
    """一次诊断会话的通用证据台账。"""
    ledger_id: str
    instance_key: str
    env_summary: str
    eval_window: Dict[str, Any] = field(default_factory=dict)
    started_at: float = 0.0
    items: Tuple[EvidenceItem, ...] = ()
    kb_hits: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    timeline: Tuple[Dict[str, Any], ...] = ()
    skipped_items: Tuple[str, ...] = ()
    reliability_warnings: Tuple[str, ...] = ()
    retry_count: int = 0
    branches: Tuple[BranchResult, ...] = ()
    pack_detail_file: str = ""
    stop_code: str = ""
    triage_summary: str = ""
    query_text: str = ""
    session_digest: str = ""
    compound_leads: Tuple[str, ...] = ()   # 非空表示首轮多线索、本轮已自动延长到复合档(v1.6.1)
    # 巡检档标记(v1.7.0,common/inspect 写入):非空表示这份台账属于一次巡检,证据门、写作素材与截止线按巡检档走。
    # 为空时不落盘这个键,诊断台账与 1.6.2 逐字节一致。
    inspect: Mapping[str, Any] = field(default_factory=dict)
    # 待补证据节(v1.7.1):本问题提交的白名单申请(类型 whitelist_proposal,common/evidence/wl_proposals.py 写入)。
    # 为空时不落盘这个键,没有申请的台账与 1.7.0 逐字节一致。
    wl_proposals: Tuple[Dict[str, Any], ...] = ()
    # 不予执行的现成条目(v1.7.2):检索带 --ledger 时,覆盖所需数据、但不予执行的白名单条目(编号、名称、原因),
    # 写作素材与截止兜底据此如实说明(wl_proposals.attach_blocked 写入)。为空时不落盘这个键。
    wl_blocked: Tuple[Dict[str, Any], ...] = ()
    # 读不到的视图(v1.7.2 rc7):检索带 --ledger 时,确认没有可执行条目能读的系统视图(按族去重,wl/missing_hold.py 写入);
    # 已提醒的视图:render 已为它拦过一次「先申请,再交判断」的族(同一族只拦一次)。为空时都不落盘。
    wl_unreadable: Tuple[str, ...] = ()
    wl_held: Tuple[str, ...] = ()
    # 已提示升级(v1.7.3 rc8):render 曾因台账里有现成确证组合,把放行的潜在根因退回过一次(evidence/upgrade_hold.py)。
    # 为假时不落盘
    upgrade_held: bool = False
    # 检索命中(v1.7.7 P2):检索带 --ledger 时命中的可执行条目 / 技能入口(编号、名称、判定、怎么执行、当时要什么),
    # 已提醒补查:render 已为「还差什么」里点到、能查未查的数据拦过一次(evidence/probe_first.py)。为空 / 为假时不落盘
    wl_found: Tuple[Dict[str, Any], ...] = ()
    probe_held: bool = False

    @property
    def is_inspect(self) -> bool:
        return bool(self.inspect)

    @property
    def topics(self) -> Optional[frozenset]:
        """巡检台账的现象画像主题(候选原因按它开关,不再读原话);诊断台账为 None,与 1.6.2 一致。"""
        raw = self.inspect.get("topics") if self.inspect else None
        return frozenset(str(t) for t in raw) if isinstance(raw, (list, tuple)) else None

    def by_id(self) -> Dict[str, EvidenceItem]:
        return {it.id: it for it in self.items if it.id}

    def measured_confirmed_ids(self) -> Tuple[str, ...]:
        return tuple(it.id for it in self.items if it.id and it.kind == "measured" and it.confirmed)

    def confirmed_ids(self) -> Tuple[str, ...]:
        return tuple(it.id for it in self.items if it.id and it.confirmed)

    def kb_hit_ids(self) -> Tuple[str, ...]:
        seen: List[str] = []
        for group in self.kb_hits.values():
            if not isinstance(group, list):
                continue
            for row in group:
                if isinstance(row, Mapping):
                    rid = str(row.get("id") or "").strip()
                    if rid and rid not in seen:
                        seen.append(rid)
        return tuple(seen)

    def next_seq(self) -> int:
        mx = 0
        for it in self.items:
            m = re.match(r"^E(\d+)$", it.id)
            if m:
                mx = max(mx, int(m.group(1)))
        return mx + 1

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ledger_id": self.ledger_id,
            "instance_key": self.instance_key,
            "env_summary": self.env_summary,
            "eval_window": dict(self.eval_window),
            "started_at": round(self.started_at, 3),
            "items": [it.to_dict() for it in self.items],
            "kb_hits": self.kb_hits,
            "timeline": [dict(t) for t in self.timeline],
            "skipped_items": list(self.skipped_items),
            "reliability_warnings": list(self.reliability_warnings),
            "retry_count": self.retry_count,
            "branches": [b.to_dict() for b in self.branches],
            "pack_detail_file": self.pack_detail_file,
            "stop_code": self.stop_code,
            "triage_summary": self.triage_summary,
            "query_text": self.query_text,
            "session_digest": self.session_digest,
            "compound_leads": list(self.compound_leads),
            **({"inspect": dict(self.inspect)} if self.inspect else {}),
            **({"wl_proposals": [dict(p) for p in self.wl_proposals]} if self.wl_proposals else {}),
            **({"wl_blocked": [dict(b) for b in self.wl_blocked]} if self.wl_blocked else {}),
            **({"wl_unreadable": list(self.wl_unreadable)} if self.wl_unreadable else {}),
            **({"wl_held": list(self.wl_held)} if self.wl_held else {}),
            **({"upgrade_held": True} if self.upgrade_held else {}),
            **({"wl_found": [dict(f) for f in self.wl_found]} if self.wl_found else {}),
            **({"probe_held": True} if self.probe_held else {}),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "EvidenceLedger":
        items = tuple(
            EvidenceItem.from_dict(x) for x in (data.get("items") or ())
            if isinstance(x, Mapping)
        )
        branches = tuple(
            BranchResult.from_dict(x) for x in (data.get("branches") or ())
            if isinstance(x, Mapping)
        )
        kb_hits = data.get("kb_hits") if isinstance(data.get("kb_hits"), Mapping) else {}
        return cls(
            ledger_id=str(data.get("ledger_id") or "").strip(),
            instance_key=str(data.get("instance_key") or "default").strip(),
            env_summary=str(data.get("env_summary") or "").strip(),
            eval_window=dict(data.get("eval_window") or {}),
            started_at=float(data.get("started_at") or 0.0),
            items=items,
            kb_hits={str(k): list(v) for k, v in kb_hits.items() if isinstance(v, list)},
            timeline=tuple(dict(t) for t in (data.get("timeline") or ()) if isinstance(t, Mapping)),
            skipped_items=_str_tuple(data.get("skipped_items")),
            reliability_warnings=_str_tuple(data.get("reliability_warnings")),
            retry_count=max(0, int(data.get("retry_count") or 0)),
            branches=branches,
            pack_detail_file=str(data.get("pack_detail_file") or "").strip(),
            stop_code=str(data.get("stop_code") or "").strip(),
            triage_summary=str(data.get("triage_summary") or "").strip(),
            query_text=str(data.get("query_text") or "").strip(),
            session_digest=str(data.get("session_digest") or ""),
            compound_leads=_str_tuple(data.get("compound_leads")),
            inspect=dict(data.get("inspect")) if isinstance(data.get("inspect"), Mapping) else {},
            wl_proposals=tuple(dict(p) for p in data.get("wl_proposals") or () if isinstance(p, Mapping)),
            wl_blocked=tuple(dict(b) for b in data.get("wl_blocked") or () if isinstance(b, Mapping)),
            wl_unreadable=_str_tuple(data.get("wl_unreadable")),
            wl_held=_str_tuple(data.get("wl_held")),
            upgrade_held=data.get("upgrade_held") is True,
            wl_found=tuple(dict(f) for f in data.get("wl_found") or () if isinstance(f, Mapping)),
            probe_held=data.get("probe_held") is True,
        )


def _session_digest(handle: str) -> str:
    return hashlib.sha256(handle.encode()).hexdigest() if handle else ""


def from_triage_pack(pack: TriagePack, *, triage_summary: str = "", query_text: str = "",
                     session_handle: str = "") -> EvidenceLedger:
    """将首诊包(TriagePack)转换为通用证据台账(EvidenceLedger)。"""
    items = tuple(
        EvidenceItem(
            id=ev.id,
            source=ev.source,
            ts=getattr(ev, "ts", ""),
            kind=ev.kind if ev.kind in VALID_KINDS else "inferred",
            category=ev.category,
            metric=ev.metric,
            value=ev.value,
            baseline=ev.baseline,
            contribution_pct=ev.contribution_pct,
            summary=ev.summary,
            objects=ev.objects,
            confirmed=ev.confirmed,
            waiter_pairs=getattr(ev, "waiter_pairs", ()),
            waiter_statements=getattr(ev, "waiter_statements", ()),
        )
        for ev in pack.evidence
    )
    return EvidenceLedger(
        ledger_id=pack.pack_id or _dt.datetime.now().strftime("L-%Y%m%d-%H%M%S"),
        instance_key=pack.instance_key or "default",
        env_summary=pack.env_summary,
        eval_window=dict(pack.eval_window),
        started_at=pack.started_at or time.time(),
        items=items,
        kb_hits={k: list(v) for k, v in (pack.kb_hits or {}).items()},
        timeline=tuple(t.to_dict() for t in pack.timeline),
        skipped_items=pack.skipped_items,
        reliability_warnings=pack.reliability.warnings,
        retry_count=0,
        branches=(),
        pack_detail_file=pack.detail_file,
        stop_code=pack.stop_decision.code,
        triage_summary=triage_summary,
        query_text=query_text,
        session_digest=_session_digest(session_handle),
        compound_leads=pack.compound.leads if pack.compound.extended else (),
    )


def append_items(ledger: EvidenceLedger, new_items: Sequence[EvidenceItem]) -> EvidenceLedger:
    """不可变追加证据条目,自动分配连续编号 E<n>。"""
    if not new_items:
        return ledger
    seq = ledger.next_seq()
    existing = set(ledger.by_id().keys())
    added: List[EvidenceItem] = []
    for it in new_items:
        eid = it.id
        if not eid or eid in existing:
            while f"E{seq}" in existing:
                seq += 1
            eid = f"E{seq}"
            seq += 1
        existing.add(eid)
        added.append(EvidenceItem(
            id=eid, source=it.source, summary=it.summary, kind=it.kind,
            category=it.category, metric=it.metric, value=it.value,
            baseline=it.baseline, contribution_pct=it.contribution_pct,
            objects=it.objects, confirmed=it.confirmed, ts=it.ts,
        ))
    return replace(ledger, items=ledger.items + tuple(added))


def merge_branch_results(
    ledger: EvidenceLedger,
    raw_branches: Sequence[Mapping[str, Any]],
    *,
    max_branch_bytes: int = MAX_BRANCH_BYTES,
) -> EvidenceLedger:
    """校验/裁剪子代理分支返回(每支 ≤1 KB)后不可变合入台账。"""
    parsed: List[BranchResult] = []
    new_evs: List[EvidenceItem] = []
    for raw in raw_branches:
        if not isinstance(raw, Mapping):
            continue
        br = parse_branch_result(raw, max_bytes=max_branch_bytes)
        if any(b.branch_id == br.branch_id and b == br for b in ledger.branches + tuple(parsed)):
            continue
        parsed.append(br)
        if br.status != "ok":
            continue
        for ev in br.evidence:
            new_evs.append(ev)
    updated = append_items(ledger, new_evs)
    return replace(updated, branches=updated.branches + tuple(parsed))


def with_retry_count(ledger: EvidenceLedger, retry_count: int) -> EvidenceLedger:
    """返回更新了 retry_count 的新台账(用于证据门退回计数)。"""
    return replace(ledger, retry_count=max(0, int(retry_count)))


def _ledger_dir(instance_key: str) -> pathlib.Path:
    return gconfig.state_dir() / EVIDENCE_DIR / _slug(instance_key)


def _read_native_record(path: pathlib.Path) -> dict:
    """从状态目录逐级打开固定路径；仅接受普通文件和实际目录。"""
    state = gconfig.state_dir()
    parts = path.relative_to(state).parts
    with ExitStack() as opened:
        directory = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        opened.callback(os.close, directory)
        for name in parts[:-1]:
            directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            opened.callback(os.close, directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, encoding="utf-8") as record:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("首诊记录类型无效")
            data = json.load(record)
    if not isinstance(data, dict):
        raise ValueError("首诊记录格式无效")
    return data


def load_session_ledger(ledger_path: str, *, instance_key: str, session_handle: str) -> EvidenceLedger:
    """只读本会话首诊建的台账：路径须是本实例台账目录里的首诊台账，会话须是建台账的那个(detail 用)。"""
    path = pathlib.Path(ledger_path)
    ledger_dir = _ledger_dir(instance_key)
    state = gconfig.state_dir()
    canonical_dir = state.resolve() / ledger_dir.relative_to(state)
    if (instance_key != _slug(instance_key) or path.parent not in (ledger_dir, canonical_dir)
            or not re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{12}\.json", path.name)):
        raise ValueError("请使用本次首诊返回的台账路径")
    ledger = EvidenceLedger.from_dict(_read_native_record(ledger_dir / path.name))
    if not session_handle or not ledger.session_digest:
        raise ValueError("缺少首诊会话记录，请在当前会话重新首诊")
    if (ledger.instance_key != instance_key or ledger.ledger_id != path.stem
            or ledger.session_digest != _session_digest(session_handle)):
        raise ValueError("这份台账不属于本次首诊会话")
    return ledger


def load_triage_detail(ledger_path: str, *, instance_key: str, session_handle: str) -> dict:
    """只读本会话首诊登记的原始明细，台账与明细须属于同一轮。"""
    ledger = load_session_ledger(ledger_path, instance_key=instance_key, session_handle=session_handle)
    expected = gconfig.state_dir() / "details" / "triage" / f"{ledger.ledger_id}-{instance_key}.json"
    if pathlib.Path(ledger.pack_detail_file) != expected:
        raise ValueError("台账没有登记本轮的首诊明细")
    detail = _read_native_record(expected)
    if detail.get("pack_id") != ledger.ledger_id or detail.get("instance_key") != instance_key:
        raise ValueError("首诊明细与本次台账不匹配")
    return detail


def _atomic_write_json(path: pathlib.Path, payload: Mapping[str, Any]) -> pathlib.Path:
    from .. import io_util
    return io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def save_ledger(ledger: EvidenceLedger) -> pathlib.Path:
    """以 0600 权限原子落盘台账并同步 latest.json,保留近 30 份。"""
    root = _ledger_dir(ledger.instance_key)
    data = ledger.to_dict()
    path = _atomic_write_json(root / ("%s.json" % _slug(ledger.ledger_id or "ledger")), data)
    _atomic_write_json(root / "latest.json", data)
    files = sorted(
        (p for p in root.glob("*.json") if p.name != "latest.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in files[MAX_LEDGER_FILES:]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def load_ledger(path_or_id: str, *, instance_key: Optional[str] = None) -> EvidenceLedger:
    """按完整路径或 (instance_key, ledger_id/'latest') 加载台账。"""
    path = _resolve_path(path_or_id, instance_key)
    ledger = EvidenceLedger.from_dict(json.loads(path.read_text(encoding="utf-8")))
    if path.parent == _ledger_dir(ledger.instance_key).resolve():
        return ledger
    state = _external_state(ledger)
    if state.is_file():
        saved = EvidenceLedger.from_dict(json.loads(state.read_text(encoding="utf-8")))
        return with_retry_count(ledger, max(ledger.retry_count, saved.retry_count))
    return ledger


def _external_state(ledger: EvidenceLedger) -> pathlib.Path:
    identity = json.dumps([ledger.instance_key, ledger.ledger_id, round(ledger.started_at, 3)])
    key = hashlib.sha256(identity.encode()).hexdigest()
    return _ledger_dir(ledger.instance_key) / "external" / (key + ".json")


def _resolve_path(path_or_id: str, instance_key: Optional[str]) -> pathlib.Path:
    path = pathlib.Path(path_or_id)
    if not path.is_file() and instance_key:
        path = _ledger_dir(instance_key) / ("%s.json" % _slug(path_or_id))
    if not path.is_file():
        raise FileNotFoundError("找不到证据台账: %s" % path_or_id)
    return path.resolve()


def update_ledger(path_or_id: str, original: EvidenceLedger,
                  update: Callable[[EvidenceLedger], EvidenceLedger]) -> Tuple[EvidenceLedger, pathlib.Path]:
    """在原台账上串行读改写，避免并发退回或追加证据时覆盖前一次修改。"""
    from .. import io_util
    path = _resolve_path(path_or_id, original.instance_key)
    root = _ledger_dir(original.instance_key)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        raw = json.loads(path.read_text(encoding="utf-8"))
        current = load_ledger(str(path))
        if current.ledger_id != original.ledger_id or current.instance_key != original.instance_key:
            raise ValueError("台账已切换，请重新读取后提交")
        updated = update(current)
        payload = {**raw, **updated.to_dict()}
        native = root / ("%s.json" % _slug(current.ledger_id or "ledger"))
        latest = root / "latest.json"
        if path in (native.resolve(), latest.resolve()):
            _atomic_write_json(native, payload)
            if not latest.exists() or load_ledger(str(latest)).ledger_id == current.ledger_id:
                _atomic_write_json(latest, payload)
        else:
            state = _external_state(current)
            _atomic_write_json(state, payload)
            try:
                io_util.atomic_write_0600(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                                          dir_mode=None)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise
                return updated, state
        return updated, path
