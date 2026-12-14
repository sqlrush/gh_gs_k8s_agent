"""实时锁采样的处置说明。工具只读，先由应用负责人核对根事务。

已知状态可生成一条内部后备语句，用于核对函数名和标识。报告只给人工处置的条件。
状态未知时只复核，不选择后备函数。

两个函数都用两参数、会话感知的版本 —— pg_cancel_session(pid, sessionid) /
pg_terminate_session(pid, sessionid)，不是单参数的 pg_cancel_backend(pid) /
pg_terminate_backend(pid)。原因不是「两参数版本更精确」这么简单，而是它有
一个单参数版本没有的性质：

    **两参数版本失败是关闭的（fail closed）**：pid 和 sessionid 必须同时对上
    同一个会话，函数才会动手；对不上就返回 false，什么也不做。单参数版本
    只认 pid——而 openGauss 开着线程池（本环境 enable_thread_pool=on）时，
    pid 是线程号，会被系统复用给别的会话（pairs.yaml 的表头注释已经测出这
    一点）。诊断报告生成到人工执行之间有时间差，这段时间里 pid 完全可能已
    经被复用：单参数版本这时候会伤及无辜——把别人的会话/语句杀掉，而自己
    毫无察觉；两参数版本这时候只会返回 false，什么都不发生。

实测记录：

  Step 1（查 pg_proc.pronargs，openGauss 5.0.3 / openGauss-lite 5.0.3）：
    pg_cancel_backend(pid)                pronargs=1
    pg_terminate_backend(pid)             pronargs=1
    pg_terminate_session(pid, sessionid)  pronargs=2
    （后来在 pg_proc 里另外发现 pg_cancel_session(pid, sessionid) 同样存在，
    pronargs=2，但两者都未见于 openGauss 官方文档的 server-signal-functions
    页面下的 pg_cancel_session 条目——文档只记录了 pg_terminate_session
    (pid int64, sessionid int64) 这一个双参数函数。）

  自建 scratch 会话（本进程自己开的 pg_sleep 会话，非任何已存在的业务会话）
  做的参数顺序实测：
    pg_cancel_session(pid, sessionid)     -> True，sleep 立即被中断
    pg_cancel_session(sessionid, pid)     -> False，sleep 照常跑满全程
    pg_terminate_session(pid, sessionid)  -> True，连接立即被断开
    pg_terminate_session(sessionid, pid)  -> False，sleep 照常跑满全程

  确认了：(1) 参数顺序是 (pid, sessionid)，与官方文档给 pg_terminate_session
  标注的顺序一致；(2) 两个函数在顺序颠倒时都精确地「什么也不做」，即上面
  说的 fail-closed 性质，不是猜测。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass

from common import lockholder
from common.grmp.values import as_int, is_null

DBA_FALLBACK = ("只有应用侧无法处理、复核同一阻塞仍在持续、已评估回滚影响并取得针对该会话的明确授权后，"
                "DBA 才可人工")


@dataclass(frozen=True)
class KillStatement:
    sql: str
    target_sessionid: int
    target_pid: int
    function: str
    why: str
    impact: str


def kill_for(holder: dict) -> KillStatement:
    """为 pairs 采得的根会话给出核对事项及可适用的内部后备函数。"""
    state = str(holder.get("holder_state") or "").strip().lower()
    pid = as_int(holder.get("holder_pid"))
    sid = as_int(holder.get("holder_sessionid"))

    kind = lockholder.autovacuum_kind(holder.get("holder_app"), holder.get("holder_query"))
    if kind == lockholder.WRAPAROUND:
        fn = ""                           # 防回卷清理不给取消 / 断开的后备做法(见 common/lockholder.py)
        why = lockholder.WRAPAROUND_ADVICE
    elif kind == lockholder.AUTOVACUUM:
        fn = "pg_cancel_session"
        why = lockholder.AUTOVACUUM_ADVICE
    elif state == "active":
        fn = "pg_cancel_session"
        why = "持锁方正在执行语句。先请应用负责人核对事务归属、进度和业务影响。语句结束后，能安全提交或回滚时由原连接处理。"
    elif state == "idle in transaction":
        fn = "pg_terminate_session"
        why = "持锁方处于 idle in transaction，当前没有语句可取消。先请应用负责人核对事务归属和业务结果，由原连接决定能否安全提交或回滚。"
    elif state == "idle in transaction (aborted)":
        fn = "pg_terminate_session"
        why = "持锁方处于 idle in transaction (aborted)。先请应用负责人核对事务归属，由原连接回滚已失败的事务。"
    else:
        fn = ""
        why = "持锁方状态%s。请应用负责人先核实当前状态、事务归属及同一阻塞关系，再决定如何处理。" % (f"为 {state}" if state else "未取得")

    sql = "SELECT %s(%d, %d);" % (fn, pid, sid) if fn else ""
    xact_age = holder.get("holder_xact_age_s")
    # 协议的 NULL 可为空字符串，数值 0 则表示刚开始。
    xact_age_display = "?" if is_null(xact_age) else xact_age
    impact = (
        "会话 %s（pid %s）/ 用户 %s / 应用 %s / 事务已持续 %s 秒；"
        "最后可见语句：%s"
        % (sid, pid,
           holder.get("holder_user") or "?",
           holder.get("holder_app") or "?",
           xact_age_display,
           (holder.get("holder_query") or "").strip() or "(取不到)")
    )
    return KillStatement(
        sql=sql,
        target_sessionid=sid, target_pid=pid, function=fn,
        why=why, impact=impact,
    )


# 函数与 SQL 保留在原内部接口，报告只给有条件的人工备选做法。
ACTIONS = {"pg_cancel_session": "取消该会话正在执行的语句", "pg_terminate_session": "断开该会话"}


WAITERS_SHOWN = 5   # 列会话号时最多列几个,其余只给个数(等待者上百时整行会有几 KB,没有信息量)


def ids_text(ids, n: int = WAITERS_SHOWN) -> str:
    """'a、b、c' 或 'a、b、c、d、e 等 N 个'。"""
    ids = list(ids)
    shown = "、".join(str(x) for x in ids[:n])
    return shown + ("等 %d 个" % len(ids) if len(ids) > n else "")


def render_kills(kills: list) -> str:
    """先呈现根事务的归属和应用处置，再给已知状态对应的人工后备条件。"""
    if not kills:
        return "## 快速恢复操作\n\n无 —— 当前没有需要处理的根阻塞会话。\n"
    out = ["## 快速恢复操作\n", "> 本工具只读，不得执行数据库侧操作。报告不写语句。\n"]
    for k in kills:
        out.append("- 根会话 pid %d、sessionid %d（两个号要同时对上，线程池可复用 pid）。" % (k.target_pid, k.target_sessionid))
        out.append("  - " + k.impact)
        out.append("  - " + k.why)
        if k.function:
            out.append("  - " + DBA_FALLBACK + ACTIONS[k.function] + "。处理后复查事务状态和阻塞链。")
    return "\n".join(out) + "\n"


def render_roots(kills, failures, waiters, roots, buckets) -> str:
    """并列实际的根、依赖关系和未核实项，不以已有一条完整链掩盖另一条的缺口。"""
    return (_root_recovery(kills, failures, waiters) + _unconfirmed_recovery(roots, buckets)
            + _dependent_recovery(roots, buckets))


def _root_recovery(kills, kill_failures, waiters_by_holder) -> str:
    if kills:
        section = render_kills(kills)
        notes = []
        for k in kills:
            waiters = waiters_by_holder.get(k.target_sessionid, [])
            if waiters:
                notes.append(
                    "> 采样时会话 %s 直接挡住的等待会话为 %s。根事务结束后，复查这些等待边及其他持有者。"
                    % (k.target_sessionid, ids_text(waiters)))
        if notes:
            section += "\n" + "\n".join(notes)
    else:
        section = ("## 快速恢复操作\n\n"
                   "> **未生成任何 恢复操作**——原因见下，不代表当前"
                   "无需处理：\n")

    if kill_failures:
        lines = []
        for p, reason in kill_failures:
            h = as_int(p.get("holder_sessionid"))
            waiters = waiters_by_holder.get(h) or [p.get("waiter_sessionid")]
            lines.append("> - 会话 %s（挡住 %s）：%s"
                         % (h, "、".join(str(w) for w in waiters), reason))
        # 块之间空一行：markdown 里连续的 `>` 行会并成同一段，"已覆盖"
        # 与"没被覆盖"两段挤在一起时，读的人很容易只看见前一句。
        section += "\n\n" + (
            "> **%d 个根 holder 的 恢复操作未能生成**（pid/sessionid "
            "缺失或不是合法数字，为避免编造数据已跳过，请人工核对该会话）：\n"
            % len(kill_failures) + "\n".join(lines))

    return section


def _unconfirmed_recovery(roots: dict, buckets: dict) -> str:
    section = ""
    coblocker = buckets["coblocker"]
    if coblocker:
        lines = []
        for p in coblocker:
            w = p.get("waiter_sessionid")
            h = p.get("holder_sessionid")
            r = roots[as_int(w)]
            lines.append(
                "> - 会话 %s ← %s（阻塞链数据只说会话 %s 在等会话 %s，"
                "没有任何一条边说会话 %s 也在等会话 %s）" % (w, h, w, r, h, r))
        # 块之间空一行：markdown 里连续的 `>` 行会并成同一段，"已覆盖"
        # 与"没被覆盖"两段挤在一起时，读的人很容易只看见前一句。
        section += "\n\n" + (
            "> **%d 对阻塞关系没有被上面任何一条恢复操作覆盖 —— 这些持有者是"
            "单独观测到的阻塞者，请逐一核实**：`lockwait.pairs`（`pg_locks`）"
            "显示它们与等待者的锁模式确实互斥，等待者必须等它们释放；但"
            "`lockwait.chain`（`pg_thread_wait_status`）里没有任何数据表明"
            "它们自己在等对应的根会话 —— 那张视图每个等待者只记**一个**"
            "阻塞者，而同一个等待者在 `pg_locks` 里可以被好几个会话同时"
            "挡着（一条 DDL 等 AccessExclusive、被好几个 AccessShare 读者"
            "一起挡住是最平常的现场），链路数据里只会留下其中一个。**所以"
            "不能说处理掉根会话就顺带解决了它们**；也不给它们凭猜测生成 "
            "恢复操作（它们自己可能同样在等别人，处理了也不解堵）。请逐条确认"
            "这个会话在等谁、要不要单独处理：\n" % len(coblocker)
            + "\n".join(lines))

    data_gap = buckets["data_gap"]
    if data_gap:
        # 块之间空一行：markdown 里连续的 `>` 行会并成同一段，"已覆盖"
        # 与"没被覆盖"两段挤在一起时，读的人很容易只看见前一句。
        section += "\n\n" + (
            "> **%d 对阻塞关系因阻塞链数据缺失，未能确认根 holder，"
            "未生成对应 恢复操作**（`lockwait.pairs` 与 `lockwait.chain` "
            "是两条独立查询，覆盖面可能不一致；不能因为 chain 没提到就"
            "当作「不是根」处理，也不能猜它是根去给出恢复操作）：\n"
            % len(data_gap)
            + "\n".join(
                "> - 会话 %s ← %s（%s %s）"
                % (p.get("waiter_sessionid"), p.get("holder_sessionid"),
                   p.get("locktype"), p.get("lock_object") or "")
                for p in data_gap))

    return section


def _dependent_recovery(roots: dict, buckets: dict) -> str:
    section = ""
    intermediate = buckets["intermediate"]
    if intermediate:
        lines = []
        for p in intermediate:
            w = p.get("waiter_sessionid")
            h = p.get("holder_sessionid")
            r = roots[as_int(w)]
            lines.append(
                "> - 会话 %s ← %s：阻塞链数据可确认会话 %s 自己也在（传递地）"
                "等会话 %s。根事务结束后复查这条等待边。" % (w, h, h, r))
        # 块之间空一行：markdown 里连续的 `>` 行会并成同一段，"已覆盖"
        # 与"没被覆盖"两段挤在一起时，读的人很容易只看见前一句。
        section += "\n\n" + (
            "> %d 对涉及阻塞链的中间节点。先核对所依赖的根事务，再按本次采样复查：\n" % len(intermediate)
            + "\n".join(lines))

    orphan_root = buckets["orphan_root"]
    if orphan_root:
        # 块之间空一行：markdown 里连续的 `>` 行会并成同一段，"已覆盖"
        # 与"没被覆盖"两段挤在一起时，读的人很容易只看见前一句。
        section += "\n\n" + (
            "> **%d 对阻塞关系的根会话已被阻塞链数据确认，但该根未出现在"
            "「阻塞明细」的持有者列里**（它可能持有的是链条上游、不在"
            "本次 pairs 明细范围内的另一把锁），没有材料生成 恢复操作，"
            "需人工进一步排查：\n" % len(orphan_root)
            + "\n".join(
                "> - 会话 %s ← %s（根是会话 %s，未出现在明细持有者列里）"
                % (p.get("waiter_sessionid"), p.get("holder_sessionid"),
                   roots[as_int(p.get("waiter_sessionid"))])
                for p in orphan_root))

    return section
