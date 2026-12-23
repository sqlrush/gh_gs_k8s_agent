"""histrender —— 时段锁回溯(histchain.py)的输出:Markdown、JSON 的 asp 段、一句话结论。

2026-12-01 v1.5.5 从 aspchain.py 拆出来(那份同时读内存样本,已删)。与前身的差别只在「覆盖范围」:
只读落表的 gs_asp,时段碰到「最近还没落表」那段时写明是哪一段,并在末尾附限制说明(common/limits.py 的
asp_recent_gap);不再提内存视图里有多少样本。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import List

from common import histchain as hc
from common import histpattern as hp
from common import limits
from common.reentry_guard import stop_text
from common.finding import Finding

CHAINS_SHOWN = 10              # 阻塞链一节列出的条数
PATH_EDGE = 2                  # 链很长时两头各留几个会话,中间折叠成「…(中间 N 个)…」


def _sql_label(sql_id: str, query: str, n: int = 80) -> str:
    q = query[:n] + ("…" if len(query) > n else "")
    return ("`%s` %s" % (sql_id, q)).strip() if sql_id else q


def gap_text(rep: hc.HistReport) -> str:
    """时段里看不到的段,逐段一句(依据与一句话结论共用)。"""
    memory = hc.memory_gap(rep.status)
    out = []
    for g in rep.gaps:
        if g.kind == "recent" and memory:
            out.append("**时段里 %s – %s 这一段没有落表样本，无法回看阻塞**"
                       "（%s；原因与替代办法见限制说明）。" % (g.begin, g.end, hc.flush_text(rep.status)))
        elif g.kind == "recent":
            out.append("**时段里 %s – %s 这一段 gs_asp 里没有样本，看不到**。" % (g.begin, g.end))
        else:
            out.append("**时段里 %s – %s 这一段早于落表样本里最早的一个，看不到**（过了保留期已清理，或当时还没有样本落表）。"
                       % (g.begin, g.end))
    return "".join(out)


def basis_note(rep: hc.HistReport) -> str:
    st = rep.status
    if st is None:
        return ""
    if st.samples is None:
        return "本次未取得时段内的落表样本数。"
    cut = ("阻塞对超过 %d 对，只取了采到次数最多的 %d 对，链可能不全。" % (hc.FETCH_LIMIT, hc.FETCH_LIMIT)
           if rep.truncated else "")
    step = "本次缺少完整采样间隔，无法估算等待时长。"
    if st.step_s is not None:
        step = ("每 %g 秒一个样本（asp_sample_interval=%s × asp_flush_rate=%s）。等待时长 = 采到次数 × %g 秒，"
                "是估算；短于 %g 秒的等待可能采不到。"
                % (st.step_s, st.sample_interval, st.flush_rate, st.step_s, st.step_s))
        if rep.mutual or any(_caveat(rep, p) for p in rep.pairs):
            step += ("同一对两个方向都采到（轮流互等）、等待方反复重试或断续出现时，这个乘积不是一次连续等待，"
                     "判定与明细里已逐条标出。")
    return cut + gap_text(rep) + ("来源：活跃会话采样落表的 gs_asp，时段内 %d 个样本；%s。%s"
                                  % (st.samples, hc.coverage_text(st), step))


def limits_text(rep: hc.HistReport) -> str:
    """碰到「最近还没落表」那段时的「## 限制说明」;没碰到是空串。"""
    return limits.section(hc.limit_items(rep))


def render_markdown(rep: hc.HistReport, findings: List[Finding], conn: str, limit: int = 20) -> str:
    out = "# 时段锁回溯 — %s\n\n时段：%s – %s（数据库所在时区）\n\n" % (conn, rep.begin, rep.end)
    if rep.unavailable:
        return out + "> **回看不了：**%s。\n" % rep.unavailable + limits_text(rep)
    out += "> %s\n\n" % basis_note(rep)
    if not rep.pairs:
        part = "有落表样本覆盖的那部分" if rep.gaps else ""
        return out + ("**时段内%s没有采到锁等待**（%d 个样本里没有一个在等锁）。短于采样间隔的等待可能采不到。\n"
                      % (part, rep.status.samples)) + limits_text(rep)
    out += "## 判定\n\n| 严重度 | 指标 | 值 | 阈值 | 证据 |\n|---|---|---|---|---|\n"
    for f in findings:
        out += "| %s | %s | %s | %s | %s |\n" % (f.severity.label(), f.metric, f.value, f.threshold, f.evidence)
    out += "\n" + render_roots(rep) + render_mutual(rep) + render_chains(rep) + render_pairs(rep, limit)
    out += ("## 说明\n\n- 这是事后回看，**不生成 kill 语句**：当时的会话可能已结束，会话号也可能被复用。"
            "现在还堵着的话，先跑此刻的锁等待分析（不带 --from/--to）再处置。\n"
            "- `transactionid` 样本说明等待方在等对方事务结束。要定位到表、键或某一行，须另有同期的对象记录。"
            "`tuple` 是排队等同一行。\n")
    return out + limits_text(rep) + "\n"


