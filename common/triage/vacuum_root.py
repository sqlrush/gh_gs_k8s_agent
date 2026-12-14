"""阻塞链的根会话是自动清理(autovacuum worker)时,首诊的候选、处置与补采(v1.6.2)。

**为什么要有。** 根会话是后台自动清理(应用名带 autovac、语句以 `autovacuum:` 开头,防回卷时带 to prevent
wraparound)、挡住了一个 DDL 时,首诊原先照普通应用会话处理:处置候选是「请应用负责人核对进度、释放锁」和
「核对事务边界」,风险写「回滚会撤销未提交的修改」;还对它跑回滚风险采样,记成「强制断开属高风险」,模型据此
写出「审批后可强制断开」。自动清理没有业务事务可提交或回滚,防回卷的那种取消后很快会重新发起;整轮也没看清理状态。

这里改成:
  · 止血(P0):不取消、不断开清理;由被挡操作的发起方撤回,改到清理完成后再做(防回卷时写明为什么不能取消);
  · 根治(P1):DBA 评估自动清理的限速参数,低峰手工 VACUUM FREEZE 大表,给冻结水位设告警;
  · 不采回滚风险,改补采此刻在跑的自动清理(vacuum.autovac_workers)和各库事务号年龄(vacuum.freeze_age),
    挂到该锁候选的上下文;取数失败照常记进跳过项。
身份只认会话自己报出来的(应用名、语句开头),口径与 common/lockholder.py 一致。

v1.6.2:
  · 止血里写明「由 DBA 取消还没拿到锁的 DDL」(它还没改动任何数据,取消没有副作用)和「清理结束前暂缓批量和报表」;
  · 复查要点按此刻有没有别的会话排在被挡操作后面写(锁链记录的等待会话数):有才写「后面的业务请求不再被挡」,
    只有被挡操作自己在等时写它已取消 / 撤回、清理完成后重做能拿到锁;
  · 此刻活跃会话按等待状态的分布里有 IO 等待(wait io)时挂进候选上下文 —— 清理读写大表与业务抢磁盘,
    这条读数是「交易变慢」的直接实测,不能落进正文禁提。
v1.6.2 复核:
  · 锁链记录里直接等它的只有一个会话时,止血的目标对象写那个被挡的等待会话、执行人写 DBA(取消它正在等锁的语句,
    或由发起方撤回);清理 worker 的 pid 只留在「不要断开或取消它」那句里 —— 目标对象写 worker、正文写「由 DBA 取消」,
    读的人会拼成「由 DBA 取消 worker」,正好是不能做的事。取不到唯一的等待会话时保持原写法;
  · 补采自动清理的限速参数(vacuum.autovac_settings),限速间隔实际为 0 时写明清理不限速、全速读写,挂进候选上下文;
  · 根治补上:大表 DDL 前先查有没有在跑的自动清理和冻结水位,执行 DDL 的会话带上较短的锁等待上限(只对该会话)。
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import lockholder
from . import lock_dup
from . import obs_clock
from .session_mix import WAIT_SOURCE as WAIT_MIX_SOURCE

LOCK_SOURCE = "triage.lock_chain"
WORKERS_SOURCE = "vacuum.autovac_workers"
FREEZE_SOURCE = "vacuum.freeze_age"
SETTINGS_SOURCE = "vacuum.autovac_settings"
COST_METRIC = "autovac_cost_delay_ms"
STATE_SOURCES = (WORKERS_SOURCE, FREEZE_SOURCE, SETTINGS_SOURCE)
# (自动清理自己的限速参数, 它为 -1 时沿用的那个)
_COST_KEYS = (("autovacuum_vacuum_cost_delay", "vacuum_cost_delay"), ("autovacuum_vacuum_cost_limit", "vacuum_cost_limit"))
_LISTED_WORKERS = 3
_LISTED_DATABASES = 3
_QUERY_CHARS = 120

TITLES = {lockholder.WRAPAROUND: "防回卷自动清理（autovacuum）持锁阻塞后续请求",
          lockholder.AUTOVACUUM: "自动清理（autovacuum）持锁阻塞后续请求"}
# 证据组里同时有「活跃会话过半在等读写」的等待分布和「限速间隔实际为 0」的限速参数时,标题写两种机制。
# 「不限速」单独成句:证据门按逗号切句看否定前缀,后两句单独引用时不被「不」误判成否定。
IO_TITLES = {lockholder.WRAPAROUND: "防回卷自动清理（autovacuum）不限速，全速读写、挤占业务的磁盘读写，同时持锁阻塞后续请求",
             lockholder.AUTOVACUUM: "自动清理（autovacuum）不限速，全速读写、挤占业务的磁盘读写，同时持锁阻塞后续请求"}
_BASIS = {lockholder.WRAPAROUND: "阻塞链根部是防回卷的自动清理（autovacuum worker），不是业务会话，没有业务事务可提交或回滚。",
          lockholder.AUTOVACUUM: "阻塞链根部是自动清理（autovacuum worker），不是业务会话，没有业务事务可提交或回滚。"}
_HOLD_REASON = {
    lockholder.WRAPAROUND: ("持锁会话 %s 是防回卷的自动清理（autovacuum，语句带 to prevent wraparound），不要断开或取消它："
                            "取消后表的事务号年龄仍超过阈值，自动清理很快会重新发起，已扫过的部分要重来，锁还会再拿。"),
    lockholder.AUTOVACUUM: ("持锁会话 %s 是自动清理（autovacuum）worker，不是业务会话，不要断开或取消它："
                            "普通自动清理一般会被数据库自己取消让路，仍持续挡住时多为防回卷清理。"),
}
# 取消还没拿到锁的等待方时的理由(与锁链上其他「由 DBA 取消排队中的 DDL」处置共用同一说法)
NO_SIDE_EFFECT = "它还没改动任何数据，取消没有副作用"
_HOLD_STEP = ("被它挡住、还没拿到锁的 DDL 或手工维护%s，由 DBA 取消（" + NO_SIDE_EFFECT + "），或由发起方撤回，"
              "改到这次清理完成后再执行；清理结束前暂缓批量和报表作业，少和清理抢磁盘读写。")
# 锁链里直接等它的只有一个会话时(v1.6.2 复核):目标对象是那个被挡的等待会话,worker 只在后面「不要断开或取消它」里出现
_WAITER_STEP = ("排在这次清理后面、还没拿到锁的 DDL 或手工维护（%s%s），由 DBA 取消它正在等锁的语句"
                "（" + NO_SIDE_EFFECT + "），或由发起方撤回，改到这次清理完成后再执行；"
                "清理结束前暂缓批量和报表作业，少和清理抢磁盘读写。")
HOLD_VERIFY = "被挡的操作取消或撤回后，排在它后面的业务请求不再被挡；清理完成后再执行原操作，能直接拿到锁。"
HOLD_VERIFY_ALONE = ("此刻只有被挡的操作自己在等锁、后面没有业务请求排队：复查它已取消或撤回、不再等锁；"
                     "清理完成后再执行原操作，能直接拿到锁。")
HOLD_RISK = "取消或撤回的操作要等清理完成后重做，暂缓的批量和报表要顺延；清理还要多久取决于表的大小和自动清理的限速。"
_IO_WAIT = re.compile(r"(?:：|；)\s*wait io (\d+) 个", re.I)
_DDL_GUARD = ("以后对大表做 DDL 或手工维护前，先查这张表有没有在跑的自动清理（autovacuum）、所在库的冻结水位离防回卷阈值还有多远；"
              "执行 DDL 的会话带上较短的锁等待上限（lockwait_timeout，只对该会话），拿不到锁就报错退出，"
              "不在锁队列里挡住后面的业务请求。")
FREEZE_VERIFY = ("各库事务号年龄回落到 autovacuum_freeze_max_age 以下，业务时段不再出现自动清理挡住 DDL 或手工维护；"
                 "之后的 DDL 拿不到锁时按时报错退出，不再排在锁队列里挡住业务请求。")
FREEZE_RISK = ("VACUUM FREEZE 会大量读写数据页、产生日志，须在低峰执行；放宽限速会加重清理期间的磁盘读写；"
               "锁等待上限太短时 DDL 可能反复拿不到锁，要挑清理结束后的低峰重试。")
_CODE = "AUTOVAC"
WAITER_APPS_SHOWN = 3
_FREEZE_CODE = "AUTOVAC-FREEZE"

_VACUUM_TABLE = re.compile(r"^\s*autovacuum\s*:\s*(?:vacuum|analyze)(?:\s+(?:analyze|freeze|full|verbose))*\s+"
                           r"([a-z_][a-z0-9_$]*\.[a-z_][a-z0-9_$]*)(?![a-z0-9_$.])", re.I | re.ASCII)


def kind(item: Any) -> str:
    """首诊锁链根会话记录:'wraparound' / 'autovacuum' / ''(不是自动清理)。应用名在 objects[1],语句在摘要末尾。"""
    if getattr(item, "source", "") != LOCK_SOURCE or getattr(item, "metric", "") != "root_waiters":
        return ""
    objects = tuple(getattr(item, "objects", ()) or ())
    app = str(objects[1]) if len(objects) > 1 else ""
    return lockholder.autovacuum_kind(app, lock_dup.holder_statement(item))


def root_kind(root: Mapping[str, Any]) -> str:
    """analyze_lock_chain 给出的根会话(app_name / query)。"""
    return lockholder.autovacuum_kind(root.get("app_name"), root.get("query"))


def clue_kind(row: Mapping[str, Any]) -> str:
    """confirm --pid 取到的根会话线索行(app_name;detail 是当前语句):自动清理时没有业务事务可回滚,不记回滚风险。"""
    return lockholder.autovacuum_kind(row.get("app_name"), row.get("detail"))


def clue_note(cleanup: str) -> str:
    """自动清理根会话的线索摘要后面接上处置要点(与锁等待、应急快报同一口径);不是自动清理时为空。"""
    return "；" + lockholder.advice(cleanup) if cleanup else ""


def title(cleanup: str, context: Sequence[Any] = ()) -> str:
    """自动清理根候选的标题。context 是候选挂的证据组:其中同时有等读写过半的等待分布和限速实际为 0 的限速参数时,
    写「不限速全速读写挤占磁盘读写 + 持锁阻塞」两种机制;缺任一条只写持锁阻塞。"""
    if cleanup in IO_TITLES and any(map(_io_majority, context)) and any(map(_unthrottled, context)):
        return IO_TITLES[cleanup]
    return TITLES.get(cleanup, "")


def widened_bytes(title_text: str) -> int:
    """双机制标题比只写持锁的原标题多出的字节;不是双机制标题为 0。首诊摘要按它补预算(见 summary.stdout_budget)。"""
    for cleanup, text in IO_TITLES.items():
        if title_text == text:
            return len(text.encode("utf-8")) - len(TITLES[cleanup].encode("utf-8"))
    return 0


def _io_majority(row: Any) -> bool:
    """同次采样的活跃前台会话里,等读写(wait io)的超过一半。"""
    if getattr(row, "source", "") != WAIT_MIX_SOURCE:
        return False
    hit, total = _IO_WAIT.search(str(getattr(row, "summary", "") or "")), _number(getattr(row, "value", None))
    return bool(hit and total and 2 * int(hit.group(1)) > total)


def _unthrottled(row: Any) -> bool:
    """自动清理的限速间隔实际为 0(cost_fields 记的 autovac_cost_delay_ms)。"""
    if getattr(row, "source", "") != SETTINGS_SOURCE or getattr(row, "metric", "") != COST_METRIC:
        return False
    delay = _number(getattr(row, "value", None))
    return delay is not None and delay <= 0


def basis(cleanup: str) -> str:
    return _BASIS.get(cleanup, "")


def hold_text(target: str, cleanup: str, apps: Sequence[str] = ()) -> str:
    """apps:直接被它挡住的等待方应用(点名发起方,便于找人撤回);取不到时不写。"""
    named = "（发起方应用 %s）" % "、".join(apps) if apps else ""
    return (_HOLD_REASON.get(cleanup, _HOLD_REASON[lockholder.AUTOVACUUM]) % target) + _HOLD_STEP % named


def waiter_hold_text(waiter: str, app: str, holder: str, cleanup: str) -> str:
    """止血点名被挡的等待会话(目标对象),持锁的 worker 只在「不要断开或取消它」那句里出现。"""
    named = "，发起方应用 %s" % app if app else ""
    return _WAITER_STEP % (waiter, named) + (_HOLD_REASON.get(cleanup, _HOLD_REASON[lockholder.AUTOVACUUM]) % holder)


def direct_waiter(item: Any) -> Tuple[str, str]:
    """锁链记录里直接等这个根会话的等待会话(会话号, 应用);没有或不止一个时 ("", "")。
    根会话号取对象两端的数字(与证据门 lock_scope 同一口径),等待边取 waiter_pairs。"""
    objects = tuple(str(o) for o in (getattr(item, "objects", ()) or ()))
    roots = {v for v in (objects[:1] + objects[-1:]) if v.isdecimal()}
    pairs = [p for p in getattr(item, "waiter_pairs", ()) or ()
             if roots.intersection({str(p.get("holder_sessionid") or ""), str(p.get("holder_pid") or "")})]
    sids = {str(p.get("waiter_sessionid") or "").strip() for p in pairs}
    if len(sids) != 1 or not next(iter(sids)).isdecimal():
        return "", ""
    apps = [str(p.get("waiter_app") or "").strip() for p in pairs]
    return next(iter(sids)), next((a for a in apps if a), "")


def direct_waiter_apps(item: Any) -> List[str]:
    """锁链里直接等这个根会话的等待方应用(它等的会话本身不在等待方里),去重,最多 WAITER_APPS_SHOWN 个。"""
    samples = tuple(getattr(item, "waiter_statements", ()) or ())
    waiting = {str(s.get("sessionid") or "") for s in samples}
    apps = [str(s.get("app") or "").strip() for s in samples if str(s.get("holder_sessionid") or "") not in waiting]
    return list(dict.fromkeys(a for a in apps if a))[:WAITER_APPS_SHOWN]


def hold_verify(item: Any) -> str:
    """复查要点:锁链记录的等待会话数(value)多于 1 = 被挡操作后面还有人排队;只有它自己时不写「业务请求不再被挡」。
    取不到数时按有人排队写(原写法)。"""
    waiters = _number(getattr(item, "value", None))
    return HOLD_VERIFY_ALONE if waiters is not None and waiters <= 1 else HOLD_VERIFY


def vacuum_table(item: Any) -> str:
    """自动清理语句里正在清理的表(带模式名才认);取不到返回空串。"""
    match = _VACUUM_TABLE.match(lock_dup.holder_statement(item))
    return match[1] if match else ""


def freeze_text(table: str) -> str:
    scope = f"对 {table} 等事务号年龄高的大表" if table else "对事务号年龄高的大表"
    return ("由 DBA 评估自动清理的限速参数（autovacuum_vacuum_cost_delay、autovacuum_vacuum_cost_limit），"
            f"在业务低峰手工{scope}执行 VACUUM FREEZE，并给各库的事务号年龄（冻结水位）设告警；" + _DDL_GUARD)


def actions(item: Any) -> Tuple[Any, ...]:
    """(止血 P0, 根治 P1)。不是自动清理根会话、或缺会话号时返回空元组。"""
    from ..evidence.schema import UNKNOWN_ACTION_FIELD, ActionItem

    cleanup = kind(item)
    objects = tuple(getattr(item, "objects", ()) or ())
    if not cleanup or not objects or not str(objects[0]).isdecimal():
        return ()
    target = "pid=" + str(objects[0])
    common = dict(evidence_ids=(item.id,), manual=True, why=basis(cleanup))
    sid, app = direct_waiter(item)
    if sid:   # 目标对象是被挡的等待会话、由 DBA 取消它等锁的语句;类别里没有「取消语句」,填未知(不冒充应用侧处理)
        waiter = "会话 " + sid
        hold = ActionItem(priority="P0", owner="dba", kind=UNKNOWN_ACTION_FIELD, executor="DBA", approval="需要且待审批",
                          text=waiter_hold_text(waiter, app, target, cleanup), target=waiter, verify=hold_verify(item),
                          risk_reason=HOLD_RISK, role="止血", **common)
    else:
        hold = ActionItem(priority="P0", owner="app", kind="应用侧处理", executor="应用侧", approval="需要且待审批",
                          text=hold_text(target, cleanup, direct_waiter_apps(item)), target=target, verify=hold_verify(item),
                          risk_reason=HOLD_RISK, role="止血", **common)
    table = vacuum_table(item)
    freeze = ActionItem(priority="P1", owner="dba", kind="清理死元组", executor="DBA", approval="需要且待审批",
                        text=freeze_text(table), target=table or target, verify=FREEZE_VERIFY,
                        risk_reason=FREEZE_RISK, role="根治", **common)
    return hold, freeze


def action_code(item: Any, action: Any) -> str:
    """自动清理根会话的处置编号(不与应用侧的 APP / APP-XACT 混用);其他候选返回空串。"""
    if not kind(item):
        return ""
    return "A-%s-%s" % (item.id, _FREEZE_CODE if getattr(action, "role", "") == "根治" else _CODE)


def state_context(item: Any, rows: Sequence[Any]) -> list:
    """挂到自动清理锁候选上的清理状态:此刻在跑的 worker(须是同一会话或不点名会话)、各库事务号年龄,
    以及带 IO 等待的活跃会话等待分布,各取最新一条。"""
    objects = tuple(getattr(item, "objects", ()) or ())
    pid = "pid=" + str(objects[0]) if objects else ""
    workers = [r for r in rows if r.source == WORKERS_SOURCE and (not r.objects or pid in r.objects)]
    freeze = [r for r in rows if r.source == FREEZE_SOURCE]
    cost = [r for r in rows if r.source == SETTINGS_SOURCE]
    io_wait = [r for r in rows if r.source == WAIT_MIX_SOURCE and _IO_WAIT.search(str(getattr(r, "summary", "")))]
    return [*workers[-1:], *freeze[-1:], *cost[-1:], *io_wait[-1:]]


def _number(raw: Any) -> Optional[float]:
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _same_session(row: Mapping[str, Any], pid: str, sessionid: str) -> bool:
    if str(row.get("pid") or "").strip() != pid:
        return False
    sid = str(row.get("sessionid") or "").strip()
    return not sid or sid == "0" or not sessionid or sid == sessionid


def workers_fields(root: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """vacuum.autovac_workers 的台账字段。根会话在其中时点名它(objects 带 pid=,好与锁候选关联)。"""
    pid, sessionid = str(root.get("pid") or ""), str(root.get("sessionid") or "")
    mine = [r for r in rows if _same_session(r, pid, sessionid)]
    ordered = [*mine, *(r for r in rows if r not in mine)]
    parts = []
    for row in ordered[:_LISTED_WORKERS]:
        age = _number(row.get("xact_age_s"))
        query = str(row.get("query") or "").strip()[:_QUERY_CHARS]
        parts.append("pid=%s%s在做 %s%s" % (
            str(row.get("pid") or "").strip(), "（阻塞根会话）" if row in mine else " ", query or "-",
            "，事务已持续 %.1fs" % age if age is not None else ""))
    if not rows:
        summary = "此刻没有在跑的自动清理 worker（阻塞根会话 pid=%s 不在其中）" % pid
    elif mine:
        summary = "此刻在跑的自动清理 worker 共 %d 个：%s" % (len(rows), "；".join(parts))
    else:
        summary = "此刻在跑的自动清理 worker 共 %d 个，阻塞根会话 pid=%s 不在其中：%s" % (len(rows), pid, "；".join(parts))
    return dict(source=WORKERS_SOURCE, category="vacuum", summary=summary, metric="autovac_workers",
                value=len(rows), objects=("pid=" + pid,) if mine else ())


def freeze_fields(rows: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """vacuum.freeze_age 的台账字段:年龄最高的几个库及其占阈值的比例。不挂对象(库名不是根会话的对象)。"""
    parsed = []
    for row in rows:
        name, age, limit = str(row.get("datname") or "").strip(), _number(row.get("freeze_age")), _number(row.get("max_age"))
        if name and age is not None and age >= 0:
            parsed.append((name, int(age), int(limit) if limit and limit > 0 else 0))
    if not parsed:
        return None
    top = sorted(parsed, key=lambda r: -r[1])[:_LISTED_DATABASES]
    limit = top[0][2]
    listed = "、".join("%s %d%s" % (name, age, "（阈值的 %.1f%%）" % (100.0 * age / cap) if cap else "")
                       for name, age, cap in top)
    summary = "各库事务号年龄（frozenxid 落后当前快照）%s：%s" % (
        "，防回卷阈值 autovacuum_freeze_max_age=%d" % limit if limit else "", listed)
    if limit and top[0][1] >= limit:
        summary += "；%s 已超过防回卷阈值" % top[0][0]
    return dict(source=FREEZE_SOURCE, category="vacuum", summary=summary, metric="db_freeze_age",
                value=top[0][1], baseline=limit or None, objects=())


def _effective(settings: Mapping[str, Any], key: str, fallback: str) -> Tuple[Optional[float], str]:
    """自动清理限速参数的实际值:-1 表示沿用 vacuum_* 那一个。返回 (实际值, 沿用的参数名或空串);取不到值为 None。"""
    own = _number(settings.get(key))
    if own is None or own >= 0:
        return own, ""
    return _number(settings.get(fallback)), fallback


def cost_fields(rows: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """vacuum.autovac_settings 的台账字段:自动清理的限速间隔与每轮读写额度(-1 时写明沿用哪个、值多少)。
    限速间隔实际为 0 时写明清理不限速、全速读写。取不到限速间隔时不记。"""
    settings = {str(r.get("name") or "").strip(): r.get("setting") for r in rows}
    delay, _ = _effective(settings, *_COST_KEYS[0])
    if delay is None:
        return None
    parts = []
    for key, fallback in _COST_KEYS:
        if key not in settings:
            continue
        value, via = _effective(settings, key, fallback)
        used = "（沿用 %s = %s）" % (via, "未取到" if value is None else "%g" % value) if via else ""
        parts.append("%s = %s%s" % (key, str(settings[key]).strip(), used))
    note = ("：限速间隔实际为 0，自动清理不限速、全速读写数据页" if delay <= 0
            else "：每用完一轮读写额度停 %g 毫秒" % delay)
    return dict(source=SETTINGS_SOURCE, category="vacuum", summary="自动清理的限速参数 %s%s" % ("，".join(parts), note),
                metric=COST_METRIC, value=int(delay) if delay.is_integer() else delay, objects=())


def _collected(results, skipped, root):
    from ..grmp.safe_call import format_unavailable

    builders = ((WORKERS_SOURCE, lambda rows: workers_fields(root, rows)), (FREEZE_SOURCE, freeze_fields),
                (SETTINGS_SOURCE, cost_fields))
    fields = []
    for script, build in builders:
        result = results.get(script)
        if result is None or not result.ok:
            if result is not None:
                skipped.extend(format_unavailable([result]))
            continue
        built = build(result.rows)
        if built:
            fields.append(built)
    return fields


def collect_state(runner: Any, root: Mapping[str, Any], deadline: float, eid: str, skipped: list) -> Tuple[Any, ...]:
    """在首诊总时限内补采清理状态,编号从 eid 起顺排。取数失败、超时只记进跳过项,不拖垮首诊。"""
    from ..grmp.safe_call import safe_run
    from .pack import TriageEvidence, _run_triage_tasks

    remaining = deadline - time.monotonic()
    first = re.fullmatch(r"E(\d+)", str(eid))
    if remaining <= 0 or not first:
        return ()
    tasks = {script: (lambda script=script: safe_run(runner, script)) for script in STATE_SOURCES}
    results, errors = _run_triage_tasks(tasks, workers=len(tasks), timeout_s=remaining)
    skipped.extend(errors)
    ts = obs_clock.observed_ts()
    return tuple(TriageEvidence(id="E%d" % (int(first[1]) + i), ts=ts, **fields)
                 for i, fields in enumerate(_collected(results, skipped, root)))
