"""把同一实例近期登录快照中的对象与台账对照。快照只能给出核查线索。"""
from __future__ import annotations

from datetime import datetime
import re

from ..env_profile import apps, store
from . import action_defaults, db_clock_text

NAME = re.compile(r"[\w$.-]{1,63}", re.ASCII)
JOB = re.compile(r"用户=([\w$.-]{1,63})，应用=JobWorker(?:，|）)", re.ASCII)
BATCH = re.compile(r"batch|settle|scheduler|job", re.I)


def _worker(items, jobs, db):
    used = []
    for item in items:
        if (item.source.split(" ", 1)[0] != "record:gaussdb-memanalyze" or item.category != "L3 会话" or
                item.metric != "已用" or not item.objects or not re.fullmatch(r"\d+(?:\.\d+)?", item.objects[0])):
            continue
        user = JOB.search(item.summary)
        size = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)i?B", str(item.value), re.I)
        if user and size:
            used.append((float(size[1]) * (1024 ** " KMGT".index(size[2].upper() or " ")), item, user[1]))
    if not used:
        return ""
    _, worker, owner = max(used, key=lambda x: x[0])
    matches = [str(j.get("job_id", "")) for j in jobs if isinstance(j, dict) and j.get("log_user") == owner
               and j.get("dbname") == db and j.get("job_status") == "r"]
    if len(matches) != 1 or not re.fullmatch(r"\d{1,18}", matches[0]):
        return ""
    return (f"作业 {matches[0]} 在该库的运行属主与 JobWorker 会话 {worker.objects[0]} 相同。"
            "请核对调用过程与入参，不能仅凭属主认定归属。按会话复采 SPI Proc 内存，检查异常分支和循环退出条件。"
            "确认关联后由调度负责人经审批人工暂停该作业，" + action_defaults.elements("作业") + "暂停后核对内存回落和下次调度。")


def _applications(rows):
    groups = apps.by_app(rows)
    autonomous = next((a for a in groups if a["app_name"].lower() == "autonomoustransaction"), None)
    if not autonomous or autonomous["conn_cnt"] < 2:
        return ""
    batches = ["%s 活跃 %d 条" % (a["app_name"], a["states"]["active"]) for a in groups
               if NAME.fullmatch(a["app_name"]) and BATCH.search(a["app_name"]) and a["states"].get("active", 0) > 0]
    if not batches:
        return ""
    return ("自治事务连接 %d 条，%s。应用连接池和实例连接上限须分开核对。"
            "按同一时段对照批次启动、调用参数、持锁者轮换及等待队列，确认是否集中访问同一行。"
            "另查表页数和页锁等待，不能由行锁断言页争用。请应用方先限制批次并发，再复测等待和连接回收。"
            % (autonomous["conn_cnt"], "、".join(batches[:3])))


def supplement(ledger, visible=None):
    query = ledger.query_text or ""
    if ledger.is_inspect or not ledger.started_at or not re.search("内存|连接池|取号|自治事务|作业|批次", query):
        return ""
    profile = store.load_profile(ledger.instance_key)
    if not profile or profile.instance_key != ledger.instance_key:
        return ""
    try:
        captured = datetime.fromisoformat(profile.built_at)
        if not captured.tzinfo or not 0 <= ledger.started_at - captured.timestamp() <= 300:
            return ""
    except (TypeError, ValueError, OverflowError):
        return ""
    cfg = profile.config_layer
    items = [i for i in ledger.items if i.kind == "measured" and i.confirmed and (visible is None or i.id in visible)]
    if not items:
        return ""
    db = ledger.instance_key.rpartition("__")[2]
    context = _worker(items, cfg.scheduled_jobs, db) if db and re.search("内存|作业", query) else ""
    if not context and re.search("连接池|取号|自治事务", query):
        context = _applications(cfg.apps)
    if not context:
        return ""
    return "登录快照（%s，不与其他时点合计）中，%s" % (_snapshot_time(profile), context)


def _snapshot_time(profile):
    """建档时刻是容器本机钟:按档案里的库钟偏移换成库钟点;换不了不写钟点(v1.7.7 P4c:两种钟点曾混写在一句里)。"""
    text, on_db = db_clock_text.to_db(profile.built_at, profile)
    return "数据库时间 %s" % text if on_db else "登录建档那一刻"
