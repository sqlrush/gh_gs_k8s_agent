"""首诊预算不足时的历史对照。案例号仅作明细定位，图路径不构成实测。"""
from __future__ import annotations

import re
from typing import Tuple


def _key(value):
    return str(value or "").removeprefix("case:").strip()


def _label(key, keys, fallback):
    if len(key.encode()) <= 42 and not re.search(r"\s", key):
        return key
    short = re.match(r"[A-Za-z]+\d*-\d+(?=-)", key)
    if short and sum(k.startswith(short[0] + "-") or k == short[0] for k in keys) == 1:
        return short[0]
    return fallback


def brief_candidates(hits, evidence, *, byte_limit=256) -> Tuple[str, ...]:
    cases = {_key(c["id"]): c for c in hits.get("precedents", ()) if c.get("id")}
    paths = {}
    for path in hits.get("graph_paths", ()):
        for raw in path.get("cases", ()):
            if _key(raw):
                paths.setdefault(_key(raw), path)
    keys = dict.fromkeys((*cases, *paths))
    if not keys:
        return ()
    key = next((k for k in cases if k in paths), next(iter(paths or cases)))
    source = ("原文+" if key in cases else "") + "图谱待核" if key in paths else "先例待核"
    fallback = "先例第%d条" % (list(cases).index(key) + 1) if key in cases else "图谱第1条"
    label = _label(key, keys, fallback)
    case, path = cases.get(key, {}), paths.get(key, {})
    condition = case.get("distinguishing_evidence") or path.get("symptom") or "版本与症状"
    prefix = f"{source} {label}｜对照" if evidence else f"{source} {label}｜待查"
    tail = "。未核勿套用。"
    room = byte_limit - len((prefix + tail).encode())
    if room < 12:
        return ()
    raw = " ".join(str(condition).split()).encode()
    shown = raw.decode() if len(raw) <= room else raw[:room - 3].decode(errors="ignore") + "…"
    return (prefix + shown + tail,)