def path_text(path) -> str:
    """链上的会话;很长时(等待者轮换排队)两头各留 PATH_EDGE 个,中间折叠。"""
    ids = [str(x) for x in path]
    if len(ids) <= 2 * PATH_EDGE + 1:
        return " → ".join(ids)
    return " → ".join(ids[:PATH_EDGE] + ["…（中间 %d 个会话）…" % (len(ids) - 2 * PATH_EDGE)] + ids[-PATH_EDGE:])


def render_chains(rep: hc.HistReport) -> str:
    out = "## 阻塞链（等待者 → … → 根）\n\n"
    if not rep.chains:
        return out + ("没有走到根的链：阻塞对首尾相接成环（等待者轮换排队，或会话之间互等），"
                      "找不到不再等任何人的会话。逐对见下面的阻塞对明细。\n\n")
    real = set(rep.roots)
    ordered = sorted(rep.chains, key=lambda c: c.path[-1] not in real)      # 走到真根的链排前面
    for i, c in enumerate(ordered[:CHAINS_SHOWN], 1):
        root = rep.session(c.path[-1])
        waiter = rep.session(c.path[0])
        tag = "（根，%s）" % root.state if root and root.state else "（根，%s）" % hc.NOT_SAMPLED
        if c.path[-1] not in real:
            tag = "（走到头，但它最后一次采到时自己也在等锁；它在等谁的阻塞对被截断了，不是根）"
        duration = _chain_duration(rep, c)
        out += ("%d. %s → **%d%s** — 链头等 %s%s，%s（%s – %s）；链头语句 %s\n"
                % (i, path_text(c.path[:-1]), c.path[-1], tag, c.lock,
                   "（%s）" % c.lock_object if c.lock_object else "", duration, c.first[11:], c.last[11:],
                   _sql_label(c.sql_id, c.query) or "（采样里没记语句）"))
        if waiter and waiter.app:
            out += "   等待应用：%s（会话 %d）\n" % (waiter.app, waiter.sessionid)
    heads = hc.chain_heads(rep.pairs)
    if len(rep.chains) >= hc.MAX_CHAINS and heads > len(rep.chains):
        # 链条数被上限截断(v1.6.1):没列出的链不一定更短,不说「较短」;挡住会话数不受这个上限影响
        out += ("\n…阻塞链只连了前 %d 条（链条数上限 %d，链头共 %d 个会话），这里列了前 %d 条，另有 %d 条链未列出；"
                "根阻塞者的挡住会话数按全部 %d 对阻塞关系算，逐对见下面的阻塞对明细。\n"
                % (len(rep.chains), hc.MAX_CHAINS, heads, CHAINS_SHOWN, len(rep.chains) - CHAINS_SHOWN, len(rep.pairs)))
    elif len(rep.chains) > CHAINS_SHOWN:
        out += "\n…另有 %d 条较短的链，见下面的阻塞对明细。\n" % (len(rep.chains) - CHAINS_SHOWN)
    return out + "\n"


def _chain_duration(rep: hc.HistReport, c: hc.Chain) -> str:
    if c.wait_s is None:
        return "等待时长未测得"
    head = next((p for p in rep.pairs if p.waiter == c.path[0] and p.holder == c.path[1] and p.first == c.first), None)
    kind = _caveat(rep, head) if head else ""
    if kind == "retry":
        return "阻塞持续约 %.0f 秒（链头会话反复重试，单次请求更短）" % c.wait_s
    if kind == "intermittent":
        return "断续累计约 %.0f 秒" % c.wait_s
    return "约 %.0f 秒" % c.wait_s


