"""首诊里问连接数时的连接构成(1.6.2)。

**为什么要有。** 问「连接数快到上限了,是谁占的」时,首诊原先只看锁链、Top SQL 与非空闲会话的采样:空闲连接根本
不在采样里(emergency.snapshot_capture 只取非空闲或等锁的会话),某个应用占着几百个空闲连接这条线完全看不到,
锁链那一拨又正好有候选,模型就只答锁。

**怎么查(不加白名单脚本)。** 问的是连接数 / 连接池 / 连接上限时,首轮并发里加一条登录建档已有的
env.app_connections(按库、账号、应用、地址、状态汇总的连接数,带最早 / 最晚一条连接已连了多久、空闲最长多久),
按应用合计,记一条连接构成证据;某个应用的空闲连接又多、占比又高时,记一条证据、给一个候选
「应用占着大量空闲连接」—— 最晚一条连接刚建立不久说明还在新建(连接池在涨或连接没有归还);该应用几乎全是空闲连接、
空闲连接闲置很久却还在新建时,直接写明疑似连接泄漏(suspected_leak)。
按应用合计用 env_profile.apps 的共用函数(登录摘要、体检、首诊同一份):跨客户端地址、库、账号合并,不含内核后台线程;
旧白名单没有时间列时那几项是 None,不写。

**逼近上限要有实测为证(v1.7.0)。** 空闲连接大户那条证据和候选都写「连接数逼近上限」,只在此刻客户端连接数 /
max_connections 达到 NEAR_LIMIT_PCT 时才记(与登录摘要的活跃连接提示、健康检查 CONN_HIGH 关注档同一口径)。
使用率不到、或取不到 max_connections 时,常驻一大批空闲连接的连接池只是环境事实:不记那条证据、不出候选,
连接构成那条写一句观察(哪个应用空闲连接最多、为什么不算逼近上限)。巡检画像全开时连接这一路总是打开的,
不这样卡,健康库也会被列出「连接数逼近上限」的候选。

**连接使用率与量级核对。** 连接构成那条写明此刻客户端连接数 / max_connections 的使用率,问连接数时总列进首诊摘要。
所选候选能解释的连接(锁候选按等待方会话数,连接候选按点名应用的连接数)不到客户端连接总数的 COVER_MIN_SHARE 时,
摘要不提示直接 render,改为写明还有多少连接没解释、主要是什么状态,并给出补按应用连接构成的 record 命令。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..env_profile import apps as app_conns
from ..grmp.safe_call import safe_run
from . import autonomous, lock_hot, nextrec

SCRIPT = app_conns.SCRIPT
MIX_SOURCE = "triage.conn_mix"
MIX_METRIC = "connections_total"
IDLE_SOURCE = "triage.idle_conn_app"
IDLE_METRIC = "app_idle_connections"
SOURCES = (MIX_SOURCE, IDLE_SOURCE)
LOCK_SOURCE, LOCK_METRIC = "triage.lock_chain", "root_waiters"   # 锁候选:等待方会话数
WAITING_STATE = "active"     # 等锁的会话在 pg_stat_activity 里的 state

IDLE_MIN = 50                # 一个应用的空闲连接至少这么多
IDLE_SHARE_PCT = 25.0        # 且占全部连接的这么多,才单独作候选
FRESH_CONN_S = 600           # 最晚一条连接建立不到这么久:还在新建
# 疑似连接泄漏:该应用的连接几乎全是空闲的(空闲占它自身连接的 LEAK_IDLE_SHARE 以上),最早一条空闲连接已连
# LEAK_OLDEST_S 以上、最晚一条不到 FRESH_CONN_S,且空闲最长的那条已闲置 LEAK_IDLE_S 以上。连接池正常复用时,手里有大把
# 空闲连接就不会再新建,空闲连接也会被轮流用到、闲置不了很久;闲置很久却还在新建,说明这些空闲连接在应用侧是借出未还。
# 池上限过大只解释它为什么还没撞到上限,解释不了还在新建。空闲最长只有几分钟的是池在复用(连接多、池偏大),不算。
LEAK_IDLE_SHARE = 0.95
LEAK_OLDEST_S = 3600
LEAK_IDLE_S = 3600
TOP_APPS = 4
# 行里有 usename 时摘要与 objects 带上数据库账号(v1.7.2 rc9):回答能点名账号,不只写应用名。每个应用最多列这么多个,
# 连接多的在前。连接构成那条是实例口径的背景、不挂对象(连接上限用满的实例合计由它充当,挂了对象就成了某个账号的读数),
# 账号只写进摘要;空闲连接大户那条 objects 首项仍是应用名,账号排在后面
ACCOUNTS_SHOWN = 3
# 逼近上限:客户端连接数 / max_connections 达到这个百分比。不新造阈值:与登录摘要的活跃连接提示同一常量,
# 也等于健康检查 CONN_HIGH 的关注档(gaussdb-health thresholds.conn_pct_notice,单测核对三处相等)
NEAR_LIMIT_PCT = app_conns.BUSY_NEAR_LIMIT_PCT
COVER_MIN_SHARE = 0.5        # 所选候选能解释的连接不到客户端连接总数的这么多:不提示直接 render,先补连接构成

IDLE_TITLE = "应用占着大量空闲连接，连接数逼近上限"
IDLE_BASIS = "此刻的连接构成里，该应用的空闲连接数量最多、占比最高。"
IDLE_VERIFY = "复查该应用的连接数与空闲连接数回落，实例总连接数离上限留出余量。"
IDLE_RISK = "缩小连接池或滚动重启应用实例时，在途请求可能短暂排队或失败，需要业务确认窗口。"
IDLE_CHECK = "隔几分钟再看一次按应用的连接构成，核对该应用的空闲连接是否还在增加、最晚一条连接是否仍是刚建立的。"
IDLE_CHECK_VERIFY = "两次之间该应用的连接数与最晚一条连接的建立时间。"
IDLE_CHECK_RISK = "只读核查，不影响业务。"
# 疑似泄漏时候选标题取证据摘要开头那一段原文(LEAK_HEAD 以它开头),证据门逐字核对标题时在摘要里找得到;
# 标题会当已确证根因提交,不能带「疑似 / 可能」这类未确证措辞,所以「疑似连接泄漏」只留在摘要里
LEAK_TITLE = "应用 %s 取走的连接没有归还：连接几乎全部空闲却还在新建"
LEAK_HEAD = LEAK_TITLE + "，疑似连接泄漏"
LEAK_TAIL = "连接池上限过大只会让它更晚撞到上限，不是还在新建的原因"
# 动词用「修复」:只写「排查 / 核对」会被处置类别核对当成只读观察,与「应用侧处理」矛盾
LEAK_FIX = "请%s修复连接泄漏：找出取了连接却不归还的代码路径，改成用完即归还，修正后把该应用的空闲连接降到正常水平。"
COVER_RECORD = nextrec.Suggestion((nextrec.HEALTH, "--include", "overview,conn"), "此刻的连接数、上限与按应用的连接构成")

_QUESTION = re.compile(r"连接数|连接池|连接(?:快)?(?:要)?(?:满|耗尽|用完|用光|不够|打满|到上限|上限)|会话数(?:过多|太多|暴涨|上限)|"
                       r"too\s+many\s+(?:clients|connections)|max_connections|connection\s+(?:limit|pool)", re.I)
_STATE_NAMES = dict(app_conns.STATE_LABELS)


def relevant(question: str) -> bool:
    return bool(_QUESTION.search(question or ""))


def task(runner: Any) -> Callable[[], Any]:
    return lambda: safe_run(runner, SCRIPT, {"limit": app_conns.ROW_LIMIT})


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _pairs(states: Mapping[str, int]) -> Tuple[Tuple[str, int], ...]:
    """各状态条数 → ((状态, 条数), …),多的在前;条数为 0 的不留。"""
    return tuple(sorted(((s, int(n)) for s, n in states.items() if n), key=lambda kv: (-kv[1], kv[0])))


def _states_text(states: Mapping[str, int]) -> str:
    return "、".join("%s %d" % (_STATE_NAMES.get(s, s), n) for s, n in _pairs(states))


def _total_states(groups: Sequence[Mapping[str, Any]]) -> Dict[str, int]:
    totals: Dict[str, int] = {}
    for g in groups:
        for state, count in (g.get("states") or {}).items():
            totals = {**totals, state: totals.get(state, 0) + _int(count)}
    return totals


def usage_text(total: int, max_connections: Any) -> str:
    """「连接使用率 P%（客户端连接数 / max_connections = 上限）」;上限取不到时为空串。"""
    limit = _int(max_connections)
    if limit <= 0:
        return ""
    return "连接使用率 %.1f%%（%d / max_connections = %d）" % (total * 100.0 / limit, total, limit)


def near_limit(total: int, max_connections: Any) -> bool:
    """此刻客户端连接数是否已到 max_connections 的 NEAR_LIMIT_PCT;取不到上限时判不了,按「不算」。"""
    limit = _int(max_connections)
    return limit > 0 and total * 100.0 >= NEAR_LIMIT_PCT * limit


def _observation(g: Mapping[str, Any], total: int, share: float, max_connections: Any) -> str:
    """使用率不高(或取不到上限)时空闲连接大户只作观察:写在连接构成那条末尾。"""
    why = ("连接使用率未到 %d%%，不算逼近上限" % NEAR_LIMIT_PCT if _int(max_connections) > 0
           else "取不到 max_connections，判断不了是否逼近上限")
    return "；空闲连接最多的是应用 %s（%d 个，占客户端连接 %.1f%%），%s，只作观察" % (
        g.get("app_name") or app_conns.UNSET_APP, g["idle_cnt"], share, why)


def _idle_text(g: Mapping[str, Any]) -> str:
    """空闲连接最早一条已连多久、最晚一条多久前建立、空闲最长多久;旧白名单没有时间列时那几项不写。"""
    parts = [label % app_conns.human_secs(g.get(key)) for key, label in (
        ("idle_oldest_sec", "空闲连接最早一条已连 %s"), ("idle_newest_sec", "最晚一条 %s前建立"),
        ("max_idle_sec", "空闲最长 %s")) if g.get(key) is not None]
    return "、".join(parts)


def accounts_by_app(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Tuple[str, ...]]:
    """每个应用连接所用的数据库账号(连接多的在前,最多 ACCOUNTS_SHOWN 个;不含内核后台线程,行里没有 usename 的不算)。"""
    counts: Dict[str, Dict[str, int]] = {}
    for a in app_conns.parse_app_rows(rows):
        user = a["usename"].strip()
        if user and not app_conns.is_kernel_thread(a):
            mine = counts.get(a["app_name"], {})
            counts = {**counts, a["app_name"]: {**mine, user: mine.get(user, 0) + a["conn_cnt"]}}
    return {app: tuple(u for u, _n in sorted(users.items(), key=lambda kv: (-kv[1], kv[0]))[:ACCOUNTS_SHOWN])
            for app, users in counts.items()}


def _account_text(users: Sequence[str]) -> str:
    return "数据库账号 " + "、".join(users) if users else ""


def _app_line(g: Mapping[str, Any], users: Sequence[str]) -> str:
    return app_conns.app_text(g) + ("，" + _account_text(users) if users else "")


def _mix_fact(groups: Sequence[Mapping[str, Any]], total: int, fetched: int, max_connections: Any,
              accounts: Optional[Mapping[str, Sequence[str]]] = None) -> Dict[str, Any]:
    """连接构成一条(背景,不挂对象):客户端连接数、使用率、按状态、按应用(行里有账号时带上账号)。"""
    states = _total_states(groups)
    usage = usage_text(total, max_connections)
    rest = groups[TOP_APPS:]
    more = "；另有 %d 个应用共 %d 个" % (len(rest), sum(g["conn_cnt"] for g in rest)) if rest else ""
    short = "（取回的分组达到上限 %d 组，合计可能偏少）" % app_conns.ROW_LIMIT if fetched >= app_conns.ROW_LIMIT else ""
    summary = "此刻客户端连接共 %d 个（不含内核后台线程）%s%s，按状态：%s；按应用：%s%s" % (
        total, "，" + usage if usage else "", short, _states_text(states),
        "；".join(_app_line(g, (accounts or {}).get(g["app_name"], ())) for g in groups[:TOP_APPS]), more)
    return {"source": MIX_SOURCE, "category": "connection", "metric": MIX_METRIC, "value": total,
            "summary": summary, "breakdown": _pairs(states)}


def suspected_leak(g: Mapping[str, Any]) -> bool:
    """几乎全空闲、最早一条已连很久、最晚一条刚建立、空闲最长的已闲置很久(都要;旧白名单没有时间列时不判)。"""
    conn, idle = _int(g.get("conn_cnt")), _int(g.get("idle_cnt"))
    oldest, newest, idled = g.get("idle_oldest_sec"), g.get("idle_newest_sec"), g.get("max_idle_sec")
    if conn <= 0 or idle < LEAK_IDLE_SHARE * conn or None in (oldest, newest, idled):
        return False
    return newest < FRESH_CONN_S and oldest >= LEAK_OLDEST_S and idled >= LEAK_IDLE_S


def _idle_fact(g: Mapping[str, Any], total: int, share: float, max_connections: Any,
               users: Sequence[str] = ()) -> Dict[str, Any]:
    """空闲连接大户一条(objects 首项是应用名;未设置应用名时写 UNSET_APP;行里有账号时账号跟在后面)。
    疑似连接泄漏时以应用名开头、同一小句下判断。"""
    name = g.get("app_name") or app_conns.UNSET_APP
    who = "（%s）" % _account_text(users) if users else ""
    limit = _int(max_connections)
    cap = "，上限 max_connections = %d" % limit if limit > 0 else ""
    detail = "；" + _idle_text(g) if _idle_text(g) else ""
    counts = "%d 个空闲连接（该应用共 %d 个连接；空闲连接占此刻全部 %d 个客户端连接的 %.1f%%%s），导致连接数逼近上限" % (
        g["idle_cnt"], g["conn_cnt"], total, share, cap)
    if suspected_leak(g):
        summary = "%s；它%s占着 %s%s；%s" % (LEAK_HEAD % name, who, counts, detail, LEAK_TAIL)
    else:
        newest = g.get("idle_newest_sec")
        growing = ("；最晚一条连接刚建立不久，空闲连接还在新增（连接取走后没有归还或连接池上限过大）"
                   if newest is not None and newest < FRESH_CONN_S else "")
        summary = "应用 %s%s占着 %s%s%s" % (name, who or " ", counts, detail, growing)
    return {"source": IDLE_SOURCE, "category": "connection", "metric": IDLE_METRIC, "value": g["idle_cnt"],
            "contribution_pct": share, "summary": summary, "objects": (name, *users),
            "breakdown": _pairs(g.get("states") or {})}


def evidence(rows: Sequence[Mapping[str, Any]], max_connections: str = "") -> Tuple[Dict[str, Any], ...]:
    """连接构成一条(背景,不挂对象);逼近上限时空闲连接大户再一条(objects 首项是应用名),否则大户只在
    连接构成那条末尾写一句观察。按应用合计用 apps.by_app。"""
    groups = app_conns.by_app(rows)
    total = sum(g["conn_cnt"] for g in groups)
    if not total:
        return ()
    accounts = accounts_by_app(rows)
    mix = _mix_fact(groups, total, len(rows), max_connections, accounts)
    idle = max(groups, key=lambda g: (g["idle_cnt"], g["app_name"]))
    share = round(idle["idle_cnt"] * 100.0 / total, 1)
    if idle["idle_cnt"] < IDLE_MIN or share < IDLE_SHARE_PCT:
        return (mix,)
    if near_limit(total, max_connections):
        return mix, _idle_fact(idle, total, share, max_connections, accounts.get(idle["app_name"], ()))
    return ({**mix, "summary": mix["summary"] + _observation(idle, total, share, max_connections)},)


def observe(raw_rows: Optional[Sequence[Mapping[str, Any]]], max_connections: str = "") -> Tuple[Dict[str, Any], ...]:
    return evidence(tuple(raw_rows), max_connections) if raw_rows else ()


# ---------------------------------------------------------------- 量级核对

@dataclass(frozen=True)
class Coverage:
    """所选候选能解释的客户端连接数 / 客户端连接总数;rest_state 是没解释的那部分里条数最多的状态(算不出为空)。"""
    explained: int
    total: int
    rest_state: str = ""

    @property
    def rest(self) -> int:
        return max(0, self.total - self.explained)

    @property
    def short(self) -> bool:
        return self.explained < COVER_MIN_SHARE * self.total


def _taken(item: Any, auto: Any = None) -> Dict[str, int]:
    """一个候选能解释的连接,按状态:锁候选的等待方会话(等锁时是 active),连接候选的点名应用全部连接。
    自治事务会话在同一对象上高频排队的锁候选(v1.7.3,lock_hot / autonomous):等待方只是自治事务会话的一部分,
    排队的另一头是在调用里干等的调用方 —— 按活跃的自治事务会话(不少于等待方)加候选调用方算。"""
    if getattr(item, "source", "") == LOCK_SOURCE and getattr(item, "metric", "") == LOCK_METRIC:
        waiters = max(0, _int(item.value))
        if auto is not None and lock_hot.rotating(item) and lock_hot.autonomous_queue(item):
            parts = dict(getattr(auto, "breakdown", ()) or ())
            waiters = max(waiters, _int(parts.get(autonomous.ACTIVE_KEY, 0))) + _int(parts.get(autonomous.CALLERS_KEY, 0))
        return {WAITING_STATE: waiters}
    if getattr(item, "source", "") == IDLE_SOURCE:
        return dict(getattr(item, "breakdown", ()) or ()) or {app_conns.IDLE_STATE: max(0, _int(item.value))}
    return {}


def coverage(evidence_items: Sequence[Any], candidates: Sequence[Mapping[str, Any]]) -> Optional[Coverage]:
    """所选候选能解释多少客户端连接;没有连接构成那条、或没有候选时为 None。"""
    mix = next((ev for ev in evidence_items if getattr(ev, "source", "") == MIX_SOURCE), None)
    total = _int(getattr(mix, "value", 0)) if mix is not None else 0
    if total <= 0 or not candidates:
        return None
    by_id = {getattr(ev, "id", ""): ev for ev in evidence_items}
    auto = next((ev for ev in evidence_items if getattr(ev, "source", "") == autonomous.SOURCE), None)
    taken = [_taken(by_id[c.get("candidate_id")], auto) for c in candidates if c.get("candidate_id") in by_id]
    explained = min(total, sum(sum(t.values()) for t in taken))
    rest = dict(getattr(mix, "breakdown", ()) or ())
    for part in taken:
        rest = {state: max(0, count - part.get(state, 0)) for state, count in rest.items()}
    state = max(rest.items(), key=lambda kv: (kv[1], kv[0]))[0] if any(rest.values()) else ""
    return Coverage(explained=explained, total=total, rest_state=state)


def coverage_lines(cov: Coverage, entry: str, ledger_path: str, session_handle: str = "",
                   available: Sequence[str] = ()) -> List[str]:
    """覆盖不到一半时摘要里的两行:还有多少连接没解释,以及补按应用连接构成的 record 命令(技能能用时)。"""
    state = ("（主要是 state=%s 的%s连接）" % (cov.rest_state, _STATE_NAMES.get(cov.rest_state, ""))
             if cov.rest_state else "")
    head = "量级核对：所选候选只解释了 %d / %d 个客户端连接，其余 %d 个%s还没解释，先别提交；" % (
        cov.explained, cov.total, cov.rest, state)
    if COVER_RECORD.skill not in available:
        return [head + "补上按应用的连接构成再提交。"]
    return [head + "照抄执行下面的 record 补按应用的连接构成（读数记进台账并编号），再提交：",
            nextrec.command(COVER_RECORD, entry, ledger_path, session_handle)]


# ---------------------------------------------------------------- 处置文字

def owner(item: Any) -> str:
    app = str(item.objects[0]) if item.objects else ""
    return app + " 的负责人" if re.fullmatch(r"[a-z][a-z0-9_-]*", app, re.I | re.ASCII) else "应用负责人"


def leak_named(item: Any) -> bool:
    """这条空闲连接大户证据已判为疑似连接泄漏(摘要以泄漏判断开头,见 _idle_fact)。"""
    objects = getattr(item, "objects", ()) or ()
    return bool(objects) and str(getattr(item, "summary", "") or "").startswith(LEAK_HEAD % objects[0])


def idle_title(item: Any) -> str:
    """空闲连接大户的候选标题:疑似泄漏时以应用名开头、写明疑似连接泄漏;否则原标题。"""
    return LEAK_TITLE % item.objects[0] if leak_named(item) else IDLE_TITLE


def fix_text(item: Any) -> str:
    if leak_named(item):
        return LEAK_FIX % owner(item)
    return ("请%s核对连接池的上限与连接归还：是否有取了连接却不归还的代码路径、连接池最大连接数是否设得过大，"
            "修正后把该应用的空闲连接降到正常水平。") % owner(item)
