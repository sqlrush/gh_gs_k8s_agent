"""一个巡检工作目录内的补查回执。原始参数、SQL 和原始结果不写入回执。"""
from __future__ import annotations

import contextlib
import hashlib
import json
import pathlib
import re
import time

from . import workdir


@contextlib.contextmanager
def request(work, entry, values):
    serialized = json.dumps([str(entry), values], sort_keys=True, separators=(",", ":"))
    key = hashlib.sha256(serialized.encode()).hexdigest()
    path = pathlib.Path(work) / ("reading-" + key + ".json")
    # 同一工作目录即同一次登录、同一业务库、同一轮巡检。并发提交也只能有一个调用者。
    try:
        with path.open("x", encoding="utf-8") as fp:
            fp.write("{}")
    except FileExistsError as exc:
        raise ValueError("本次巡检已经请求过该条目和参数，禁止重复取数，请使用台账或保留缺口。") from exc
    row = {"entry": str(entry), "started_ms": int(time.time() * 1000), "status": "未完成"}
    workdir.write_json(path, row)
    try:
        yield row
    except Exception as exc:
        timeout = isinstance(exc, TimeoutError) or re.search(r"超时|timed?\s*out|timeout", str(exc), re.I)
        row["status"] = "超时" if timeout else "失败"
        raise
    else:
        row["status"] = "返回数据" if row.get("rows") else "返回空"
    finally:
        row["finished_ms"] = int(time.time() * 1000)
        workdir.write_json(path, row)


def outcomes(work):
    result = []
    for path in sorted(pathlib.Path(work).glob("reading-*.json")):
        try:
            row = workdir.read_json(path)
        except (OSError, ValueError):
            row = None
        result.append(row if isinstance(row, dict) and row.get("status") else {"status": "未完成"})
    return result


_OBJECT = re.compile(r"(?<![\w.])([A-Za-z_]\w*\.[A-Za-z_]\w*)(?![\w.])")
_INDEX = re.compile(r"全部索引|所有索引|索引.{0,6}(?:总计|合计|总占用|总大小|总容量)", re.I)


def index_totals(state, ledger):
    """原文要核对索引合计占用的每个对象与实测总量(字节);没量到的为 None。原文没问这件事为空。"""
    text = str((state.get("trigger") or {}).get("text") or "")
    if not (_INDEX.search(text) and re.search(r"占用|字节|容量|大小|空间", text)):
        return []
    rows = [it for it in getattr(ledger, "items", ()) if it.kind == "measured" and it.confirmed
            and it.metric in ("index_bytes", "indexes_bytes") and type(it.value) in (int, float) and it.value >= 0]
    return [(target, next((it.value for it in rows if target in it.objects), None))
            for target in dict.fromkeys(_OBJECT.findall(text))]


def missing(state, ledger):
    """只有同一目标的实测总量才算完成。容量榜、单索引大小和表大小不能替代。"""
    return ["%s 全部索引合计占用未核实，无法判断是否超过阈值" % target
            for target, size in index_totals(state, ledger) if size is None]


def login_slots(ledger, profile):
    """保留本次登录建档的首样，复用档案、时间不可证时不能用作本轮读数。"""
    import datetime as dt
    from ..evidence.ledger import EvidenceItem, append_items
    from . import fill_eta

    if getattr(profile, "instance_key", "") != ledger.instance_key:
        return ledger
    try:
        captured = dt.datetime.fromisoformat(profile.built_at)
        if (not captured.tzinfo or not ledger.started_at <= captured.timestamp() <= time.time()):
            return ledger
    except (ValueError, TypeError, AttributeError, OverflowError):
        return ledger
    rows = (getattr(getattr(profile, "config_layer", None), "replication", {}) or {}).get("slots") or []
    facts = []
    for row in rows[:16]:
        if not isinstance(row, dict) or str(row.get("active")).lower() not in ("t", "f", "true", "false", "1", "0"):
            continue
        wal = fill_eta.walslots()
        slot = wal.check_slot(row, wal.Thresholds())
        if (not slot.retains_wal or not slot.restart_lsn or slot.lag is None or
                not re.fullmatch("[a-z0-9_]{1,63}", slot.name)):
            continue
        unit, scale = ("GiB", 1 << 30) if slot.lag >= 1 << 30 else ("MiB", 1 << 20)
        summary = "登录建档首样，复制槽 %s %s restart_lsn=%s 保留 %.2f %s（%d 字节）" % (
            slot.name, "活跃" if slot.active else "未活跃", slot.restart_lsn, slot.lag / scale, unit, slot.lag)
        facts.append(EvidenceItem(id="", source="inspect.login_slots", summary=summary, category="WAL",
                                  metric="slot_lag_bytes", value=slot.lag, objects=(slot.name,), ts=profile.built_at))
    return append_items(ledger, sorted(facts, key=lambda it: -it.value)[:5])


_SLOT_SAMPLE = re.compile(r"([a-z0-9_]+) (未活跃|活跃) restart_lsn=([0-9A-Fa-f]+/[0-9A-Fa-f]+) "
                          r"保留 [0-9.]+ [GM]iB（(\d+) 字节）")


