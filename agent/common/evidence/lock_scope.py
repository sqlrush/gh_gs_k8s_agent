"""依据实测的表、持锁者及锁记录核对锁粒度与数量。"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Mapping

from ..kb.text import normalize
from ..lockmodes import LOCK_MODES
from ..sqlqualify import comparison_tokens
from ..triage import waiter_digest
from ..triage.lock_chain import estimated_lock_seconds
from . import action_policy

QUALIFIED_TABLE = r'[a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*'
_TABLE_LINK = r"\s*(?:表|上|中|内|的|一共|共计|合计|共有|持有?|实测|有|为|\s)*"
TABLE_LOCK = re.compile(r"(?P<table>" + QUALIFIED_TABLE + r"|该表|此表|这张表)" + _TABLE_LINK +
                        r"(?:(?P<count>\d+)\s*(?:个|把)\s*)?(?P<level>表级)?(?P<mode>写)?(?:事务)?锁", re.I | re.ASCII)
_WRITE_MODES = set(LOCK_MODES) - {"AccessShareLock", "RowShareLock"}
_COUNTED_LOCKS = r"(?P<count>\d+)\s*个\s*(?P<mode>写|读|行级|表级|行|表)?锁"
_TABLE_LOCK_COUNTS = tuple(re.compile(pattern, re.I | re.ASCII) for pattern in (
    r"(?P<table>" + QUALIFIED_TABLE + r")" + _TABLE_LINK + _COUNTED_LOCKS,
    _COUNTED_LOCKS + r"\s*(?:均|都|全)?(?:在|位于|落在|来自|归属(?:于)?|属于)\s*(?P<table>" + QUALIFIED_TABLE + r")",
))


TYPED_ID = re.compile(r"(?<![\w$])(?:根会话|会话号?|pid|sessionid|进程号|unique_sql_id|sql(?:_id|_)?)\s*[=:：]?\s*(\d+)(?![\d.])", re.I | re.ASCII)


_PAIR = re.compile(r"^\s*([a-z_][a-z0-9_]*)\s*=\s*(\S.*?)\s*$", re.I)
_NAME_COLUMN = re.compile(r"(?:name|user|role|db|database|app|application|owner|table|relation|schema|slot|job|node)$",
                          re.I)
_BARE_VALUE = re.compile(r"[^\s=，,…]{2,64}")
_NUMERIC_VALUE = re.compile(r"-?\d+(?:\.\d+)?")


def object_names(objects):
    """对象名,连同「列=值」串拆出的部分(v1.7.2 rc7)。白名单取数把一行的对象记成
    「usename=<账号>，application_name=<应用名>，state=idle in transaction」:整串跟判断里写的 <应用名> 对不上。
    拆法:按「，」分段,每段「列=值」——编号列(pid / sessionid / unique_sql_id …)给出「列=值」与值本身,
    名称类的列(应用、账号、库、表、复制槽…)给出值本身(不含空白、不超过 64 字、没被截断的);状态、语句这类不算对象。
    原串排在最前;不是「列=值」串的对象原样返回。不改入参,返回新元组。"""
    out = []
    for obj in objects or ():
        text = str(obj)
        out.append(text)
        if "=" not in text:
            continue
        for part in text.split("，"):
            m = _PAIR.match(part)
            if not m:
                continue
            col, value = m.group(1), m.group(2)
            pair = "%s=%s" % (col, value)
            if TYPED_ID.fullmatch(pair):
                out += [pair, value]
            elif (_NAME_COLUMN.search(col) and _BARE_VALUE.fullmatch(value)
                  and not _NUMERIC_VALUE.fullmatch(value)):
                out.append(value)
    return tuple(dict.fromkeys(out))


def object_identities(row):
    """关联独立采集的同一会话/语句。数量、时长和无类型的其他对象不能作连接键。
    「列=值」串(白名单取数的对象)按 object_names 拆开后再认编号列。"""
    keys = set()
    for value in object_names(row.objects):
        match = TYPED_ID.fullmatch(value.strip())
        if match:
            kind = "sql" if "sql" in value.lower() else "pid"
            keys.add((kind, match[1]))
        elif value.isdecimal():
            if row.source in ("triage.lock_chain", "confirm.root_clues", "confirm.xact_rollback_risk"):
                keys.add(("pid", value))
            elif row.category in ("sql_delta", "topsql"):
                keys.add(("sql", value))
    return keys


def identities_from_text(text):
    return {("sql" if "sql" in m[0].lower() else "pid", m[1]) for m in TYPED_ID.finditer(text)}


def session_targets(primary_object, rows):
    measured = {v for row in rows for kind, v in object_identities(row) if kind == "pid"}
    directed = {v for kind, v in identities_from_text(primary_object) if kind == "pid"}
    primary = action_policy.session_id(primary_object)
    if primary:
        directed.add(primary)
    if not directed:
        directed = {match[1] for row in rows for match in
                    re.finditer(r"(?:阻塞源|根会话)\s*(?:pid|sessionid)?\s*[=:：#]?\s*([0-9]+)", row.summary, re.I)}
    for row in rows:
        if row.source == "triage.lock_chain" and row.metric == "root_waiters" and row.objects:
            # 首诊采集把该阻塞源的 pid 与 sessionid 放在对象两端，中间为应用与表。
            pair = {v for v in (row.objects[0], row.objects[-1]) if v.isdecimal()}
            if directed.intersection(pair):
                directed.update(pair)
    if directed:
        return measured & directed
    return measured if len(measured) == 1 else set()


_RECHECK_WRITE = re.compile(r"回滚|提交|回收|释放连接|断开|终止|中断|取消|强杀|重启|"
                           r"\b(?:rollback|commit|kill|terminate|cancel|delete|update|alter|drop)\b", re.I)
_HOLDER_DONE = re.compile(r"^(?:在|待)?(?:应用侧)?(?:回收|回滚|提交|释放)\s*([a-z_][\w.-]*)\s*"
                          r"(?:的)?(?:空闲|异常)?(?:事务|连接池|连接)(?:完成)?(?:之)?后[，,]", re.I | re.ASCII)


def _read_only_review(action, holder_apps):
    if action.kind != "复查观察" or action_policy.advice_operations(action):
        return False
    step = action.text.strip()
    done = _HOLDER_DONE.match(step)
    if done and done[1] in holder_apps:
        step = step[done.end():]
    prose = " ".join((step, action.why, action.verify, action.rollback, action.risk_reason))
    return bool(re.search(r"复查|核对|检查|查看|观察|确认", step)) and not _RECHECK_WRITE.search(prose)


def _withdraw_blocked(action, locks, selected):
    """根会话是自动清理时(v1.6.2):它不能取消或断开,止血只能落在直接被它挡住、还没拿到锁的等待会话上 ——
    取消该会话正在等锁的语句或请发起方撤回。只放行这一种:不是结束会话、不带别的操作,等待边直接指向该根会话。
    并列的另一种(v1.6.2):根会话是普通业务会话、所选等待方是排队中的排他 DDL(queued_ddl_waiter),其余条件相同。"""
    from ..triage import vacuum_root

    if action.kind == "结束会话" or action_policy.advice_operations(action) or not re.search(r"取消|撤回", action.text):
        return False
    if not locks or not (all(vacuum_root.kind(row) for row in locks) or _queued_ddl_selected(locks, selected)):
        return False
    roots = {v for row in locks for v in (row.objects[0], row.objects[-1]) if v.isdecimal()}
    return all(roots.intersection({str(p.get("holder_sessionid") or ""), str(p.get("holder_pid") or "")})
               for p in selected)


# 根会话是普通业务会话时(v1.6.2):直接等它的只有一条还没拿到锁的排他 DDL、后面还有会话排在 DDL 后面 —— DDL 还没改动
# 任何数据,先取消(或撤回)它就能放行排在它后面的请求。只认请求排他锁、采到的语句是改结构的 DDL(下列动词开头);
# 等锁的普通读写、显式 LOCK TABLE、TRUNCATE / VACUUM FULL 这类不放行,语句没采到也不认。
EXCLUSIVE_DDL_MODE = "AccessExclusiveLock"
_DDL_STATEMENT = re.compile(r"^[\s(]*(ALTER|CREATE|DROP|REINDEX)\b", re.IGNORECASE)


def _number(raw):
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def queued_ddl_waiter(row) -> dict:
    """锁链根会话记录里那条「排队中的排他 DDL」等待边;不是这种情形时返回空 dict。
    条件全按锁链实测:直接等根会话的只有一个会话、它请求的是排他锁、等待方语句里采到的它的语句是 DDL,且后面还有会话
    在排队(锁链记录的等待会话数多于 1,或等待方语句里有会话正等着它)。"""
    if getattr(row, "source", "") != "triage.lock_chain" or getattr(row, "metric", "") != "root_waiters":
        return {}
    objects = tuple(str(o) for o in (getattr(row, "objects", ()) or ()))
    roots = {v for v in (objects[:1] + objects[-1:]) if v.isdecimal()}
    pairs = [p for p in getattr(row, "waiter_pairs", ()) or () if isinstance(p, Mapping)
             and roots.intersection({str(p.get("holder_sessionid") or ""), str(p.get("holder_pid") or "")})]
    sids = {str(p.get("waiter_sessionid") or "").strip() for p in pairs}
    if not roots or len(sids) != 1 or not next(iter(sids)).isdecimal():
        return {}
    if any(str(p.get("waiter_mode") or "").strip() != EXCLUSIVE_DDL_MODE for p in pairs):
        return {}
    waiter = sids | {str(p.get("waiter_pid") or "").strip() for p in pairs} - {""}
    samples = [s for s in getattr(row, "waiter_statements", ()) or () if isinstance(s, Mapping)]
    if not any(str(s.get("sessionid") or "").strip() in sids and _DDL_STATEMENT.match(str(s.get("query") or ""))
               for s in samples):
        return {}
    behind = any(str(s.get("holder_sessionid") or "").strip() in waiter for s in samples)
    count = _number(getattr(row, "value", None))
    return dict(pairs[0]) if behind or (count is not None and count > 1) else {}


def _queued_ddl_selected(locks, selected):
    """所选等待边都是某条锁链记录里「排队中的排他 DDL」那一条。"""
    queued = {str(queued_ddl_waiter(row).get("waiter_sessionid") or "") for row in locks} - {""}
    return bool(selected) and all(str(p.get("waiter_sessionid") or "") in queued for p in selected)


def waiter_review_rows(action, root, rows, ledger):
    """仅为本根只读复查投影父首诊的直接等待端。投影不写回台账或处置目标。"""
    by_id = ledger.by_id()
    witnesses = [by_id[e] for e in root.confirm_check.chain_closed_ids if e in by_id]
    locks = [r for r in witnesses if r.source == "triage.lock_chain" and r.metric == "root_waiters"
             and r.kind == "measured" and r.confirmed and r.objects]
    # 根会话:primary_object 整串是会话号,或描述里点到的会话号(「会话 7（app-b，s.t AccessShareLock）」,v1.7.0)
    holders = ({action_policy.session_id(root.primary_object)}
               | {v for kind, v in identities_from_text(root.primary_object) if kind == "pid"}) - {""}
    locks = [r for r in locks if holders & {r.objects[0], r.objects[-1]}]
    if not locks:
        return rows, ""
    owners = session_targets(root.primary_object, locks)
    target = action_policy.session_id(action.target)
    pairs = [pair for row in locks for pair in row.waiter_pairs]
    holder_apps = {row.objects[1] for row in locks if len(row.objects) > 1}
    waiter_apps = {p["waiter_app"] for p in pairs if p.get("waiter_app")} - holder_apps
    waiter_named = any(re.search(r"(?<![a-z0-9_.-])" + re.escape(app) + r"(?![a-z0-9_.-])",
                                 action.target, re.I) for app in waiter_apps)
    if waiter_named and not _read_only_review(action, holder_apps):
        return rows, "等待方仅可作为本根的复查对象"
    if not target or target in owners:
        return rows, ""
    key = "waiter_sessionid" if re.match(r"\s*(?:session_?id|会话)", action.target, re.I) else "waiter_pid"
    selected = [p for p in pairs if p.get(key) == target]
    seen = {p.get("waiter_sessionid") for r in ledger.items for p in r.waiter_pairs if p.get(key) == target}
    if not selected or len(seen) != 1 or not (_read_only_review(action, holder_apps)
                                              or _withdraw_blocked(action, locks, selected)):
        return rows, "该会话缺少与本根对应的等待端实测，或所列操作超出只读复查"
    allowed = owners | {p[k] for p in selected for k in ("waiter_pid", "waiter_sessionid") if p.get(k)}
    named_ids = {v for kind, v in identities_from_text(action.text) if kind == "pid"}
    if not named_ids <= allowed:
        return rows, "复查所引会话不属于该根的同一条等待边"
    for label, val in re.findall(r"\b(pid|session_?id)\s*[=：:]?\s*(\d+)", action.text, re.I | re.ASCII):
        name = "pid" if label.lower() == "pid" else "sessionid"
        if not any(val in (p.get("waiter_" + name), p.get("holder_" + name)) for p in selected):
            return rows, "复查中的进程号与会话号须分别对应实测字段"
    for pair in selected:
        annotation = re.search(re.escape(target) + r"\s*[（(]([a-z_][\w.-]*)[）)]", action.text, re.I | re.ASCII)
        if annotation and pair.get("waiter_app") != annotation[1]:
            return rows, "复查所列应用与该会话的实测等待端不符"
    extra = [_waiter_review_fact(locks[0], p) for p in selected]
    return [*rows, *extra], ""


def _update_target(sql):
    """只解读可见的单表 UPDATE 和一个字面等值条件，保留字符串值的大小写。"""
    if len(sql) in (160, 300) and not sql.rstrip().endswith(";"):
        return None
    tokens = comparison_tokens(sql)
    if (len(tokens) < 12 or tokens[0] != "update" or tokens[2] != "." or tokens[4] != "set"
            or tokens[-4] != "where" or tokens[-2] != "=" or any(t in tokens for t in (";", "select", "from"))
            or tokens.count("where") != 1):
        return None
    table = tokens[1] + "." + tokens[3]
    if (re.fullmatch(QUALIFIED_TABLE, table) and re.fullmatch(r"[a-z_][a-z0-9_$]*", tokens[-3])
            and re.fullmatch(r"(?:[0-9]+|'(?:[^']|'')*')", tokens[-1])):
        return table, tokens[-3], tokens[-1]
    return None


def _edge_fact(pair):
    kind = pair.get("locktype")
    fields = ["等待方会话 " + str(pair.get("waiter_sessionid") or "未知"),
              "阻塞方会话 " + str(pair.get("holder_sessionid") or "未知"), "锁类型 " + kind]
    if kind in ("relation", "tuple", "page") and pair.get("lock_object"):
        fields.append("锁记录中的表 " + pair["lock_object"])
    if pair.get("locktag") and kind != "transactionid":
        fields.append(("元组锁标识 " if kind == "tuple" else "锁标识 ") + pair["locktag"])
    fields.extend(label + str(pair[key]) for key, label in
                  (("holder_mode", "持有模式 "), ("waiter_mode", "请求模式 ")) if pair.get(key))
    return "，".join(fields)


def _waiter_lines(row, holder, sample, measured_wait):
    """一条等待边：等待方语句与计时；能对上同一行更新时补一句冲突推断。"""
    waiter = sample.get("sessionid") or "未知"
    blocking = sample.get("holder_sessionid") or "未知"
    subject = "等待方会话 " + waiter + ("（%s）" % sample["app"] if sample.get("app") else "")
    sql = sample.get("query") or ""
    parts = [subject + " 等待阻塞方会话 " + blocking, ("当前语句 " + sql) if sql else "没采到等待方语句"]
    if sample.get("query_age_s") is not None:
        parts.append("等待方语句已运行 %ss" % sample["query_age_s"])
        if not measured_wait and estimated_lock_seconds(row, sample) is not None:
            parts.append("这段时间基本都在等锁")
    lines = ["，".join(parts)]
    locktypes = {p.get("locktype") for p in row.waiter_pairs if p.get("holder_sessionid") == blocking
                 and p.get("waiter_sessionid") == waiter}
    target = _update_target(sql)
    if target and holder == target and locktypes.intersection(("transactionid", "tuple")):
        lines.append("会话 %s 与 %s 的 UPDATE 都针对 %s 的 %s = %s，结合这条等待边可推断为同一行更新冲突。" %
                     (blocking, waiter, *target))
    elif target and "transactionid" in locktypes:
        lines.append("等待方的 UPDATE 指向 %s 的 %s = %s，事务号锁记录未定位到具体冲突行。" % target)
    return lines


def _sample_lines(row, shown, merged, measured_wait):
    holder = _update_target(row.summary.partition("，持锁方语句 ")[2])
    samples = row.waiter_statements
    lines = [waiter_digest.waiter_total_line(samples, shown, set(row.objects))] if merged else []
    for sample in shown:
        lines.extend(_waiter_lines(row, holder, sample, measured_wait))
    waiting = None if measured_wait else (lambda sample: estimated_lock_seconds(row, sample) is not None)
    lines.extend(waiter_digest.merged_waiter_lines(merged, waiting=waiting))
    if not samples:
        lines.append("没采到等待方语句")
    # 只逐条写直接锁对和逐条列出的等待方的锁记录;归并的等待方的锁记录一并归并。
    own = (lock for sample in shown for lock in sample.get("locks") or ())
    listed = [p for p in (*row.waiter_pairs, *own) if p.get("locktype")]
    hidden = [lock for s in merged for lock in s.get("locks") or () if lock.get("locktype")]
    direct = {id(p) for p in row.waiter_pairs}
    pairs, rest = waiter_digest.pick(listed, limit=waiter_digest.PAIR_SHOWN, key=waiter_digest.pair_key,
                                     first=lambda p: id(p) in direct)
    lines.extend(_edge_fact(p) for p in pairs)
    lines.extend(waiter_digest.merged_pair_lines((*rest, *hidden)))
    return list(dict.fromkeys(lines))


def lock_sample_material(row, *, measured_wait=False, room=0):
    """逐边说明计时与更新目标；锁模式始终归属于采得它的锁对象。
    等待方多时逐条只列前几个(直接被根会话挡住的优先)，其余按应用、阻塞方和语句归并，总数照实写；
    台账仍是全量，证据门按全量核对。
    room(v1.7.3):素材里另有一段要腾出的字节(如已知缺陷结论)时，等待方逐条再少列几条，让这段说明比原来至少短 room 字节；
    为 0 时与原来逐字相同。"""
    if row.source != "triage.lock_chain" or row.metric != "root_waiters":
        return []
    roots = set(row.objects)
    limit = waiter_digest.WAITER_SHOWN
    cap = waiter_digest.MATERIAL_MAX_BYTES
    while True:
        shown, merged = waiter_digest.pick(row.waiter_statements, limit=limit, key=waiter_digest.waiter_key,
                                           first=lambda s: s.get("holder_sessionid") in roots)
        lines = _sample_lines(row, shown, merged, measured_wait)
        size = waiter_digest.text_bytes(lines)
        if room > 0 and limit == waiter_digest.WAITER_SHOWN:
            cap = min(cap, size - room)
        if not merged or limit <= 1 or size <= cap:
            return lines
        limit -= 1


def _waiter_review_fact(row, pair):
    locktype = pair.get("locktype") or ""
    label = "事务号(transactionid)" if locktype == "transactionid" else locktype
    values = {"pid": pair.get("waiter_pid"), "sessionid": pair.get("waiter_sessionid")}
    subjects = tuple(f"{key}={val}" for key, val in values.items() if val)
    observed = "等待方 %s %s，锁对象 %s %s，等待模式 %s，持有模式 %s" % (
        " / ".join(subjects), pair.get("waiter_app", ""), label, pair.get("lock_object", ""),
        pair.get("waiter_mode", ""), pair.get("holder_mode", ""))
    return replace(row, summary=observed, objects=subjects, value=None, metric="waiter_review", waiter_pairs=(pair,))


def waiter_review_clause(value, rows):
    proof = [p for r in rows if r.metric == "waiter_review" for p in r.waiter_pairs]
    if not proof:
        return False
    intro = _HOLDER_DONE.fullmatch(value + "，")
    if intro:
        return any(r.metric == "root_waiters" and r.waiter_pairs and len(r.objects) > 1
                   and r.objects[1] == intro[1] for r in rows)
    check = re.fullmatch(r"(?:复查|核对|确认|查看)等待(?:会话|方|者)\s*(pid|sessionid)\s*=\s*(\d+)"
                         r"(?:[（(]([\w.-]+)[）)])?\s*是否(?:仍|还|继续)?等(?:待)?事务号", value, re.I | re.ASCII)
    return bool(check and any(p.get("locktype") == "transactionid" and p.get("waiter_" + check[1].lower()) == check[2]
                              and (not check[3] or p.get("waiter_app") == check[3]) for p in proof))


_ROW_KEY = r"[a-z_][a-z0-9_$]*\s*=\s*(?:[0-9]+|'(?:[^']|'')*')"
ROW_LOCK = re.compile(r"(?:(?P<table>" + QUALIFIED_TABLE + r")\s*(?:表(?:上|中|内)?|上|中|内)?\s*(?:对\s*)?"
                       r"(?P<key>[（(][^()（）。，；;]{1,80}=[^()（）。，；;]{1,80}[)）]|" + _ROW_KEY + r")?\s*的?\s*)?"
                       r"(?:行级|记录|元组|行)的?锁", re.I | re.ASCII)
_LOCK_SAMPLE_DOUBT = re.compile(r"未|没有|并非|排除|不确定|是否|可能|需要|待核|建议|请核|历史|先例|案例|"
                                r"\b(?:select|update|insert|delete)\b", re.I | re.ASCII)


def _tuple_sample_matches(sample, table, holders):
    if str(sample.get("locktype", "")).lower() != "tuple" or sample.get("queued_behind") not in (None, False, "", "f"):
        return False
    if any(k in sample and str(sample[k]).lower() not in ("true", "t", "1") for k in ("granted", "holder_granted")):
        return False
    measured = str(sample.get("lock_object") or sample.get("relation") or "").lower()
    sessions = {str(sample[key]) for key in ("holder_pid", "holder_sessionid", "pid") if sample.get(key)}
    return measured == table and (not holders or bool(holders & sessions))


def _reported_row_lock(row, table, key, holders):
    # 首诊只把直接锁对登记为该根的持锁明细；间接边不能证明根会话持有元组锁。
    if row.source == "triage.lock_chain" and row.metric == "root_waiters" and not key:
        if any(_tuple_sample_matches(pair, table, holders) for pair in row.waiter_pairs):
            return True
    value = row.value
    if isinstance(value, Mapping):
        value = value.get("pairs", [value])
    if isinstance(value, (tuple, list)) and any(isinstance(s, Mapping) and "locktype" in s for s in value):
        return not key and any(_tuple_sample_matches(s, table, holders) for s in value if isinstance(s, Mapping))
    row_holders = {v for v in row.objects if v.isdecimal()} | {v for kind, v in object_identities(row) if kind == "pid"}
    if holders and not holders.intersection(row_holders):
        return False
    for clause in re.split(r"[。；;\n]", row.summary):
        if _LOCK_SAMPLE_DOUBT.search(clause) or not re.search(r"采样|实测|测得|明细|记录|核对了|持有", clause):
            continue
        for match in ROW_LOCK.finditer(clause):
            if (match["table"] or "").lower() == table and (not key or key == normalize(match["key"] or "")):
                return True
    return False


def supports_row_lock_claim(text, rows):
    """UPDATE、事务号等待和关系锁均不单独证明某个对象上持有行锁。"""
    matches = tuple(ROW_LOCK.finditer(text))
    if not matches:
        return True
    chain = [r for r in rows if r.source == "triage.lock_chain" and r.metric == "root_waiters"]
    holders = session_targets("", chain) or {v for kind, v in identities_from_text(text) if kind == "pid"}
    tables = {obj.lower() for r in chain for obj in r.objects if re.fullmatch(QUALIFIED_TABLE, obj, re.I)}
    samples = [r for r in rows if r.kind == "measured" and r.confirmed
               and (r.category in ("lock", "lockwait") or r.source == "lockwait.details")]
    for claim in matches:
        table = (claim["table"] or "").lower()
        if not table:
            clause = re.split(r"[，,。；;\n]", text[:claim.start()])[-1]
            named = set(re.findall(QUALIFIED_TABLE, clause.lower(), re.ASCII))
            candidates = named or tables
            if len(candidates) != 1:
                return False
            table = next(iter(candidates))
        if not any(_reported_row_lock(r, table, normalize(claim["key"] or ""), holders) for r in samples):
            return False
    return True


def session_lock_total(row, count_field="write_locks"):
    if (row.source != "confirm.xact_rollback_risk" or row.metric != "rollback_observation" or not row.confirmed
            or row.kind != "measured" or not isinstance(row.value, Mapping)):
        return None
    count = str(row.value.get(count_field, ""))
    if not count.isascii() or not count.isdecimal():
        return None
    holders = {str(row.value[k]) for k in ("pid", "sessionid") if row.value.get(k)}
    return (holders, int(count)) if holders else None


def _granted_locks(row, holders, table, write, table_level):
    direct_chain = row.source == "triage.lock_chain" and row.metric == "root_waiters"
    if not row.confirmed or row.kind != "measured":
        return
    if not direct_chain and row.source not in ("lockwait.pairs", "lockwait.details", "perf.locks"):
        return
    data = row.waiter_pairs if direct_chain else row.value
    if isinstance(data, Mapping):
        data = data.get("pairs", [data])
    for lock in data if isinstance(data, (list, tuple)) else ():
        if not isinstance(lock, Mapping) or lock.get("queued_behind") not in (None, False, "", "f"):
            continue
        flags = [lock[k] for k in ("granted", "holder_granted") if k in lock]
        # lockwait.pairs 的持有方来自已授予的锁；其余来源须有明确授予状态。
        if not flags and not ((direct_chain or row.source == "lockwait.pairs") and lock.get("holder_mode")):
            continue
        if any(str(v).lower() not in ("true", "t", "1") for v in flags):
            continue
        keys = ("holder_pid", "holder_sessionid") if "holder_pid" in lock or "holder_sessionid" in lock else ("pid", "sessionid")
        subjects = {str(lock[k]) for k in keys if lock.get(k)}
        relation = str(lock.get("lock_object") or lock.get("relation") or "").lower()
        mode = lock.get("holder_mode") or lock.get("mode")
        kind = lock.get("locktype")
        kinds = ("relation",) if table_level else ("relation", "tuple")
        if kind in kinds and relation == table and mode in (_WRITE_MODES if write else LOCK_MODES) and subjects & holders:
            yield kind, str(lock.get("locktag") or ""), mode


def _supports_relation_lock(table, count, write, table_level, holders, rows):
    if not holders:
        return False
    if count is None:
        return any(grant for row in rows for grant in _granted_locks(row, holders, table, write, table_level))
    # 冲突对只覆盖所见锁，多个等待者可重复指向同一把。须能覆盖同次会话写锁总数。
    for risk in rows:
        total = session_lock_total(risk, "write_locks" if write else "held_locks")
        if not total or not risk.ts or total[1] != count or not holders & total[0]:
            continue
        grants = {g for row in rows if row.ts == risk.ts
                  for g in _granted_locks(row, holders & total[0], table, write, table_level) if g[1]}
        if count > 0 and len(grants) == count:
            return True
    return False


def supports_table_lock_claim(text, rows):
    scopes = {(m["table"].lower(), int(m["count"]) if m["count"] else None, bool(m["mode"]), bool(m["level"]))
              for m in TABLE_LOCK.finditer(text)}
    scopes.update((m["table"].lower(), int(m["count"]), bool(m["mode"]), False)
                  for m in _TABLE_LOCK_COUNTS[1].finditer(text) if m["mode"] in ("写", ""))
    if not scopes:
        return True
    chains = [r for r in rows if r.source == "triage.lock_chain" and r.metric == "root_waiters"]
    holders = session_targets("", chains or rows)
    tables = {obj.lower() for r in chains for obj in r.objects if re.fullmatch(QUALIFIED_TABLE, obj, re.I)}
    for table, count, write, table_level in scopes:
        if "." not in table:
            if len(tables) != 1:
                return False
            table = next(iter(tables))
        if not _supports_relation_lock(table, count, write, table_level, holders, rows):
            return False
    return True


def supports_lock_claim(text, rows):
    return supports_row_lock_claim(text, rows) and supports_table_lock_claim(text, rows)


def unsupported_table_lock_count(text, rows):
    """会话持锁总数不能冒充表上锁数，即使该会话的 SQL 提到了这张表。"""
    def claims(value):
        return {(m["table"].lower(), int(m["count"]), m["mode"]) for p in _TABLE_LOCK_COUNTS
                for m in p.finditer(value)}
    requested = claims(text)
    if not requested and not any(m["count"] for m in TABLE_LOCK.finditer(text)):
        return False
    other_modes = {claim for claim in requested if claim[2] not in ("写", "")}
    return (not supports_table_lock_claim(text, rows) or
            bool(other_modes and not other_modes <= {claim for row in rows for claim in claims(row.summary)}))
