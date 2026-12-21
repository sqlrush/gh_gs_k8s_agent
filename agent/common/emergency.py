"""应急止血快报(diagnose.py emergency)的阻塞源头与会话采样小结(v1.6.2 从 diagnose.py 拆出)。

两处改动:
  · **会话采样取全**。emergency.snapshot_capture 按「等锁的排前面」取数,原先只取 50 行:等锁会话一多就被它们
    占满,持锁的根会话(事务内空闲,不在等锁)和停在别处(如 COMMIT)的第二拨会话一个都抓不到 —— 快报里根会话
    只剩「未采到对应 PID」,留证文件里也看不到第二拨。现在取 SNAPSHOT_LIMIT 行(中间件结果集上限 10000 行),
    快报里再按「等锁 / 其余业务会话停在哪」给一行小结。
  · **根会话写全**:应用、账号、状态、事务时长、最后语句从会话采样里取;根是自动清理时按 common/lockholder.py
    给处置要点(防回卷清理不该取消),不照搬「DBA 可人工断开」。
  · **重复执行的提示**:根会话的语句比它当前事务还老(语句里分批提交),直接等它的会话又在跑同一条语句时,
    多半是同一任务被并发跑了两份、轮流持锁 —— 先用 lockwait 确认,处置与 lockwait / procinfo 同一口径
    (common/reentry_guard.stop_text:先暂停自动重试 → 按依据判断保留哪份 → 数据安全 → 防复发),不往「断开根会话」引。
  · **下游受阻的会话按应用**(v1.7.2):阻塞源头之后列出等锁会话的应用分布,与下面停在提交上的另一拨对照着看,
    同一应用的超时不至于全算到根会话头上。
  · **停在提交上等同步备的另一拨**(v1.7.2,文件末尾一节):同一时刻另一拨会话停在 COMMIT 上等日志同步到备机确认
    (等待状态 wait wal sync)、不在任何阻塞链上时,快报原先只在「会话采样」里给一个分组计数,最后一句又让直接答复 ——
    回答就只写了锁链一个原因,把这一拨也算到了持锁会话头上。首诊(common/triage/session_mix.py)早就单列这一拨、
    补取复制分段作佐证,快报现在用同一套判据(session_mix.commit_wave):
      - 只在这一拨「明显」时单列:够一拨(COMMIT_MIN 个、占活跃前台 COMMIT_SHARE_PCT),且占比达到首诊升根因候选的
        COMMIT_CANDIDATE_SHARE_PCT。开着同步提交、写入频繁时任何一刻都有一两成会话停在提交上各等几毫秒,是常态,
        快报照旧、一个字不加,也不多一次调用;
      - 单列时补取一次 health.replication(体检已有的脚本),时限用快报剩下的时间(且不超过 REPLICATION_TIMEOUT_S),
        快报的总时限不变;备库上不判(备库不接写事务);
      - 写成独立的原因还要复制实测都成立:主库提交方式要等备机确认、复制视图里有同步备、它落后超过体检的告警线。
        任一条不成立只写「待核实」、原因和核查方法,不给止血 —— 不硬凑一个原因;
      - 单列了这一拨时,最后一句改为要求分开写成两个原因,不要把这一拨算到根会话头上、不要结束停在提交上的会话。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from common import io_util, lockholder
from common.grmp.safe_call import SafeResult, safe_run
from common.grmp.values import as_int, is_null
from common.reentry_guard import stop_text
from common.triage import replication as trepl
from common.triage import session_mix as tmix
from common.triage.lock_chain import analyze_lock_chain

SNAPSHOT_LIMIT = 2000      # emergency.snapshot_capture 的取数行数
GROUPS_SHOWN = 3           # 「其余业务会话停在哪」列几组
QUERY_HEAD = 40            # 分组时语句取前多少个字


def _blocked(row: dict) -> bool:
    return not is_null(row.get("block_sessionid")) and as_int(row.get("block_sessionid")) != 0


def _client(row: dict) -> bool:
    """业务连接(client_connection=1);后台线程(0)不算进「业务会话」。"""
    raw = row.get("client_connection")
    return is_null(raw) or as_int(raw) != 0


def _head(text) -> str:
    q = " ".join(str(text or "").split())
    return q[:QUERY_HEAD] + ("…" if len(q) > QUERY_HEAD else "")


def _present(value) -> str:
    text = str(value or "").strip()
    return "" if text.lower() in ("", "none", "null") else text


def _group(row: dict) -> str:
    """按「语句开头 + 在等什么」分组:有等待事件写等待事件,没有时写等待状态(如 wait wal sync 只在等待状态里)。"""
    head = _head(row.get("query_sample")) or "（无语句）"
    event, status = _present(row.get("wait_event")), _present(row.get("wait_status"))
    if event:
        return "%s（等待事件 %s）" % (head, event)
    return "%s（等待状态 %s）" % (head, status) if status else head


def snapshot_lines(snapshot, limit: int = SNAPSHOT_LIMIT) -> List[str]:
    """会话采样一行小结:共几个、等锁几个、其余业务会话主要停在哪几条语句 / 等待事件上(第二拨在这里)。"""
    rows = list(getattr(snapshot, "rows", ()) or ())
    if not getattr(snapshot, "ok", False) or not rows:
        return []
    waiting = [r for r in rows if _blocked(r)]
    others = [r for r in rows if not _blocked(r) and _client(r) and str(r.get("state") or "") == "active"]
    text = "- **会话采样**：活跃或等锁的会话共 %d 个，其中等锁 %d 个" % (len(rows), len(waiting))
    if others:
        groups = Counter(_group(r) for r in others).most_common(GROUPS_SHOWN)
        text += "；不在等锁的活跃业务会话 %d 个，主要停在：%s" % (
            len(others), "；".join("%s %d 个" % (g, n) for g, n in groups))
    if len(rows) >= limit:
        text += "（取满了 %d 行上限，可能还有更多）" % limit
    return [text + "。"]


def _root_row(snapshot, sid: str) -> dict:
    return next((r for r in getattr(snapshot, "rows", ()) or () if str(r.get("sessionid")) == sid), {})


def _who(row: dict, sid: str) -> str:
    pid = row.get("pid")
    if not pid:
        return "sessionid=%s（会话采样里没有它，应用、账号、状态未取到）" % sid
    parts = ["pid=%s" % pid]
    for key, label in (("app_name", "应用"), ("usename", "账号"), ("state", "状态")):
        if row.get(key):
            parts.append("%s %s" % (label, row[key]))
    if not is_null(row.get("xact_sec")) and str(row.get("xact_sec")).strip() != "":
        parts.append("事务已持续 %s 秒" % row["xact_sec"])
    return "，".join(parts)


def _seconds(value):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _statement(row: dict) -> str:
    return " ".join(str(row.get("query_sample") or "").split())


def duplicate_run(row: dict, snapshot, sid: str) -> str:
    """根会话正在跑的语句比它当前的事务还老(语句里在分批提交,多为存储过程),直接等它的会话跑的又是同一条语句:
    多半是同一任务被并发执行了两份、按批轮流持锁。返回那条语句;不是这种形态返回空串。"""
    if str(row.get("state") or "").lower() != "active":
        return ""
    xact, query = _seconds(row.get("xact_sec")), _seconds(row.get("query_sec"))
    stmt = _statement(row)
    if xact is None or query is None or xact >= query or not stmt:
        return ""
    waiters = (r for r in getattr(snapshot, "rows", ()) or () if str(r.get("block_sessionid")) == sid)
    return stmt if any(_statement(r) == stmt for r in waiters) else ""


DUPLICATE_LEAD = ("- **止血要点**：根会话正在执行的语句已经比它当前的事务跑得久（语句里在分批提交），等它的会话执行的又是"
                  "同一条语句：多半是同一个任务被并发执行了两份、按批轮流持锁、彼此短暂等待，不是一个长事务挡住所有人。"
                  "先用 gaussdb-lockwait 看两边是不是轮流互等，是的话按下面处置。")
DUPLICATE_TAIL = "- 不要直接断开根会话（保留哪一份按上面的依据由应用负责人确认），调大锁等待超时也解决不了。"
COPIES_SHOWN = 5   # 「这几份」最多列几个会话


def _copy(row: dict) -> str:
    return "pid %s / sessionid %s（这条语句已运行 %s 秒）" % (
        row.get("pid") or "未取到", row.get("sessionid") or "未取到", _present(row.get("query_sec")) or "未取到")


def duplicate_advice(row: dict, snapshot, sid: str, stmt: str) -> List[str]:
    """同一任务的几份:列出根会话与等它的同一条语句的会话(语句已运行多久是判断进度的依据),处置按共用的四步。"""
    waiters = [r for r in getattr(snapshot, "rows", ()) or ()
               if str(r.get("block_sessionid")) == sid and _statement(r) == stmt]
    who = "、".join(_copy(r) for r in ([row] + waiters)[:COPIES_SHOWN])
    return [DUPLICATE_LEAD, "- " + stop_text(who, indent="  "), DUPLICATE_TAIL]


APPS_SHOWN = 3             # 下游受阻的会话按应用列几个


def _app(row: dict) -> str:
    return _present(row.get("app_name")) or _present(row.get("usename")) or "未标应用"


def waiter_apps_lines(root: dict, snapshot) -> List[str]:
    """下游受阻的会话按应用分布(v1.7.2):按 sessionid 从会话采样里对上应用。只写「下游受阻 N 个」时,
    同一应用另有一拨卡在别处(如停在提交上)的会话容易被一并算到根会话头上;一个都对不上时不写。"""
    by_sid = {str(r.get("sessionid") or "").strip(): r for r in getattr(snapshot, "rows", ()) or ()}
    sids = [str(s.get("sessionid") or "").strip() for s in root.get("waiter_statements") or ()]
    found = [by_sid[s] for s in sids if s in by_sid]
    if not found:
        return []
    ranked = Counter(_app(r) for r in found).most_common()
    text = "- 下游受阻的会话按应用：" + "、".join("%s %d 个" % (app, n) for app, n in ranked[:APPS_SHOWN])
    rest = sum(n for _, n in ranked[APPS_SHOWN:])
    if rest:
        text += "、其余应用 %d 个" % rest
    if len(sids) > len(found):
        text += "（另有 %d 个不在会话采样里）" % (len(sids) - len(found))
    return [text + "。"]


def blocker_lines(chain, snapshot) -> List[str]:
    """阻塞源头 + 止血条件。根会话按下游受阻数取第一个;信息从会话采样里取。"""
    locks = analyze_lock_chain(chain.rows)
    if not locks.root_sessions:
        finding = "未取得阻塞链" if not chain.ok else ("查到环形等待" if locks.has_cycle else "当前未检测到阻塞链")
        return ["- **阻塞源头**：" + finding, "- 保留本次快照，请应用负责人核对受影响请求的日志。"]
    root = locks.root_sessions[0]
    sid = str(root["sessionid"])
    row = _root_row(snapshot, sid)
    label = "下游受阻最多的根会话" if len(locks.root_sessions) > 1 else "根会话"
    lines = ["- **阻塞源头**：%s %s（下游受阻 %d 个）%s" %
             (label, _who(row, sid), root["waiters"], "，sessionid=%s" % sid if row.get("pid") else "")]
    lines.extend(waiter_apps_lines(root, snapshot))
    if row.get("query_sample"):
        lines.append("- 根会话最后语句：%s" % _head(row["query_sample"]))
    lines.append("- 本次快照证实会话之间的阻塞关系，具体冲突行未采到。")
    kind = lockholder.autovacuum_kind(row.get("app_name"), row.get("query_sample"))
    if kind:
        lines.append("- **止血要点**：" + lockholder.advice(kind))
        return lines
    stmt = duplicate_run(row, snapshot, sid)
    if stmt:
        return lines + duplicate_advice(row, snapshot, sid, stmt)
    if str(row.get("state", "")).lower() == "idle in transaction":
        lines.append("- **止血（需人工执行）**：持锁事务空闲。应用负责人先核对业务结果，由原连接安全提交或回滚。")
    else:
        lines.append("- **止血（需人工执行）**：应用负责人先核对该根会话的业务、事务状态和影响，决定能否由原连接结束事务。")
    lines.append("- 应用侧无法处理时，DBA 须复核同一 PID 和 sessionid 仍在阻塞、评估回滚代价并取得针对该会话的授权，"
                 "才可人工断开。处理后复查等待链是否消退和受影响请求是否恢复。")
    return lines


# ---------------------------------------------------------------- 停在提交上等同步备的另一拨(v1.7.2)

REPLICATION_SCRIPT = trepl.PRIMARY_SCRIPT
REPLICATION_TIMEOUT_S = 5.0        # 补取复制状态最多等这么久(还受快报剩余时间约束)
REPLICATION_MIN_LEFT_S = 1.0       # 快报剩余不到这么多秒就不补取(与首诊补取同一档)
_NO_REMOTE_WAIT = frozenset({"off", "local", "false", "0"})   # 这些提交方式下主库提交不等备机确认
_SYNC_STATES = frozenset({"sync", "quorum"})                  # 复制视图 sync_state 里提交要等它确认的

DEFAULT_CLOSING = "应急快查结束，按以上留证和止血条件直接答复。"
_TWO_WAVES = "应急快查结束。快报里有两拨互不相干的会话：等锁的一拨和停在提交上的一拨。"
_DONT = "不要把停在提交上的那一拨算到根会话头上，也不要建议结束停在提交上的会话。按以上留证和止血条件直接答复。"
CLOSING_TWO_WAVES = _TWO_WAVES + "回答分开写成两个原因，各自写止血和复查；" + _DONT
CLOSING_TWO_WAVES_PENDING = (_TWO_WAVES + "回答分开写：锁链按上面的止血条件写；停在提交上的一拨写明待核实、原因和"
                             "核查方法；" + _DONT)
_COMMIT_ONLY = "应急快查结束。会话主要停在提交上等日志同步到备机确认，不在阻塞链上；"
CLOSING_COMMIT_ONLY = _COMMIT_ONLY + "不要建议结束停在提交上的会话。按以上核对结果和止血条件直接答复。"
CLOSING_COMMIT_ONLY_PENDING = _COMMIT_ONLY + "写明待核实、原因和核查方法，不要建议结束停在提交上的会话。按以上直接答复。"


@dataclass(frozen=True)
class SyncCheck:
    """复制实测能不能说明「提交在等一台落后的同步备」。confirmed 为假时 reason 写为什么还不能下结论。"""
    confirmed: bool
    facts: str = ""        # 复制实测一句(提交方式 + 各备库落后分段)
    reason: str = ""
    standby: str = ""      # 落后最多的那台同步备
    lag: str = ""          # 它落后多少(与体检同一写法)


@dataclass(frozen=True)
class CommitReport:
    """快报里这一拨的几行和最后一句(没有这一拨时 lines 为空、closing 照旧)。"""
    lines: Tuple[str, ...] = ()
    closing: str = DEFAULT_CLOSING


def _ok_rows(result: Any) -> Tuple[Mapping[str, Any], ...]:
    return tuple(getattr(result, "rows", ()) or ()) if getattr(result, "ok", False) else ()


def surfaced(wave: tmix.CommitWave) -> bool:
    """这一拨要不要在快报里单列:够一拨且占比明显高于同步提交的常态。"""
    return wave.strong


def has_lock_root(chain: Any) -> bool:
    """阻塞链上有根会话(快报的阻塞源头写了一个根会话)。"""
    rows = _ok_rows(chain)
    return bool(rows) and bool(analyze_lock_chain(rows).root_sessions)


def sync_setting_of(profile: Any) -> str:
    """登录建档里主库的提交方式(与首诊同一口径:param_layer 的 synchronous_commit);没建档时为空。"""
    getter = getattr(getattr(profile, "param_layer", None), "get", None)
    return str(getter(tmix.COMMIT_RELIEF_PARAM) or "").strip() if callable(getter) else ""


def fetch_replication(runner: Any, seconds_left: float) -> SafeResult:
    """补取一次复制状态,时限 = min(快报剩余时间, REPLICATION_TIMEOUT_S);剩余太少时不取。"""
    if seconds_left < REPLICATION_MIN_LEFT_S:
        return SafeResult(script=REPLICATION_SCRIPT, ok=False, skipped_reason="快报时限将到，没有补取")
    results, _timed = io_util.run_daemon_tasks(
        {REPLICATION_SCRIPT: lambda: safe_run(runner, REPLICATION_SCRIPT)}, max_workers=1,
        timeout_s=min(float(seconds_left), REPLICATION_TIMEOUT_S),
        on_error=lambda k, exc: SafeResult(script=k, ok=False, error=str(exc)[:200]),
        on_timeout=lambda k, b: SafeResult(script=k, ok=False, skipped_reason="单项超时(%.0fs)" % b),
    )
    return results.get(REPLICATION_SCRIPT) or SafeResult(script=REPLICATION_SCRIPT, ok=False, error="没有结果")


def _standby_lag(row: Mapping[str, Any]) -> int:
    value = trepl.to_int(row.get("lag_bytes"))
    return value if value is not None else -1


def _standby_name(row: Mapping[str, Any]) -> str:
    return str(row.get("application_name") or row.get("client_addr") or "同步备")


def _repl_facts(rows: Sequence[Mapping[str, Any]], setting: str) -> str:
    lag = trepl.lag_evidence(rows)
    parts = ("主库提交方式 synchronous_commit = %s" % setting if setting else "", lag[0]["summary"] if lag else "")
    return "；".join(part for part in parts if part)


def sync_check(repl: Optional[SafeResult], sync_setting: str = "") -> SyncCheck:
    """复制实测能不能说明提交在等一台落后超过告警线的同步备(只在这一拨已单列时调用)。"""
    setting = str(sync_setting or "").strip()
    rows = _ok_rows(repl)
    facts = _repl_facts(rows, setting)
    if repl is None or not repl.ok:
        why = repl.reason if repl is not None else ""
        return SyncCheck(False, facts, "复制状态这次没取到%s" % ("（%s）" % why if why else ""))
    if setting.lower() in _NO_REMOTE_WAIT:
        return SyncCheck(False, facts, "登录建档记下的主库提交方式 synchronous_commit = %s，提交不等备机确认，"
                                       "与这么多会话停在日志同步上对不上" % setting)
    sync_rows = [r for r in rows if str(r.get("sync_state") or "").strip().lower() in _SYNC_STATES]
    if not sync_rows:
        return SyncCheck(False, facts, "复制视图里没有同步备（同步备可能已断开，这时主库提交会一直等，要运维核对备机连接）")
    worst = max(sync_rows, key=_standby_lag)
    lag = trepl.human_bytes(max(_standby_lag(worst), 0))
    if _standby_lag(worst) < trepl.LAG_BYTES:
        return SyncCheck(False, facts, "同步备 %s 落后 %s，在体检告警线 %s 内，复制落后量本身没看出异常" % (
            _standby_name(worst), lag, trepl.human_bytes(trepl.LAG_BYTES)))
    return SyncCheck(True, facts, standby=_standby_name(worst), lag=lag)


def _wave_head(wave: tmix.CommitWave, with_locks: bool) -> str:
    top_sql, hits, sample = wave.top_statement()
    statement = "，其中 %d 个的当前语句是 %s" % (hits, _head(sample) or top_sql) if top_sql else ""
    tail = "；只处理上面的根会话放行不了它们" if with_locks else ""
    return ("- **另一拨（不等锁）**：%d 个活跃业务会话（占活跃前台 %.1f%%；%s）停在提交上等日志同步到备机确认"
            "（等待状态 %s%s），不在任何阻塞链上%s。") % (
        wave.count, wave.share, wave.apps_text(3), wave.statuses(), statement, tail)


def wave_lines(wave: tmix.CommitWave, check: SyncCheck, with_locks: bool) -> List[str]:
    """单列这一拨:复制实测成立才写成原因并给止血,否则写待核实与核查方法。"""
    lines = [_wave_head(wave, with_locks)]
    if not check.confirmed:
        lines.append("- **待核实**：%s。%s" % (check.reason, tmix.COMMIT_CHECK))
        if check.facts:
            lines.append("- 复制实测：%s。" % check.facts)
        lines.append("- " + tmix.COMMIT_DONT)
        return lines
    relation = "与锁链互不相干，只处理根会话解决不了这一拨" if with_locks else "不在任何阻塞链上"
    return lines + [
        "- **同步备核对**：%s。%s" % (check.facts, tmix.COMMIT_SEGMENT_NOTE),
        "- **%s原因**：写事务提交在等同步备 %s 确认，这台同步备落后 %s，超过告警线 %s；%s。" % (
            "第二个" if with_locks else "", check.standby, check.lag, trepl.human_bytes(trepl.LAG_BYTES), relation),
        "- **止血（需人工执行）**：%s风险：%s" % (tmix.COMMIT_RELIEF, tmix.COMMIT_RELIEF_RISK),
        "- 复查：%s" % tmix.COMMIT_RELIEF_VERIFY,
    ]


def closing_line(wave: tmix.CommitWave, with_locks: bool, confirmed: bool) -> str:
    """快报最后一句:单列了这一拨时要求分开写(复制实测不成立时写待核实);否则照旧。"""
    if not surfaced(wave):
        return DEFAULT_CLOSING
    if with_locks:
        return CLOSING_TWO_WAVES if confirmed else CLOSING_TWO_WAVES_PENDING
    return CLOSING_COMMIT_ONLY if confirmed else CLOSING_COMMIT_ONLY_PENDING


def commit_report(runner: Any, snapshot: Any, chain: Any, profile: Any, seconds_left: float) -> CommitReport:
    """快报里这一拨的全部行和最后一句。这一拨不明显或在备库上时原样返回(不补取、不加行)。"""
    if trepl.role(profile) == "standby":
        return CommitReport()
    wave = tmix.commit_wave(_ok_rows(snapshot))
    if not surfaced(wave):
        return CommitReport()
    with_locks = has_lock_root(chain)
    check = sync_check(fetch_replication(runner, seconds_left), sync_setting_of(profile))
    return CommitReport(lines=tuple(wave_lines(wave, check, with_locks)),
                        closing=closing_line(wave, with_locks, check.confirmed))