def stalled_slot(finding, items):
    """同一槽两次均不活跃、位置未动且积压增加才判恶化。活跃或缺样本不从案例推断。"""
    name = getattr(finding, "metric", "").removeprefix("复制槽 ")
    first = last = None
    for it in items:
        if getattr(it, "kind", "") != "measured" or not getattr(it, "confirmed", False):
            continue
        source = getattr(it, "source", "")
        if source == "inspect.login_slots" and getattr(it, "objects", ()) == (name,):
            first = _SLOT_SAMPLE.search(it.summary)
        if source.startswith("record:gaussdb-health") and getattr(it, "category", "") == "Checkpoint / WAL / Archiving":
            for match in _SLOT_SAMPLE.finditer(str(it.value)):
                if match[1] == name:
                    last = match
    return bool(first and last and first[1] == name and first[2] == last[2] == "未活跃" and
                first[3] == last[3] and int(last[4]) > int(first[4]))


def slots_now(ledger):
    """此刻各复制槽的读数 [(槽名, 是否活跃, 保留字节)](保留多的在前)与槽的总数;体检没量到为 ([], 0)。"""
    for it in getattr(ledger, "items", ()) or ():
        if (it.kind == "measured" and it.confirmed and it.source.startswith("record:gaussdb-health")
                and it.category == "Checkpoint / WAL / Archiving"):
            rows = [(m[1], m[2] == "活跃", int(m[4])) for m in _SLOT_SAMPLE.finditer(str(it.value))]
            total = re.search(r"复制槽 (\d+) 个", str(it.value))
            if rows:
                return sorted(rows, key=lambda r: -r[2]), max(len(rows), int(total[1]) if total else 0)
    return [], 0


def slot_case(ledger):
    """复制槽保留风险的先例须与本轮两笔同槽读数相符。其它场景交给原证据门。"""
    cases = (getattr(ledger, "kb_hits", None) or {}).get("precedents", ())
    if not cases or len(cases) != 1 or not isinstance(cases[0], dict):
        return {}
    case = cases[0]
    sections = case.get("sections")
    scene = str(sections.get("现场") or "") if isinstance(sections, dict) else ""
    if not (case.get("id") and case.get("conclusion") == "已确认" and "复制槽" in scene
            and re.search(r"没有活跃|不活跃|未活跃", scene)
            and re.search(r"restart_lsn\s*(?:不变|未推进|未前进)", scene)
            and re.search(r"保留[^。，；]{0,10}(?:增加|增长|上升)", scene)):
        return {}
    first, latest = {}, {}
    for it in ledger.items:
        if getattr(it, "kind", "") != "measured" or not getattr(it, "confirmed", False):
            continue
        if it.source == "inspect.login_slots":
            m = _SLOT_SAMPLE.search(it.summary)
            if m and tuple(it.objects) == (m[1],):
                first[m[1]] = (it.id, m)
        if it.source == "record:gaussdb-health" and it.category == "Checkpoint / WAL / Archiving":
            latest = {m[1]: (it.id, m) for m in _SLOT_SAMPLE.finditer(str(it.value))}
    # 不能用另一个健康槽反驳风险槽，也不能把多槽的读数合并。
    names = [n for n, (_, m) in first.items() if int(m[4]) or (n in latest and int(latest[n][1][4]))]
    if len(names) != 1 or names[0] not in latest or set(latest) != set(first):
        return {}
    name = names[0]
    a, old = first[name]
    b, new = latest[name]
    before, after = int(old[4]), int(new[4])
    lo, hi = (tuple(int(part, 16) for part in m[3].split("/")) for m in (old, new))
    note = "本次实测 %s（%s、%s）保留量从 %d 到 %d 字节，restart_lsn 从 %s 到 %s。" % (
        name, a, b, before, after, old[3], new[3])
    if old[2] == new[2] == "未活跃" and lo == hi and after > before:
        return dict(precedent_matched=True, precedent_id=case["id"],
                    precedent_note=note + "两次均未活跃，位置不变，积压增加。")
    if old[2] == new[2] == "活跃" and hi > lo and after < before:
        return dict(not_adopted_reason="先例是复制槽不活跃且积压增长，" + note + "两次均活跃，位置前进，保留量下降。",
                    rejected_precedent_evidence_ids=[a, b])
    return {}


_LOCK_CLOCKS = re.compile(r"事务已持续 ([0-9]{1,12}(?:\.[0-9]+)?)s，持锁方已空闲 ([0-9]{1,12}(?:\.[0-9]+)?)s")


def lock_clocks(items):
    """同一个阻塞根的两个时钟成对呈现，忽略语句正文及未核实的对象。"""
    lines = []
    for it in items:
        if it.source != "triage.lock_chain" or it.metric != "root_waiters":
            continue
        before_sql = it.summary.partition("持锁方语句")[0]
        pairs = _LOCK_CLOCKS.findall(before_sql)
        if len(pairs) != 1:
            continue
        tx, idle = pairs[0]
        if float(tx) >= float(idle):
            lines.append(f"[{it.id}] 该持锁事务持续 {tx} 秒，其中持锁方已空闲 {idle} 秒。"
                         "这两个时长与等待方语句运行时长分别引用，不能据此推算实际等锁时长。")
        if len(lines) == 2:
            break
    return "".join(line + "\n" for line in lines)


def source_note(ledger):
    """只列确认的实测条数，不把派生指标算成平台直接取数。"""
    items = [it for it in ledger.items if it.confirmed and it.kind == "measured"]
    api = sum(it.source.startswith("api:") and not it.source.startswith("api:inspect.") for it in items)
    health = sum(it.source == "record:gaussdb-health" for it in items)
    counts = [f"{name} {n} 条" for name, n in (("管控接口", api), ("健康检查", health)) if n]
    return lock_clocks(items) + (("台账已确认的实测读数有" + "、".join(counts) +
            "。按实际覆盖范围引用，区分缺失项，不能把已取数的来源整体写成未查。\n") if counts else "")
