"""可选的合成采样。只在回放后端使用，切库和参数校验在选取数据前完成。"""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path


def expand(batch):
    rows = list(batch.get("rows", []))
    for series in batch.get("series", []):
        n = int(series["count"])
        if not 0 <= n <= 10000:
            raise ValueError("采样序列数量越界")
        for i in range(n):
            row = {k: v.replace("{i}", str(i)) if isinstance(v, str) else v for k, v in series["row"].items()}
            if "clock" in series:
                instant = datetime.fromisoformat(series["start"]) + timedelta(seconds=i * series["seconds"])
                row[series["clock"]] = str(instant)
            rows.append(row)
    return rows


def turn():
    signal = Path("/scenario-turn/turn")
    return 2 if signal.exists() and signal.read_text().strip() == "2" else 1


def select(batches, db, params, *, attempt=0):
    if batches is None:
        return None
    for batch in batches:
        if batch.get("db", db) != db or batch.get("attempt", attempt) != attempt:
            continue
        if "turn" in batch and batch["turn"] != turn():
            continue
        if any(str(params.get(k)) != str(v) for k, v in batch.get("params", {}).items()):
            continue
        rows = expand(batch)
        if "order" in batch:
            rows.sort(key=lambda r: r[batch["order"]], reverse=True)
        if "clock" in batch:
            rows = [r for r in rows if params["begin_time"] <= r[batch["clock"]] <= params["end_time"]]
        return rows[:int(params.get("limit", len(rows)))]
    return []


def history(rows, params, databases):
    samples = [r for r in rows if params["begin_time"] <= r["sample_time"] < params["end_time"]]
    target = params.get("datname")
    groups = {}
    for r in samples:
        if r.get("datname") not in databases or (target and r.get("datname") != target):
            continue
        if r.get("client_port") is None or r.get("sessionid") is None or not r.get("xact_start_time"):
            continue
        key = tuple(r.get(k) for k in ("datname", "cn_id", "sessionid", "start_time", "xact_start_time"))
        groups[key] = max(groups.get(key, ""), r["sample_time"])
    detail = []
    for (_, node, sid, _, start), last in groups.items():
        age = int((datetime.fromisoformat(last) - datetime.fromisoformat(start)).total_seconds())
        if age >= int(params["threshold_s"]):
            detail.append(dict(node_id=node, session_id=sid, started=start, last_seen=last, age_seconds=age))
    detail.sort(key=lambda r: (-r["age_seconds"], r["node_id"], r["session_id"], r["started"]))
    stamps = [r["sample_time"] for r in samples]
    totals = dict(sample_points=len({r["sampleid"] for r in samples}), covered_minutes=len({t[:16] for t in stamps}),
                  first_sample=min(stamps, default=None), last_sample=max(stamps, default=None),
                  database_found=sum(not target or name == target for name in databases), matched=len(detail))
    blank = dict.fromkeys(("node_id", "session_id", "started", "last_seen", "age_seconds"))
    return [{**totals, **row} for row in (detail or [blank])[:int(params["limit"])]]
