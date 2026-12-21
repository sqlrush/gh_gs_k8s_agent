"""首诊里此刻会话的构成(1.6.2):活跃会话按等待状态的分布、停在提交上等同步备的一拨、同一应用拼常量的一拨。

**为什么要有。** 首诊原先从会话采样里只数「等锁的有多少」:锁链挡住的那一拨有候选,同时卡在别处的另一拨没有 ——
  · 同步备变慢时,每个写事务都停在提交上等备机确认(等待状态 wait wal sync),不等任何锁、不在任何阻塞链上;
    活跃会话里除去等锁的还有一大拨,首诊只给锁一个候选,模型就把卡住的会话全归到锁上;
  · 应用把常量直接拼进语句时,每次执行都是一条新语句(语句号各不相同),每次都要重新解析、生成计划:同一应用的
    很多会话都在 CPU 上,却分散在许多条写法相同、语句号不同的语句上,按语句数「谁在吃 CPU」永远排不上。
所以从首诊已有的会话采样(emergency.snapshot_capture,不加白名单脚本)再算三样:
  · 活跃前台会话按等待状态的分布(各状态里会话最多的应用),作背景,摘要里总会列出;
  · 停在日志同步上(wait wal sync / wait data sync)、不在阻塞链上的会话够多时,记一条证据、给一个候选
    「写事务提交在等同步备确认」;首诊随后补取复制分段(health.replication,体检已有的脚本)作佐证;
  · 同一应用的活跃会话里,写法相同(去掉常量后一样)、语句号却几乎各不相同的够多时,记一条证据、给一个候选。
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

WAIT_SOURCE = "triage.wait_mix"
WAIT_METRIC = "active_wait_mix"
COMMIT_SOURCE = "triage.commit_wait"
COMMIT_METRIC = "sync_commit_waiters"
COHORT_SOURCE = "triage.app_literal_sql"
COHORT_METRIC = "app_distinct_sql_sessions"
SOURCES = (WAIT_SOURCE, COMMIT_SOURCE, COHORT_SOURCE)

COMMIT_MIN = 10              # 停在日志同步上的前台会话至少这么多个,才算一拨
COMMIT_SHARE_PCT = 15.0      # 且占活跃前台会话的这么多(够这两条只记背景证据)
# 升为根因候选还要两条(v1.6.2:开着同步提交、写入频繁时,任何一刻都有一两成会话停在提交上各等几毫秒,是常态):
# 占比明显高于这种常态,且题面问的是写路径上的症状(业务说法也算:转账卡住、下单慢、支付失败、超时……)
COMMIT_CANDIDATE_SHARE_PCT = 30.0
_WRITE_SYMPTOM = re.compile(
    r"提交[^，。；,;]{0,4}(?:慢|卡|超时|失败|等)|写(?:入|得)?[^，。；,;]{0,2}(?:慢|卡|超时|失败)|"
    r"(?:转账|交易|下单|订单|支付|入账|记账|扣款|缴费|插入|更新|落库)[^，。；,;]{0,10}(?:卡|慢|超时|失败|报错|堵|不动)|"
    r"超时|卡住|卡死|堵住|hang", re.I)
COHORT_MIN = 8               # 同一应用同一写法的会话(个次)至少这么多
COHORT_DISTINCT_PCT = 70.0   # 其中语句号互不相同的占比
SHAPE_CHARS = 90             # 比较写法只看去掉常量后的前这么多个字符(采样的语句文本会被截断)
TOP_GROUPS = 5

COMMIT_TITLE = "写事务提交在等同步备确认，会话停在提交上"
COMMIT_OBJECT = "同步提交"
COMMIT_BASIS = "此刻的会话采样里，这一拨会话停在日志同步上等备机确认，不在任何阻塞链上。"
COMMIT_CHECK = ("核对同步备的状态与落后分段（gaussdb-health 的复制维度），确认提交变慢是否来自同步备确认变慢；"
                "同时确认这一拨会话与锁链挡住的会话互不重叠，只处理持锁会话放行不了它们。")
COMMIT_VERIFY = "复查活跃会话按等待状态的分布：停在日志同步上的会话数回落，同步备的落后量不再增长。"
# 停在提交上的会话:事务在主库本地已经提交,只差备机确认。结束它们放行不了提交,只会让应用重试、可能重复执行。
COMMIT_DONT = "不要结束或取消停在提交上的会话：它们的事务在主库本地已提交，强行结束会让应用重试，可能重复执行。"
COMMIT_RISK = ("只读核查，不影响业务；同步备本身的处理（主机、磁盘、网络或提交方式的调整）需另走变更审批。"
               + COMMIT_DONT)
# 复制落后分段并列作佐证时的读法
COMMIT_SEGMENT_NOTE = ("提交等的是哪一段的确认，由提交方式决定；回放段持续上涨说明备机磁盘或 IO 有问题，"
                       "同一台备机的应答也可能跟着变慢。")
# 止血(需审批):运维确认同步备故障后,临时让主库提交不再等这台同步备。调参对象须出自实测(摘要里的提交方式)。
COMMIT_RELIEF_PARAM = "synchronous_commit"
COMMIT_RELIEF = ("运维确认同步备故障后，经变更审批，临时让主库提交不再等这台同步备（降低提交等待级别，或调整同步备配置），"
                 "由 DBA 人工执行。")
COMMIT_RELIEF_VERIFY = "停在日志同步上的会话数回落、提交耗时恢复；同步备恢复并追平后改回原来的提交方式，再复查一次。"
COMMIT_RELIEF_RISK = "降级期间主库一旦故障，最近已提交、还没到备机的事务可能丢失；备机恢复并追平后要改回。" + COMMIT_DONT
COHORT_TITLE = "同一应用的大量会话在执行写法相同、语句号各不相同的语句（常量拼进语句，每次重新解析）"
COHORT_BASIS = "此刻的会话采样里，该应用的活跃会话执行的是同一种写法，语句号却几乎各不相同。"
COHORT_VERIFY = "复查该应用活跃会话的语句号：同一写法收敛到少数几条语句，实例 CPU 随之回落。"
COHORT_RISK = "改成绑定变量需要应用改代码并发布；限流会让该应用部分请求变慢，需要业务确认。"
COHORT_CHECK_VERIFY = "最近两个快照之间解析、计划耗时占数据库总耗时的比例明显高于平时。"

_SYNC_WAIT = re.compile(r"^wait\s+(?:wal|data)\s+sync", re.I)
_LITERAL = re.compile(r"'(?:[^']|'')*'?|(?<![\w$])[-+]?\d+(?:\.\d+)?(?![\w$])|\$\d+")
_SPACE = re.compile(r"\s+")


def _foreground(rows: Iterable[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    return [r for r in rows if isinstance(r, Mapping) and str(r.get("client_connection")) == "1"
            and str(r.get("state") or "") == "active"]


def _status(row: Mapping[str, Any]) -> str:
    status = str(row.get("wait_status") or "").strip()
    return "在 CPU 上（无等待）" if status.lower() in ("", "none") else status


def _app(row: Mapping[str, Any]) -> str:
    return str(row.get("app_name") or "").strip() or str(row.get("usename") or "").strip() or "未标应用"


def _sid(row: Mapping[str, Any]) -> str:
    return str(row.get("unique_sql_id") or row.get("sql_id") or "").strip()


def _apps_text(rows: Sequence[Mapping[str, Any]], limit: int = 2) -> str:
    counts = Counter(_app(r) for r in rows).most_common(limit)
    return "、".join("%s %d 个" % (app, n) for app, n in counts)


def wait_mix(sessions: Optional[Sequence[Mapping[str, Any]]]) -> Tuple[Dict[str, Any], ...]:
    """活跃前台会话按等待状态的分布(背景证据,不挂对象)。"""
    active = _foreground(sessions or ())
    if not active:
        return ()
    groups: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in active:
        groups[_status(row)].append(row)
    ranked = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    parts = ["%s %d 个（%s）" % (status, len(rows), _apps_text(rows)) for status, rows in ranked[:TOP_GROUPS]]
    rest = sum(len(rows) for _, rows in ranked[TOP_GROUPS:])
    summary = "同次会话采样中活跃前台会话 %d 个，按等待状态：%s%s" % (
        len(active), "；".join(parts), "；其余 %d 个" % rest if rest else "")
    return ({"source": WAIT_SOURCE, "category": "wait_event", "metric": WAIT_METRIC, "value": len(active),
             "summary": summary},)


def commit_waiters(sessions: Optional[Sequence[Mapping[str, Any]]]) -> List[Mapping[str, Any]]:
    """停在日志同步上、不在阻塞链上的活跃前台会话。"""
    return [r for r in _foreground(sessions or ()) if _SYNC_WAIT.match(str(r.get("wait_status") or "").strip())
            and str(r.get("block_sessionid") or "0").strip() in ("", "0")]


# 停在提交上的那一拨有多大:一个都没有 / 有但不够一拨(同步提交的常态) / 够一拨(COMMIT_MIN 个且占 COMMIT_SHARE_PCT)
NONE, BACKGROUND, WAVE = "none", "background", "wave"


@dataclass(frozen=True)
class CommitWave:
    """停在日志同步上、不在阻塞链上的活跃前台会话。首诊(commit_evidence)与应急快报(common/emergency.py
    commit_report)共用这一套判据和取数,门槛只在这里定。"""
    waiters: Tuple[Mapping[str, Any], ...] = ()
    active: int = 0          # 同次采样的活跃前台会话数
    share: float = 0.0       # waiters 占 active 的百分比(一位小数)
    level: str = NONE

    @property
    def count(self) -> int:
        return len(self.waiters)

    @property
    def strong(self) -> bool:
        """够一拨,且占比明显高于同步提交的常态(COMMIT_CANDIDATE_SHARE_PCT)。"""
        return self.level == WAVE and self.share >= COMMIT_CANDIDATE_SHARE_PCT

    def statuses(self) -> str:
        return "、".join(sorted({str(r.get("wait_status")).strip() for r in self.waiters}))

    def apps(self, limit: int = 3) -> Tuple[str, ...]:
        return tuple(app for app, _ in Counter(_app(r) for r in self.waiters).most_common(limit))

    def apps_text(self, limit: int = 3) -> str:
        return _apps_text(self.waiters, limit)

    def top_statement(self) -> Tuple[str, int, str]:
        """(语句号, 会话数, 语句样本):这一拨里会话最多的那条语句;语句号都没取到时为 ("", 0, "")。"""
        counts = Counter(_sid(r) for r in self.waiters if _sid(r) not in ("", "0"))
        if not counts:
            return "", 0, ""
        top_sql, hits = counts.most_common(1)[0]
        sample = next((str(r.get("query_sample") or "").strip() for r in self.waiters if _sid(r) == top_sql), "")
        return top_sql, hits, sample


def commit_wave(sessions: Optional[Sequence[Mapping[str, Any]]]) -> CommitWave:
    """从一次会话采样里量出停在提交上的那一拨。"""
    active = _foreground(sessions or ())
    waiting = tuple(commit_waiters(sessions))
    if not active or not waiting:
        return CommitWave(waiters=waiting, active=len(active))
    share = round(len(waiting) * 100.0 / len(active), 1)
    level = WAVE if len(waiting) >= COMMIT_MIN and share >= COMMIT_SHARE_PCT else BACKGROUND
    return CommitWave(waiters=waiting, active=len(active), share=share, level=level)


def commit_evidence(sessions: Optional[Sequence[Mapping[str, Any]]],
                    sync_setting: str = "") -> Tuple[Dict[str, Any], ...]:
    """停在日志同步上的会话够一拨时,给一条证据(objects:应用名与它们最多的语句号)。"""
    wave = commit_wave(sessions)
    if wave.level != WAVE:
        return ()
    top_sql, top_hits, sample = wave.top_statement()
    statement = ("；其中 %d 个的当前语句是 %s（%s）" % (top_hits, top_sql, " ".join(sample.split())[:60])
                 if top_sql else "")
    setting = "；主库提交方式 synchronous_commit = %s" % sync_setting if sync_setting else ""
    summary = ("同次会话采样中 %d/%d 个活跃前台会话（占 %.1f%%）在等待日志同步到备机确认（等待状态 %s），"
               "不在任何阻塞链上：%s%s%s") % (
        wave.count, wave.active, wave.share, wave.statuses(), wave.apps_text(3), statement, setting)
    return ({"source": COMMIT_SOURCE, "category": "wait_event", "metric": COMMIT_METRIC, "value": wave.count,
             "contribution_pct": wave.share, "summary": summary,
             "objects": (COMMIT_OBJECT, *wave.apps(3), *((top_sql,) if top_sql else ()))},)


def write_symptom(query_text: str) -> bool:
    """题面问的是写路径上的症状(提交 / 写入慢,交易、下单、支付卡住或超时这类业务说法)。"""
    return bool(_WRITE_SYMPTOM.search(str(query_text or "")))


def commit_candidate(item: Any, query_text: str) -> bool:
    """停在提交上的那一拨能不能升为根因候选:占比明显高于同步提交的常态,且题面问的是写路径症状;否则只作背景。"""
    try:
        share = float(getattr(item, "contribution_pct", None) or 0)
    except (TypeError, ValueError):
        share = 0.0
    return share >= COMMIT_CANDIDATE_SHARE_PCT and write_symptom(query_text)


def _shape(text: Any) -> str:
    body = _SPACE.sub(" ", _LITERAL.sub("?", str(text or ""))).strip().lower()
    return body[:SHAPE_CHARS]


def _cohort(series: Sequence[Sequence[Mapping[str, Any]]]):
    """(会话次数, 应用, 写法, 行, 语句号集合, 互不相同占比);没有这一拨时 None。"""
    groups: Dict[Tuple[str, str], List[Mapping[str, Any]]] = defaultdict(list)
    seen = set()
    for rows in series:
        for row in _foreground(rows):
            shape = _shape(row.get("query_sample"))
            # 同一会话几次采样都在跑同一条语句只算一个次:长语句不该被当成「语句号重复」,绑定变量的应用也不会被凑数
            key = (str(row.get("sessionid") or row.get("pid") or ""), _sid(row))
            if shape and _sid(row) not in ("", "0") and key not in seen:
                seen.add(key)
                groups[(_app(row), shape)].append(row)
    found = []
    for (app, shape_text), rows in groups.items():
        sids = {_sid(r) for r in rows}
        distinct = round(len(sids) * 100.0 / len(rows), 1)
        if len(rows) >= COHORT_MIN and len(sids) >= COHORT_MIN and distinct >= COHORT_DISTINCT_PCT:
            found.append((len(rows), app, shape_text, rows, sids, distinct))
    return max(found, key=lambda f: (f[0], f[1])) if found else None


def cohort_evidence(series: Sequence[Sequence[Mapping[str, Any]]]) -> Tuple[Dict[str, Any], ...]:
    """同一应用、同一写法、语句号几乎各不相同的活跃会话够多时,给一条证据(objects 首项是应用名)。"""
    found = _cohort(series)
    if found is None:
        return ()
    hits, app, _, rows, sids, distinct = found
    on_cpu = sum(str(r.get("wait_status") or "").strip().lower() in ("", "none") for r in rows)
    sample = " ".join(str(rows[0].get("query_sample") or "").split())[:100]
    summary = ("%d 次会话采样里，应用 %s 有 %d 个次活跃会话在执行同一种写法的语句（去掉常量后相同），语句号却有 %d 个"
               "（互不相同占 %.1f%%），其中 %d 个次在 CPU 上：常量直接拼进语句，每次都是新语句，"
               "每次都要重新解析、生成计划，解析耗时推高 CPU；写法 %s") % (
        len(series), app, hits, len(sids), distinct, on_cpu, sample)
    return ({"source": COHORT_SOURCE, "category": "sql", "metric": COHORT_METRIC, "value": hits,
             "summary": summary, "objects": (app, *sorted(sids)[:3])},)


def cohort_filter(series: Sequence[Sequence[Mapping[str, Any]]]):
    """拼常量那一拨的判别函数(同一应用、同一写法);没有这一拨时为 None。"""
    found = _cohort(series)
    if found is None:
        return None
    app, shape = found[1], found[2]
    return lambda row: _app(row) == app and _shape(row.get("query_sample")) == shape


def observe(series: Sequence[Sequence[Mapping[str, Any]]], sync_setting: str = "") -> Tuple[Dict[str, Any], ...]:
    """series 是此刻的会话采样(首轮一份,问 CPU 时补采后的几份)。返回各条证据的字段。"""
    if not series:
        return ()
    first = series[0]
    return (*wait_mix(first), *commit_evidence(first, sync_setting), *cohort_evidence(series))


# ---------------------------------------------------------------- 处置文字

def cohort_owner(item: Any) -> str:
    app = str(item.objects[0]) if item.objects else ""
    return app + " 的负责人" if re.fullmatch(r"[a-z][a-z0-9_-]*", app, re.I | re.ASCII) else "应用负责人"


def cohort_fix_text(item: Any) -> str:
    return ("请%s把这类语句里直接拼进去的常量改成绑定变量（预编译语句），让同一写法复用同一条语句和计划，"
            "改好之前先降低这类请求的并发。") % cohort_owner(item)


def cohort_check_text(item: Any) -> str:
    return "用 gaussdb-waitevent 看最近两个快照之间解析、计划耗时占数据库总耗时的比例，与前一天同一时段对照。"


def commit_check_text(with_lag: bool = False) -> str:
    """提交等同步备的复查;复制落后分段并列作佐证时,补一句怎么读分段。"""
    return COMMIT_CHECK + (COMMIT_SEGMENT_NOTE if with_lag else "")


def commit_relief_ready(item: Any) -> bool:
    """止血项的调参对象(主库提交方式)要出自这条实测的摘要,否则证据门认不了它。"""
    return re.search(r"(?<![a-z_])%s(?![a-z_])" % COMMIT_RELIEF_PARAM, str(getattr(item, "summary", "")), re.I) is not None
