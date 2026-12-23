"""histchain —— 时段锁回溯：从**落表的**活跃会话采样（gs_asp）还原一段时间里谁挡了谁。

只读，**不生成 kill 语句**：时段已经过去，当时的会话可能已结束，会话号也可能被复用；
要处置先跑此刻的 lockwait 核对。输出（Markdown / JSON）在 histrender.py。

**只读 gs_asp（2026-12-01 v1.5.5）。** 前身 aspchain.py 同时读内存里的样本（dbe_perf.local_active_session）；
现场转来的厂商说明：查询 ASP 的内存对象概率触发死循环、内存耗尽、主备倒换，生产环境禁止查询，建议改用落表的
gs_asp。aspchain.py 与 lockwait.asp_* 三条脚本已删，这里用新的三条（lockwait.hist_*）。

**缺口如实说。** ASP 每 asp_sample_interval 秒采一次，先放在内存里（最多 asp_sample_num 个），**内存写满才**把
其中每 asp_flush_rate 个落 1 个进 gs_asp（保留 asp_retention_days 天）。所以 gs_asp 里最新的样本（table_last）
之后那一段 —— 通常是最近几个小时 —— 还在内存里，看不到（2026-10-24 故障演练实测：09:46–10:06 在 10:07 回看时
gs_asp 一个样本都没有，直到 11:25 内存写满才落表）。时段碰到这段空档时写明是哪一段，并附限制说明
（common/limits.py 的 asp_recent_gap）；table_first 之前的过了保留期。不把「没落表」说成「没开采样」。

**时长是估算。** 一个阻塞对「采到 N 次」≈ 等了 N × (asp_sample_interval × asp_flush_rate) 秒。
短于这个间隔的等待可能一次也采不到 —— 「没采到」不等于「没有」。

**链按时间重叠连接。** 阻塞对是整段时间聚合出来的：A 等 B、B 等 C 只有两段时间有重叠才连成一条链，
否则是两件事，硬连起来会编出一条不存在的链。

实测（openGauss 5.0.3，10-21 18:32–18:52，故障演练第一轮，样本已落表）：5146→5144→5145→5143→5142→5141，
根 5141 是 idle in transaction（fl:K1/root），全链等在 fl.acct 上。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cached_property
from math import isfinite
from typing import Dict, List, Optional, Tuple

from common import histpattern as hp
from common.finding import Finding, Severity
from common.reentry_guard import STOP_HEAD, stop_steps
from common.grmp import stale
from common.grmp.values import as_int, is_null

PAIRS_SCRIPT = "lockwait.hist_pairs"
SESSIONS_SCRIPT = "lockwait.hist_sessions"
STATUS_SCRIPT = "lockwait.hist_status"
SCRIPTS = (STATUS_SCRIPT, PAIRS_SCRIPT, SESSIONS_SCRIPT)

GAP_LIMIT = "asp_recent_gap"   # 最近还没落表的那段:common/limits.py
TS_FMT = "%Y-%m-%d %H:%M:%S"
MAX_CHAINS = 50                # 链的条数上限(防止病态数据把输出撑爆)
# 阻塞对要**取全**再连链:只取前 20 对时,被截掉的那一对会把链从中间断开,断点被当成「根」——
# 2026-10-22 实测第二轮:5560(fl:K1/wait0,自己也在等)被报成根。展示条数另由 --limit 控制。
# v1.6.2:500 → 2000。等待者轮换排队(应用超时重试)时阻塞对远多于会话数,只取 500 对会把链从中间截断,
# 截断处还在等锁的会话被当成根(中间件结果集上限 10000 行)。
FETCH_LIMIT = 2000
BFS_BUDGET = 20000             # 每个链头往上找根时最多展开的阻塞对数(防病态数据拖慢)
IDLE_XACT = "idle in transaction"
# 根会话在时段内一次也没被采到:ASP 只采活跃会话(含 idle in transaction),纯空闲的不采。
# 实测 openGauss 5.0.3:advisory 锁链的根 5185 拿着会话级 advisory 锁、事务已结束,采样里没有它
NOT_SAMPLED = "未采到（采样不记空闲会话，可能是会话级锁如 advisory 锁的持有者）"
MAX_IDLE_ROOTS = 3


@dataclass(frozen=True)
class Pair:
    waiter: int
    holder: int
    event: str
    mode: str
    lock_object: str
    lock_decoded: str
    sql_id: str
    query: str
    samples: int
    first: str
    last: str


@dataclass(frozen=True)
class Session:
    sessionid: int
    state: str
    last_event: str
    sql_id: str
    query: str
    app: str
    client: str
    xact_start: str
    samples: int


@dataclass(frozen=True)
class Status:
    enabled: Optional[bool]
    step_s: Optional[float]
    sample_interval: str
    flush_rate: str
    retention_days: str
    samples: Optional[int]      # 时段内落表样本数
    db_now: str
    table_first: str = ""       # gs_asp 里样本最早 / 最新到哪(空 = 表里一个样本都没有)
    table_last: str = ""
    flush_mode: str = ""        # asp_flush_mode:table / file / all
    sample_num: str = ""        # asp_sample_num:内存最多留几个样本(写满才落表)


@dataclass(frozen=True)
class Chain:
    path: Tuple[int, ...]       # 等待者 → … → 根
    wait_s: Optional[float]     # 有实测采样间隔时估算链头等待
    first: str
    last: str
    lock: str                   # 等待事件 / 请求的锁模式
    lock_object: str
    sql_id: str                 # 链头(最末端等待者)的语句
    query: str


@dataclass(frozen=True)
class Gap:
    """时段里看不到的一段。recent 在落表覆盖之后，early 在落表覆盖之前。"""
    begin: str
    end: str
    kind: str


@dataclass(frozen=True)
class HistReport:
    begin: str
    end: str
    status: Optional[Status]
    unavailable: str            # 非空 = 这段时间回看不了,写明原因
    pairs: Tuple[Pair, ...] = ()
    sessions: Tuple[Session, ...] = ()
    chains: Tuple[Chain, ...] = ()
    truncated: bool = False     # 阻塞对取满了 FETCH_LIMIT,链可能不全

    @cached_property
    def _by_sid(self) -> Dict[int, Session]:
        out: Dict[int, Session] = {}
        for s in self.sessions:
            out.setdefault(s.sessionid, s)
        return out

    def session(self, sid: int) -> Optional[Session]:
        return self._by_sid.get(sid)

    @cached_property
    def _blocked(self) -> Dict[int, int]:
        return blocked_by_root(self.chains, self.pairs)

    def blocked(self) -> Dict[int, int]:
        """根 → 挡住的会话数,在全部阻塞对上数(不受链条数上限影响)。"""
        return dict(self._blocked)

    @cached_property
    def mutual_keys(self):
        """轮流互等的会话对集合(histpattern.mutual_keys)。"""
        return hp.mutual_keys(self.pairs)

    @cached_property
    def mutual(self) -> tuple:
        """轮流互等的会话对(histpattern.mutual_groups):(A, B, A 等 B 次数, B 等 A 次数, 首次, 末次)。"""
        return hp.mutual_groups(self.pairs) if self.mutual_keys else ()

    @cached_property
    def roots(self) -> Tuple[int, ...]:
        """链的根,按直接或间接挡住的会话数从多到少。阻塞对被截断时,最后一次采到时自己也在等锁的会话不算根
        (它在等谁的那几对被截掉了),见 waiting_roots。"""
        seen: List[int] = []
        for c in self.chains:
            if c.path[-1] not in seen and c.path[-1] not in self.waiting_roots:
                seen.append(c.path[-1])
        blocked = self.blocked()
        return tuple(sorted(seen, key=lambda r: -blocked.get(r, 0)))

    @cached_property
    def waiting_roots(self) -> Tuple[int, ...]:
        """阻塞对取满上限(truncated)时,走到头的会话最后一次采到时自己也在等锁(等待事件是阻塞对里出现过的锁等待):
        它在等谁的那几对多半被截掉了,不是真正的根。没截断时为空。"""
        if not self.truncated:
            return ()
        lock_events = {p.event for p in self.pairs if p.event}
        out: List[int] = []
        for c in self.chains:
            r = c.path[-1]
            s = self.session(r)
            if s and s.state == "active" and s.last_event in lock_events and r not in out:
                out.append(r)
        return tuple(out)

    @property
    def gaps(self) -> Tuple[Gap, ...]:
        return gaps(self.status, self.begin, self.end) if self.status else ()


# ---------------------------------------------------------------- 解析

def _text(v) -> str:
    return "" if is_null(v) else " ".join(str(v).split())


def _int(v, default: int = 0) -> int:
    return default if is_null(v) else as_int(v)


def parse_status(rows) -> Status:
    kv = {str(r.get("item") or ""): _text(r.get("value")) for r in rows or []}
    try:
        interval = float(kv.get("asp_sample_interval") or 0)
        flush_rate = float(kv.get("asp_flush_rate") or 0)
        step = interval * flush_rate if min(interval, flush_rate) > 0 else 0.0
    except ValueError:
        step = 0.0
    enabled = {"on": True, "true": True, "1": True, "off": False, "false": False, "0": False}
    count = kv.get("samples_in_window", "")
    return Status(enabled=enabled.get(kv.get("enable_asp", "").lower()),
                  step_s=step if isfinite(step) and step > 0 else None,
                  sample_interval=kv.get("asp_sample_interval", ""),
                  flush_rate=kv.get("asp_flush_rate", ""),
                  retention_days=kv.get("asp_retention_days", ""),
                  samples=int(count) if count.isascii() and count.isdigit() else None,
                  db_now=kv.get("now", ""),
                  table_first=kv.get("table_first", ""), table_last=kv.get("table_last", ""),
                  flush_mode=kv.get("asp_flush_mode", "").lower(),
                  sample_num=kv.get("asp_sample_num", ""))


def parse_pairs(rows) -> Tuple[Pair, ...]:
    return tuple(Pair(waiter=_int(r.get("waiter_sessionid")), holder=_int(r.get("holder_sessionid")),
                      event=_text(r.get("wait_event")), mode=_text(r.get("waiter_mode")),
                      lock_object=_text(r.get("lock_object")), lock_decoded=_text(r.get("lock_decoded")),
                      sql_id=_text(r.get("waiter_sql_id")), query=_text(r.get("waiter_query")),
                      samples=_int(r.get("samples")), first=_text(r.get("first_seen")),
                      last=_text(r.get("last_seen")))
                 for r in rows or [])


def parse_sessions(rows) -> Tuple[Session, ...]:
    return tuple(Session(sessionid=_int(r.get("sessionid")), state=_text(r.get("state")),
                         last_event=_text(r.get("last_event")), sql_id=_text(r.get("sql_id")),
                         query=_text(r.get("query")), app=_text(r.get("application_name")),
                         client=_text(r.get("client_addr")), xact_start=_text(r.get("xact_start")),
                         samples=_int(r.get("samples")))
                 for r in rows or [])


# ---------------------------------------------------------------- 连链

def est_seconds(p: Pair, step_s: Optional[float]) -> Optional[float]:
    return p.samples * step_s if step_s is not None else None


def _overlap(a: Pair, b: Pair) -> bool:
    # 时间串同一格式(YYYY-MM-DD HH:MM:SS),按字符串比即按时间比
    return a.first <= b.last and b.first <= a.last


def _root_path(head: Pair, by_waiter: Dict[int, List[Pair]]) -> Optional[Tuple[Pair, ...]]:
    """从链头那一对出发,沿「阻塞者自己也在等别人(且时间重叠)」广度优先往上走,到第一个不再等任何人的阻塞者
    (根)为止,返回最短的那条路径。

    走不到根返回 None:阻塞对首尾相接成环(等待者轮换排队时相邻的对会接成环)时,环上的会话自己也在等,
    不是根 —— v1.6.2 之前遇环就停,把停下处那个还在等的会话当成根,于是列出十几个「各挡住 299」的假根,
    真正不再等任何人的根反倒夹在中间。"""
    queue = deque([(head,)])
    seen = {head}
    while queue and len(seen) <= BFS_BUDGET:
        path = queue.popleft()
        cur = path[-1]
        nxt = [p for p in by_waiter.get(cur.holder, ()) if _overlap(cur, p)]
        if not nxt:
            return path
        on_path = {e.waiter for e in path}
        for p in nxt:
            if p in seen or p.holder in on_path:
                continue
            seen.add(p)
            queue.append(path + (p,))
    return None


def _as_chain(edges: Tuple[Pair, ...], step_s: Optional[float]) -> Chain:
    locked = next((e for e in edges if e.lock_object), None)
    head = edges[0]
    return Chain(path=tuple(e.waiter for e in edges) + (edges[-1].holder,),
                 wait_s=est_seconds(head, step_s), first=head.first, last=head.last,
                 lock="%s %s" % (head.event, head.mode) if head.mode else head.event,
                 lock_object=locked.lock_object if locked else "",
                 sql_id=head.sql_id, query=head.query)


def _contains(big: Tuple[int, ...], small: Tuple[int, ...]) -> bool:
    n = len(small)
    return any(big[i:i + n] == small for i in range(len(big) - n + 1))


def chain_pairs(pairs: Tuple[Pair, ...]) -> Tuple[Pair, ...]:
    """连链用的阻塞对:去掉轮流互等的会话对(两个方向都采到、时间交错;见 histpattern),它们没有固定的根。"""
    keys = hp.mutual_keys(pairs)
    return tuple(p for p in pairs if not hp.is_mutual(p, keys))


def build_chains(pairs: Tuple[Pair, ...], step_s: Optional[float]) -> Tuple[Chain, ...]:
    """链头 = 只在等、不挡别人的会话(时段内);从它往上走到根(不再等任何人的阻塞者)。去掉被更长的链包含的。
    轮流互等的会话对不连链(另列,见 histpattern);走不到根的链头(全在环里)不出链。"""
    pairs = chain_pairs(pairs)
    holders = {p.holder for p in pairs}
    by_waiter: Dict[int, List[Pair]] = {}
    for p in pairs:
        by_waiter.setdefault(p.waiter, []).append(p)
    heads = [p for p in pairs if p.waiter not in holders] or list(pairs)   # 没有链头时逐对试
    paths: List[Tuple[Pair, ...]] = []
    for p in heads:
        found = _root_path(p, by_waiter)
        if found:
            paths.append(found)
        if len(paths) >= MAX_CHAINS:
            break
    chains = sorted((_as_chain(e, step_s) for e in paths), key=lambda c: (-len(c.path), -(c.wait_s or 0), c.path))
    kept: List[Chain] = []
    for c in chains:
        if not any(_contains(k.path, c.path) for k in kept):
            kept.append(c)
    return tuple(kept)


def chain_heads(pairs: Tuple[Pair, ...]) -> int:
    """链头会话数(只在等、不挡别人的会话;不算轮流互等)。链只连 MAX_CHAINS 条,链头比这多时链是截断的。"""
    pairs = chain_pairs(pairs)
    holders = {p.holder for p in pairs}
    return len({p.waiter for p in pairs if p.waiter not in holders})


def _downstream(root: int, by_holder: Dict[int, List[Pair]]) -> set:
    """完整阻塞图上根直接或间接挡住的会话:从挂在根上的阻塞对往等待方一侧走,规则与连链相同
    (上一对的等待者是下一对的持有者,且两对时间重叠);按对去重,遇环停下。不受 MAX_CHAINS 限制。"""
    out: set = set()
    seen: set = set()
    stack = list(by_holder.get(root, ()))
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p.waiter == root:
            continue
        out.add(p.waiter)
        stack.extend(q for q in by_holder.get(p.waiter, ()) if _overlap(q, p))
    return out


def blocked_by_root(chains: Tuple[Chain, ...], pairs: Tuple[Pair, ...] = ()) -> Dict[int, int]:
    """根 → 它直接或间接挡住的不同会话数。

    给了 pairs 就在完整阻塞图上数(v1.6.1):链条数有 MAX_CHAINS 上限,只按链上出现的会话数会少算 ——
    阻塞对多于链条上限时,根阻塞者的「挡住 N」会远小于同一份输出里「M 个会话被挡」。只给链是旧口径(根仍取自链)。"""
    out: Dict[int, set] = {}
    for c in chains:
        out.setdefault(c.path[-1], set()).update(c.path[:-1])
    if pairs:
        by_holder: Dict[int, List[Pair]] = {}
        for p in pairs:
            by_holder.setdefault(p.holder, []).append(p)
        for root, got in out.items():
            got.update(_downstream(root, by_holder))
    return {k: len(v) for k, v in out.items()}


# ---------------------------------------------------------------- 覆盖范围

def _dt(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(s, TS_FMT)
    except (TypeError, ValueError):
        return None


def _retention_floor(st: Status) -> Optional[datetime]:
    """落表样本保留期的下限(此刻 − asp_retention_days)。"""
    now = _dt(st.db_now)
    try:
        days = float(st.retention_days or 0)
    except ValueError:
        days = 0.0
    return now - timedelta(days=days) if now and days else None


def _edge_slack(st: Status) -> timedelta:
    """落表样本之间本来就隔 step_s 秒;间隔不知道时不留余量。"""
    return timedelta(seconds=st.step_s) if st.step_s else timedelta(0)


def gaps(st: Status, begin: str, end: str) -> Tuple[Gap, ...]:
    """按 gs_asp 首末落表时间划分覆盖边界。表内记录不能证明空档的成因。
    时段跨过了最新样本、终点离它又不到一个落表样本间隔(step_s)时,尾巴不算缺口 —— 例如终点取「此刻」、
    最新样本是几秒前的,这几秒里本来就还不到下一个样本,报成「回看不了」是误报;起点那头同理。
    整段都在最新样本之后(或最早样本之前)的照旧算缺口;间隔不知道时照旧都算。"""
    b, e = _dt(begin), _dt(end)
    if b is None or e is None or e <= b:
        return ()
    lo, hi = _dt(st.table_first), _dt(st.table_last)
    if hi is None:
        return (Gap(begin, end, "recent"),)
    slack = _edge_slack(st)
    out = []
    if lo is not None and b < lo and not (e > lo and lo - b < slack):
        out.append(Gap(begin, min(e, lo).strftime(TS_FMT), "early"))
    if e > hi and not (b < hi and e - hi < slack):
        out.append(Gap(max(b, hi).strftime(TS_FMT), end, "recent"))
    return tuple(out)


def recent_gap(rep: HistReport) -> Optional[Gap]:
    return next((g for g in rep.gaps if g.kind == "recent"), None)


def gap_label(g: Gap) -> str:
    """'MM-DD HH:MM – MM-DD HH:MM'(同一天只写一次日期),给限制说明与依据用。"""
    tail = g.end[11:16] if g.begin[:10] == g.end[:10] else g.end[5:16]
    return "%s – %s" % (g.begin[5:16], tail)


def memory_gap(st: Optional[Status]) -> bool:
    """本次配置是否启用采样并写表，据此附上最近窗口的查询限制。"""
    return bool(st and st.enabled and st.flush_mode in ("table", "all"))


def limit_items(rep: HistReport) -> tuple:
    """回看碰到「最近还没落表」那段时附的限制说明条目(common/limits.py)。没碰到返回空。"""
    g = recent_gap(rep)
    if g is None or not memory_gap(rep.status):
        return ()
    return ((GAP_LIMIT, {"gap": gap_label(g)}),)


def coverage_text(st: Status) -> str:
    """gs_asp 覆盖到哪(一句话,依据与「回看不了」的原因共用)。"""
    if not st.table_last:
        return "落表的 gs_asp 里还没有样本"
    return "落表的 gs_asp 覆盖 %s – %s，保留 %s 天" % (st.table_first or "?", st.table_last, st.retention_days or "?")


def flush_text(st: Status) -> str:
    """为什么最近那段还没落表(依据里碰到空档时补一句)。"""
    return ("内存最多留 asp_sample_num=%s 个样本，写满才把每 asp_flush_rate=%s 个落 1 个进 gs_asp"
            % (st.sample_num or "?", st.flush_rate or "?"))


def _no_samples_reason(st: Status, begin: str, end: str) -> str:
    """时段内 gs_asp 一个样本都没有:说清是哪种情况,只陈述参数与覆盖范围,不猜。"""
    if st.flush_mode == "file":
        return ("当前活跃会话采样刷到文件（asp_flush_mode=file），本工具只读 gs_asp。"
                "这段时间没有落表样本，锁阻塞回看不了")
    in_recent = any(g.kind == "recent" and g.begin == begin for g in gaps(st, begin, end))
    if st.enabled is False and (in_recent or not st.table_last):
        return "数据库当前没开活跃会话采样（enable_asp=off），这段时间没有落表样本，锁阻塞回看不了。是否开启由 DBA 评估"
    floor, e, lo = _retention_floor(st), _dt(end), _dt(st.table_first)
    if floor and e and e <= floor:
        return ("这段时间已超过活跃会话采样的保留期（asp_retention_days=%s 天），样本已清理，锁阻塞回看不了"
                % (st.retention_days or "?"))
    if lo and e and e < lo:
        return ("这段时间早于落表样本里最早的一个（%s）：过了保留期已清理，或当时还没有样本落表，锁阻塞回看不了"
                % coverage_text(st))
    if in_recent:
        newest = "gs_asp 最新的样本到 %s" % st.table_last if st.table_last else "gs_asp 里还没有样本"
        return ("gs_asp 中没有这段时间的落表样本（%s；%s），这段时间的锁阻塞回看不了。"
                "原因与替代办法见限制说明" % (newest, flush_text(st)))
    return ("这段时间里有落表样本覆盖的部分一个样本也没有（%s）：当时没有活跃会话，或实例在这批样本落表之前"
            "重启过（还没落表的样本会随重启丢失），分不清是哪一种" % coverage_text(st))


# ---------------------------------------------------------------- 取数

def collect(runner, begin: str, end: str) -> HistReport:
    """取数并连链。没样本时 unavailable 写明原因 —— 不和「没有锁等待」混为一谈。"""
    win = {"begin_time": begin, "end_time": end}
    try:
        st = parse_status(runner.run(STATUS_SCRIPT, win))
    except stale.StaleScriptError:
        # 用户已明确指定起止，阻塞对脚本自身按时间过滤。缺少采样间隔，不估算等待时长。
        pairs = parse_pairs(runner.run(PAIRS_SCRIPT, dict(win, limit=FETCH_LIMIT)))
        note = "采样覆盖未核实，不能判断全时段阻塞情况"
        if pairs:
            seen = "、".join("%s → %s" % (p.waiter, p.holder) for p in pairs[:10])
            note += "。已采到 %d 对阻塞关系，等待方 → 持有方为 %s，不能推算持续时长" % (len(pairs), seen)
        return HistReport(begin, end, None, note, pairs=pairs, truncated=len(pairs) >= FETCH_LIMIT)
    if st.samples is None:
        return HistReport(begin, end, st, "本次未取得时段内的落表样本数，无法核对历史锁阻塞")
    if st.samples <= 0:
        return HistReport(begin, end, st, _no_samples_reason(st, begin, end))
    try:
        pairs = parse_pairs(runner.run(PAIRS_SCRIPT, dict(win, limit=FETCH_LIMIT)))
    except stale.StaleScriptError:
        return HistReport(begin, end, st, "该时段有 %d 条落表样本，阻塞关系不可用，无法判断是否有锁等待" % st.samples)
    try:
        sessions = parse_sessions(runner.run(SESSIONS_SCRIPT, dict(win, limit=FETCH_LIMIT * 2))) if pairs else ()
    except stale.StaleScriptError:
        sessions = ()
    return HistReport(begin, end, st, "", pairs, sessions, build_chains(pairs, st.step_s),
                      truncated=len(pairs) >= FETCH_LIMIT)


# ---------------------------------------------------------------- 判定

def _idle_root_finding(rep: HistReport, dim: str) -> List[Finding]:
    blocked = rep.blocked()
    idle = [(r, rep.session(r)) for r in sorted(rep.roots, key=lambda x: -blocked.get(x, 0))]
    idle = [(r, s) for r, s in idle if s and s.state.startswith(IDLE_XACT)]
    if not idle:
        return []
    more = "等 %d 个" % len(idle) if len(idle) > MAX_IDLE_ROOTS else ""
    return [Finding(
        dim, "LOCK_ROOT_IDLE_XACT", Severity.WARN, "空闲事务持锁（时段回看）",
        "、".join("会话 %d" % r for r, _ in idle[:MAX_IDLE_ROOTS]) + more, "不应长期持有",
        "时段内最后一次采到时状态 idle in transaction（事务开着、不干活、锁不放）：" + "；".join(
            "%d（应用 %s，客户端 %s，事务从 %s 开始，直接或间接挡住 %d 个会话）"
            % (r, s.app or "未知", s.client or "未知", s.xact_start or "未知", blocked.get(r, 0))
            for r, s in idle[:MAX_IDLE_ROOTS])
        + "。这是事后回看：当时的会话多半已结束、会话号可能被复用，**不要据此 kill**；"
          "现在还堵着就先跑此刻的锁等待分析，长期处置是改应用的事务边界")]


def wait_value(rep: HistReport, p: Pair) -> Tuple[Optional[float], str, str]:
    """一对的估算时长:(定档用的秒数, 值文本, 证据补充)。采到次数 × 间隔不是一次连续等待时(反复重试、断续出现,
    见 histpattern)如实写明,不说成「一次等了这么久」。"""
    step = rep.status.step_s if rep.status else None
    total = est_seconds(p, step)
    if total is None:
        return None, "未测得", ""
    waiter = rep.session(p.waiter)
    since = hp.retry_start(p, waiter)
    if since:
        last = hp.last_request_s(p, step, waiter)
        return total, ("约 %.0fs（阻塞持续时长；等待方反复重试，最近一次请求约等了 %.0fs 以内）" % (total, last)), (
            "。等待方会话最近一次事务从 %s 开始，晚于这对首次采到：这对阻塞跨了等待方的多次请求（如应用超时取消后"
            "重试），采到次数 × 间隔是阻塞持续的时长，不是哪一次请求等了这么久" % since[11:])
    if hp.intermittent(p, step):
        return total, "累计约 %.0fs（断续出现，首末次相隔 %.0fs）" % (total, hp.span_s(p)), (
            "。这对在首末次之间断断续续被采到，是好几段等待，不是一次连续等待")
    return total, "约 %.0fs" % total, ""


def _mutual_findings(rep: HistReport, dim: str) -> List[Finding]:
    out = []
    step = rep.status.step_s if rep.status else None
    per = "采到次数 × %.0f 秒" % step if step else "采到次数"
    for a, b, n_ab, n_ba, first, last in rep.mutual[:MAX_IDLE_ROOTS]:
        stmt = hp.same_statement(rep.pairs, a, b)
        dup = ("两边等待时执行的是同一条语句（%s）：多半是同一个任务被并发执行了两份、按批轮流拿同一批行。%s：%s"
               % (_short(stmt), STOP_HEAD, " ".join(stop_steps(dup_who_hist(["%d ⇄ %d" % (a, b)]))))) if stmt else ""
        out.append(Finding(
            dim, "LOCK_MUTUAL_WAIT", Severity.WARN, "轮流互等（时段回看）", "会话 %d ⇄ %d" % (a, b), "不应持续出现",
            "%s – %s 两个方向都采到：%d 等 %d 采到 %d 次，%d 等 %d 采到 %d 次。两边交替持锁、彼此短暂等待，没有固定的根；"
            "按%s算出的不是一次连续等待，单次等多久这份采样测不出。这不是数据库会报错的死锁（死锁会被检测并中止一方）。%s"
            "不要按「找根会话、结束它」处理，调大锁等待超时也解决不了交替持锁"
            % (first[5:16], last[11:16], a, b, n_ab, b, a, n_ba, per, dup)))
    return out


def dup_who_hist(pairs: List[str]) -> str:
    """时段回看里「几份各是谁」:只有会话号;此刻还在不在跑、pid 与已执行多久(判断进度的依据)要看此刻的会话。"""
    return ("会话 %s；时段回看看不出它们此刻还在不在跑，还在跑的用 gaussdb-lockwait（不带 --from）或 gaussdb-procinfo "
            "看 pid 与已执行多久" % "、".join(pairs))


def _short(text: str, n: int = 80) -> str:
    return text[:n] + ("…" if len(text) > n else "")


def judge(rep: HistReport, dim: str, warn_s: float, crit_s: float) -> List[Finding]:
    """阈值与此刻模式同一套(WAIT_WARN_S / WAIT_CRIT_S),值是估算时长。确定性的,LLM 不得更改。
    轮流互等的会话对单独判(LOCK_MUTUAL_WAIT),不参与「最长锁等待」。"""
    if rep.unavailable or not rep.pairs:
        return []
    mutual = _mutual_findings(rep, dim)
    pairs = chain_pairs(rep.pairs)
    if not pairs:
        return mutual
    step = rep.status.step_s
    top = max(pairs, key=lambda p: (p.samples, p.first))
    longest, value, extra = wait_value(rep, top)
    if longest is None:
        seen = Finding(dim, "LOCK_BLOCKED", Severity.NOTICE, "时段内采到锁阻塞", "已采到", "有阻塞记录",
                       "会话 %d 等待会话 %d，采到 %d 次。本次缺少完整采样间隔，无法估算等待时长。"
                       % (top.waiter, top.holder, top.samples))
        return [seen] + mutual + _idle_root_finding(rep, dim)
    if longest >= crit_s:
        code, sev, thr = "LOCK_WAIT_LONG", Severity.CRITICAL, ">=%.0fs" % crit_s
    elif longest >= warn_s:
        code, sev, thr = "LOCK_WAIT", Severity.WARN, ">=%.0fs" % warn_s
    else:
        code, sev, thr = "LOCK_BLOCKED", Severity.NOTICE, ">0"
    waiters = {p.waiter for p in rep.pairs}
    where = top.lock_object or ("%s 锁" % top.event)
    return [Finding(
        dim, code, sev, "最长锁等待（时段回看）", value, thr,
        "%s – %s 活跃会话采样（gs_asp）里 %d 个会话被挡；最久的是会话 %d 等会话 %d（%s，%s），采到 %d 次"
        "（%s – %s，每 %.0f 秒一个样本）%s"
        % (rep.begin[5:16], rep.end[5:16], len(waiters), top.waiter, top.holder, where, top.mode or top.event,
           top.samples, top.first[11:], top.last[11:], step, extra))] + mutual + _idle_root_finding(rep, dim)