def render_roots(rep: hc.HistReport) -> str:
    blocked = rep.blocked()
    out = ("## 根阻塞者\n\n| 会话 | 时段内最后状态 | 应用 | 客户端 | 事务开始 | 最后语句 | 挡住会话数 |\n"
           "|---|---|---|---|---|---|---|\n")
    for r in rep.roots:
        s = rep.session(r) or hc.Session(r, "", "", "", "", "", "", "", 0)
        out += "| %d | %s | %s | %s | %s | %s | %d |\n" % (
            r, s.state or hc.NOT_SAMPLED, s.app, s.client, s.xact_start,
            _sql_label(s.sql_id, s.query, 60) or "（无）", blocked.get(r, 0))
    if not rep.roots:
        out += "| （没有不再等任何人的根，见下面的轮流互等或阻塞对明细） |  |  |  |  |  |  |\n"
    if rep.waiting_roots:
        out += ("\n另有 %d 个会话在阻塞对里走到了头，但它们最后一次采到时自己也在等锁（阻塞对取满了上限，它们在等谁的那几对"
                "被截掉了），不是根，没列进上表：%s。\n" % (len(rep.waiting_roots), _ids(rep.waiting_roots)))
    return out + "\n"


def _ids(ids, n: int = 5) -> str:
    shown = "、".join(str(x) for x in ids[:n])
    return shown + ("等 %d 个" % len(ids) if len(ids) > n else "")


def render_pairs(rep: hc.HistReport, limit: int = 20) -> str:
    step = rep.status.step_s
    out = ("## 阻塞对明细\n\n| 等待会话 | 被谁挡 | 等待事件 | 请求的锁 | 锁对象 | 约等了 | 采到次数 | 首次 – 末次 | 等待语句 |\n"
           "|---|---|---|---|---|---|---|---|---|\n")
    keys = rep.mutual_keys
    for p in rep.pairs[:max(1, limit)]:
        duration = _duration_cell(rep, p, keys) if step is not None else "未测得"
        out += "| %d | %d | %s | %s | %s | %s | %d | %s – %s | %s |\n" % (
            p.waiter, p.holder, p.event, p.mode, p.lock_object or "—", duration, p.samples,
            p.first[11:], p.last[11:], _sql_label(p.sql_id, p.query, 60) or "—")
    if len(rep.pairs) > limit:
        out += "\n…共 %d 对，按采到次数列了前 %d 对（--limit 调整）。\n" % (len(rep.pairs), limit)
    return out + "\n"


def _caveat(rep: hc.HistReport, p: hc.Pair) -> str:
    """这一对的「采到次数 × 间隔」不是一次连续等待的原因:互等 / 重试 / 断续;都不是返回空串。"""
    if hp.is_mutual(p, rep.mutual_keys):
        return "mutual"
    step = rep.status.step_s if rep.status else None
    if hp.retry_start(p, rep.session(p.waiter)):
        return "retry"
    return "intermittent" if hp.intermittent(p, step) else ""


def _duration_cell(rep: hc.HistReport, p: hc.Pair, keys) -> str:
    total = hc.est_seconds(p, rep.status.step_s)
    if hp.is_mutual(p, keys):
        return "%.0fs（轮流互等，非连续）" % total
    kind = _caveat(rep, p)
    if kind == "retry":
        last = hp.last_request_s(p, rep.status.step_s, rep.session(p.waiter))
        return "持续 %.0fs（重试，单次≤%.0fs）" % (total, last)
    if kind == "intermittent":
        return "断续累计 %.0fs" % total
    return "%.0fs" % total


