"""此刻:按会话拆内存上下文,定位「哪个会话、在跑哪条 SQL、内存在哪类算子」(不依赖 resource_track_level)。

2026-12-01 v1.5.5 缘由:现场把「改 resource_track_level=operator」当成首要建议,而生产参数固定、且开了也只记代价超过
resource_track_cost 的语句。这里改用 gs_session_memory_detail:库内先按会话汇总、只取内存最高的几个会话,
再取这些会话各自最大的几个上下文(脚本 memanalyze.session_ctx_top,一次扫描、结果只有 会话数 × 每会话上下文数 行),
上下文名按 openGauss 5.0.3 实测映射到算子类型(opclass.py),会话按 sessid 尾号关联到 pg_stat_activity 拿正在执行的语句。

排序看 totalsize(分配给这个上下文的内存)而不是 usedsize:动态内存记的是分配量;openGauss 5.0.3 实测 CteScan_ 上下文
totalsize 16.5 MB、usedsize 0.5 MB,按 usedsize 会漏;GaussDB 的 TempSmallContextGroup 一行的 usedsize 是个数不是字节。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass

from common import access  # noqa: E402
import opclass
import sessrun
from collectors import activity_of
from model import DIM_OPERATOR, DimResult, Finding, Severity, degraded
from thresholds import Thresholds
from util import f, mb_fine as human_mb, summarize_err, trunc

SCRIPT = "memanalyze.session_ctx_top"
SESSIONS = 5             # 取内存最高的几个会话
PER_SESSION = 10         # 每个会话取最大的几个上下文
_MB = 1024.0 * 1024.0
_UNMATCHED = "（没关联到活动会话：可能已结束或是后台线程）"
_IDLE = "（没有正在执行的语句）"
SOURCE = "%s，按会话拆内存上下文，此刻"
NOTE = ("口径：此刻的快照 —— 内存最高的 %d 个会话、每个会话最大的 %d 个内存上下文；上下文名按实测映射到算子类型，"
        "认不出的归「其他执行器内存」或「其他（未归类）」，不猜。只看得到此刻正在执行的语句；冲高已经过去时用 history 子命令。")


@dataclass(frozen=True)
class Ctx:
    name: str
    parent: str
    total_mb: float
    kind: str


@dataclass(frozen=True)
class Session:
    sessid: str
    sesstype: str
    total_mb: float
    contexts: tuple          # Ctx,按 total_mb 降序

    def kinds(self) -> tuple:
        """((类别, MB, 上下文名们), …),按 MB 降序。"""
        acc: dict = {}
        for c in self.contexts:
            mb, names = acc.get(c.kind, (0.0, ()))
            acc = {**acc, c.kind: (mb + c.total_mb, names + (c.name,))}
        return tuple(sorted(((k, mb, names) for k, (mb, names) in acc.items()), key=lambda x: -x[1]))

    def top_operator(self):
        """内存最大的算子类别 (类别, MB, 上下文名们);没有算子内存时 None。"""
        ops = [k for k in self.kinds() if opclass.is_operator(k[0])]
        return ops[0] if ops else None

    def top_other(self):
        """算子以外最大的一类 (类别, MB, 上下文名们)。"""
        rest = [k for k in self.kinds() if not opclass.is_operator(k[0])]
        return rest[0] if rest else None


def group_sessions(rows, limit: int = SESSIONS) -> tuple:
    """脚本行 → 前 limit 个会话(纯函数)。行已按会话总量降序、会话内按上下文大小降序。"""
    order: list = []
    by_id: dict = {}
    for r in rows:
        sid = str(r.get("sessid") or "")
        if sid not in by_id:
            order = order + [sid]
            by_id = {**by_id, sid: (str(r.get("sesstype") or ""), f(r.get("sess_total")) / _MB, ())}
        stype, total, ctxs = by_id[sid]
        name, parent = str(r.get("contextname") or ""), str(r.get("parent") or "")
        ctx = Ctx(name, parent, f(r.get("totalsize")) / _MB, opclass.classify(name, parent))
        by_id = {**by_id, sid: (stype, total, ctxs + (ctx,))}
    return tuple(Session(sid, *by_id[sid]) for sid in order[:limit])


def _sql_cell(info: dict) -> str:
    query = str(info.get("query") or "").strip()
    state = str(info.get("state") or "").strip().lower()
    if not info:
        return _UNMATCHED
    if not query or (state.startswith("idle") and not state.startswith("idle in transaction")):
        return _IDLE
    sql_id = str(info.get("unique_sql_id") or "").strip()
    head = "unique_sql_id %s：" % sql_id if sql_id and sql_id != "0" else ""
    if state.startswith("idle in transaction"):
        head = "（事务中空闲，最后一条）" + head
    return head + trunc(query, 80)


def _who(s: Session, info: dict) -> str:
    user, app = str(info.get("usename") or ""), str(info.get("application_name") or "")
    if user or app:
        return "%s@%s" % (user or "?", app or "?")
    return s.sesstype or "?"


def _kind_cell(kind) -> str:
    if kind is None:
        return "—（没有在跑的排序 / 哈希这类算子）"
    name, mb, ctxs = kind
    return "%s %s（%s）" % (name, human_mb(mb), "、".join(dict.fromkeys(ctxs)))


def _row(s: Session, info: dict) -> list:
    other = s.top_other()
    return [s.sessid, info.get("pid") or "—", _who(s, info), str(info.get("state") or ""), sessrun.running_cell(info),
            _sql_cell(info), human_mb(s.total_mb),
            _kind_cell(s.top_operator()), "—" if other is None else "%s %s" % (other[0], human_mb(other[1]))]


def _finding(s: Session, info: dict, th: Thresholds):
    op = s.top_operator()
    if op is None or op[1] < th.session_hog_mb:
        return None
    ids = sessrun.ids_text(info)
    step = sessrun.next_step(info)
    return Finding(
        DIM_OPERATOR, "MEM_SESSION_OPERATOR", Severity.WARN, "会话的算子内存", human_mb(op[1]),
        ">=%s" % human_mb(th.session_hog_mb),
        "会话 %s（%s%s）正在执行 %s%s，内存主要在%s（%s，%s）→ 大内存来自%s%s" % (
            s.sessid, ids + "，" if ids else "", _who(s, info), _sql_cell(info), sessrun.run_clause(info),
            op[0], "、".join(dict.fromkeys(op[2])), human_mb(op[1]), op[0], "。" + step.rstrip("。") if step else ""))


def headline(sessions: tuple, activity: dict) -> str:
    with_op = [s for s in sessions if s.top_operator() is not None]
    if not with_op:
        kinds: dict = {}
        for s in sessions:
            other = s.top_other()
            if other is not None:
                kinds = {**kinds, other[0]: kinds.get(other[0], 0.0) + other[1]}
        main = max(kinds.items(), key=lambda kv: kv[1]) if kinds else ("?", 0.0)
        return ("内存最高的 %d 个会话里没有在跑的排序 / 哈希这类算子，主要是%s（合计 %s）—— 不是某条 SQL 的算子在占内存"
                % (len(sessions), main[0], human_mb(main[1])))
    s = max(with_op, key=lambda x: x.top_operator()[1])
    op, info = s.top_operator(), activity_of(s.sessid, activity)
    return ("算子内存最大的是会话 %s（%s）的%s %s（%s），它正在执行 %s"
            % (s.sessid, _who(s, info), op[0], human_mb(op[1]), "、".join(dict.fromkeys(op[2])), _sql_cell(info)))


def collect(runner, cat, th: Thresholds, activity: dict) -> DimResult:
    """L5 的此刻来源。取不到时返回 degraded(原因),由 oplayer 决定换下一条路。"""
    vi = cat.get("session_ctx")
    if not vi.available:
        return degraded(DIM_OPERATOR, "按会话拆内存上下文取不到（%s）" % vi.reason)
    try:
        rows = runner.run(SCRIPT, {"per_session": PER_SESSION, "limit": SESSIONS * PER_SESSION})
    except access.QueryError as exc:
        return degraded(DIM_OPERATOR, "按会话拆内存上下文没取到（%s）" % summarize_err(exc).split("\n")[0].rstrip("。"))
    sessions = group_sessions(rows or [])
    if not sessions:
        return degraded(DIM_OPERATOR, "按会话拆内存上下文没有返回数据")
    infos = [activity_of(s.sessid, activity) for s in sessions]
    hits = (_finding(s, i, th) for s, i in zip(sessions, infos))
    return DimResult(
        dimension=DIM_OPERATOR, available=True, source=SOURCE % vi.name,
        headers=["会话", "pid", "用户@应用", "状态", "已运行", "正在执行的 SQL", "会话内存", "算子内存（依据的上下文）",
                 "其余内存主要是"],
        rows=[_row(s, i) for s, i in zip(sessions, infos)],
        findings=[h for h in hits if h is not None],
        headline=headline(sessions, activity), note=NOTE % (SESSIONS, PER_SESSION))