def render_mutual(rep: hc.HistReport) -> str:
    """轮流互等的会话对:两个方向都采到、时间交错。不连链、不当根(见 histpattern)。"""
    groups = rep.mutual
    if not groups:
        return ""
    out = ("## 轮流互等（两个方向都采到，没有固定的根）\n\n"
           "| 会话 A | 会话 B | A 等 B 采到 | B 等 A 采到 | 首次 – 末次 | 两边语句 |\n|---|---|---|---|---|---|\n")
    same = []
    for a, b, n_ab, n_ba, first, last in groups:
        stmt = hp.same_statement(rep.pairs, a, b)
        if stmt:
            same.append("%d ⇄ %d" % (a, b))
        out += "| %d | %d | %d 次 | %d 次 | %s – %s | %s |\n" % (
            a, b, n_ab, n_ba, first[11:], last[11:], ("同一条：" + _sql_label("", stmt, 60)) if stmt else "不同")
    out += ("\n两边交替持锁、彼此短暂等待：按采到次数算出的不是一次连续等待，单次等多久这份采样测不出；"
            "也不是数据库会报错的死锁。不要按「找根会话、结束它」处理。\n")
    if same:
        out += ("\n两边是同一条语句的（会话 %s）：多半是同一个作业被重复拉起了两份、按批轮流拿同一批行。%s\n"
                % ("、".join(same), stop_text(hc.dup_who_hist(same))))
    return out + "\n"


def summary(rep: hc.HistReport) -> str:
    """JSON 的 summary:一句话结论(与此刻模式同一个字段,2026-12-01 v1.5.5 N9)。"""
    span = "%s – %s" % (rep.begin[5:16], rep.end[5:16])
    if rep.unavailable:
        return "%s：%s。" % (span, rep.unavailable)
    g = hc.recent_gap(rep)
    tail = "；其中 %s 这一段没有落表样本" % hc.gap_label(g) if g else ""
    if not rep.pairs:
        return "%s 落表的活跃会话采样里没有采到锁等待（%d 个样本）%s。" % (span, rep.status.samples, tail)
    blocked = rep.blocked()
    root = max(rep.roots, key=lambda r: blocked.get(r, 0)) if rep.roots else None
    head = "%s 活跃会话采样（gs_asp）回看：%d 条阻塞链、%d 个会话被挡" % (span, len(rep.chains), len({p.waiter for p in rep.pairs}))
    plain = hc.chain_pairs(rep.pairs)
    if plain:
        top = max(plain, key=lambda p: (p.samples, p.first))
        longest, _value, _extra = hc.wait_value(rep, top)
        kind = _caveat(rep, top)
        if longest is not None:
            head += {"retry": "，阻塞持续约 %.0f 秒（等待方反复重试，单次请求更短）",
                     "intermittent": "，断续累计约 %.0f 秒"}.get(kind, "，最长约 %.0f 秒") % longest
    head += ("，最大的根是会话 %d" % root if root is not None else "")
    head += "".join("；会话 %d 与 %d 轮流互等（不是一次长阻塞）" % (a, b) for a, b, *_ in rep.mutual[:3])
    return head + tail + "。"


def to_dict(rep: hc.HistReport) -> dict:
    """--format json 的 asp 段(health 的时段体检靠它画「锁与阻塞链」)。

    键与 v1.5.4 的 asp 段一致,另加 available / gaps;sources 只有落表这一侧(不再读内存样本)。"""
    st = rep.status
    blocked = rep.blocked()
    roots = []
    for r in rep.roots:
        s = rep.session(r)
        roots.append({"sessionid": r, "state": s.state if s else hc.NOT_SAMPLED, "app": s.app if s else "",
                      "client": s.client if s else "", "xact_start": s.xact_start if s else "",
                      "sql_id": s.sql_id if s else "", "query": s.query if s else "",
                      "blocked": blocked.get(r, 0)})
    return {"available": not rep.unavailable, "begin": rep.begin, "end": rep.end, "unavailable": rep.unavailable,
            "basis": basis_note(rep),
            "step_s": st.step_s if st else None, "samples": st.samples if st else None,
            "sources": ({"table": st.samples, "table_first": st.table_first, "table_last": st.table_last}
                        if st else {}),
            "gaps": [dict(g.__dict__) for g in rep.gaps],
            "truncated": rep.truncated,
            "chains": [dict(c.__dict__, path=list(c.path), waiter_app=w.app if (w := rep.session(c.path[0])) else "")
                       for c in rep.chains],
            "roots": roots,
            "mutual": [{"a": a, "b": b, "a_waits_b": n_ab, "b_waits_a": n_ba, "first": f, "last": l}
                       for a, b, n_ab, n_ba, f, l in rep.mutual],
            "pairs": [dict(p.__dict__, wait_s=hc.est_seconds(p, st.step_s) if st else None,
                           pattern=_caveat(rep, p) if st else "",
                           retry_from=hp.retry_start(p, rep.session(p.waiter))) for p in rep.pairs]}
