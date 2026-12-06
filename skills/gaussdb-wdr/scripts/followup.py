"""下一步要查什么 —— 给**模型**执行的计划，不进用户看的报告。

**为什么不能写进报告（上一版就是这么错的）。** 本 skill 的硬性要求是「最终报告 =
`wdr.py render` 的原样输出，逐字呈现给用户」。把 `python3 $GSDB_SKILLS_DIR/gaussdb-explain/scripts/explain.py
--sql-id 4198238080` 写进报告，等于把一行 shell 命令贴进聊天窗口让用户自己去跑 ——
用户要的是执行计划本身，不是取执行计划的命令。而且报告既然是「最终输出」，
模型渲染完就收工了，那几条命令**一条都不会被执行**：两头落空。

所以这份计划走**标准错误**（和大盘链接同一个出口），并且在 `collect` 阶段就给出 ——
那时模型还没写 `interp.json`，正好拿着它去跑，把结果并进根因与建议，
最后由 render 把**结论**铺进报告。报告里留下的是「执行计划长这样、所以慢在这里」，
不是「你去跑这条命令」。

**只反映当前的检查不能套在历史窗口上。** 阻塞链、死元组、正在执行的 SQL 都是「此刻」的；
拿它们去解释两小时前那个窗口，会得出一个与当时无关的结论 —— 那比老实说「查不到」更糟，
因为它看起来是有根据的。所以窗口结束超过 `STALE_AFTER_S` 就不发这类命令，
改成一句话说明为什么不发。算不出新鲜度时**也不发**（宁可少给一条，不要给一条可能误导的）。

**等待事件那条必须带上本次的快照号。** 上一版发的是裸 `waitevent.py` —— 它默认取
最近几个快照，跑出来是「现在」的等待构成，而报告正在分析的是另一段时间。
命令对了、窗口错了，输出看着完全正常，这种错最难发现。
"""
from __future__ import annotations

import datetime as _dt
import json
import shlex
from typing import Dict, List, NamedTuple, Optional, Tuple

# 窗口结束多久之后，「只反映当前」的检查就不再有参考价值。
# 15 分钟：足够覆盖「刚跑完一次压测马上来分析」，又不至于把半小时前的现场当成当时。
STALE_AFTER_S = 15 * 60

_TS_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M")


class Step(NamedTuple):
    """一条要执行的检查。

    now_only=True 表示它只能反映「此刻」，对历史窗口无效 —— 这类在窗口不新鲜时要撤掉。
    """
    code: str
    why: str
    cmd: str
    now_only: bool


# 发现码 → (为什么要查, 命令模板, 是否只反映当前)。
# 模板占位符：{sql_id} 本条发现指向的语句，{begin}/{end} 本次分析的快照号。
# 命令里**不带** `-c`：沿用本次登录的连接（api 模式要另带 `--session`，由模型按登录时的句柄补）。
_PLAN: Dict[str, Tuple[str, List[str], bool]] = {
    "WDR_TOPSQL_CPU_HEAVY": (
        "这条在真干活（CPU 占主导），要看它的执行计划慢在哪一步",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-explain/scripts/explain.py --sql-id {sql_id}",
         "python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py {sql_id}"],
        False),
    "WDR_TOPSQL_LOW_CPU": (
        "这条在等（CPU 近零），要查谁挡着它；**不要**去调它的执行计划",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py"],
        True),
    # 等待类倾斜是实例级指标,要追到业务(2026-11-05:站在应用 / 运维 DBA 角度)。原先发 waitevent,
    # 它同样只到等待事件、给不出 SQL 与会话,是死胡同:元凶请求在本报告的 Top SQL 里按等待类找。
    # 锁类再回看同一时段谁持锁:`lockwait.py --from/--to`。2026-12-01 v1.5.5:那条原先连 ASP 内存视图一起读
    # (生产禁查,概率触发内存耗尽与主备倒换),现在只读落表的 gs_asp(lockwait.hist_*)—— 最近还没落表的那段看不到,
    # lockwait 会写明是哪一段并附限制说明。**命令必须带本次窗口的时间**:不带窗口跑出来是「现在」,
    # 而报告分析的是另一段时间(第一版的实打实的 bug)。
    "WDR_WAIT_CLASS_SKEW": (
        "等待集中在某一类，这是实例级指标：先在本报告 Top SQL 里按等待类找元凶请求（IO → 物理读冠军；"
        "LOCK → CPU 近零而耗时高的被阻塞语句），锁类再回看这段时间谁持锁"
        "（只读已落表的活跃会话采样，最近还没落表的那段看不到，照脚本的说明写）",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --from '{begin_ts}' --to '{end_ts}'"],
        False),
    "WDR_DBTIME_WAIT_HEAVY": (
        "时间主要花在等待上，不是 CPU 不够：先在本报告 Top SQL 里找 CPU 近零而耗时高的语句（它们在等），"
        "锁类再回看这段时间谁挡着它们（只读已落表的活跃会话采样，最近还没落表的那段看不到，照脚本的说明写）",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --from '{begin_ts}' --to '{end_ts}'"],
        False),
    # **死锁不发 lockwait 当"看死锁对"的手段。** lockwait 是在 Python 里对
    # pg_thread_wait_status 的边做环检测 —— 它只能抓**正在发生**的环,而 og5 的
    # deadlock_timeout 是 1 秒,内核 1 秒内就杀掉牺牲者解开环。等命令跑起来环早没了。
    # 发它只会让模型拿到一份"当前无死锁"然后说不出话。
    # 真正的去处是数据库日志,而本工具读不到(pg_read_file 要 initial account),
    # 所以这一条给的是**要告诉用户去哪看**,不是一条命令 —— 见 render_plan 里的 _MANUAL。
    "WDR_DEADLOCK": (
        "死锁次数是硬数据，但环的明细 WDR 里没有；lockwait 只能抓正在发生的环"
        "（内核 1 秒内就解开），所以这里不发命令 —— 要告诉用户去日志里看",
        [],
        False),
    "WDR_TEMP_SPILL": (
        "临时文件溢出，要定位落盘的语句：先改 SQL（加过滤、分页、用索引免大排序），确有必要时只对这条 SQL 的会话级调大 work_mem",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py {sql_id}"],
        False),
}

# 发现码 → 不发命令、改看哪里。不发命令也要说出来 —— 不说,区块里这条发现就没了下文。
# 2026-12-01 v1.5.5 曾把锁类两条(WDR_WAIT_CLASS_SKEW / WDR_DBTIME_WAIT_HEAVY)放在这里(当时时段锁回看已移除);
# 同日时段回看改为只读落表的 gs_asp 后,两条回到 _PLAN 发命令。机制留着,眼下没有这类发现码。
_LOOK_INSTEAD: Dict[str, str] = {}

# WDR 根本不覆盖的两件事，**每次都要查**：不查就等于让用户以为已经查全了。
_ALWAYS: List[Tuple[str, str, bool]] = [
    ("WDR 不覆盖膨胀与回收水位（死元组、autovacuum 追不追得上、回收被谁卡住）",
     "python3 $GSDB_SKILLS_DIR/gaussdb-vacuum/scripts/vacuum.py", True),
    ("WDR 只统计**已完成**的执行；一直没跑完的 SQL 在这里一行都没有",
     "python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --include slowsql", True),
]


def staleness_s(end_ts: str, now: Optional[_dt.datetime] = None) -> Optional[float]:
    """窗口结束到现在过了多少秒。解析不出来返回 None（= 不知道，按不新鲜处理）。"""
    text = (end_ts or "").strip()
    if not text:
        return None
    at = None
    for fmt in _TS_FORMATS:
        try:
            at = _dt.datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if at is None:
        return None
    gap = ((now or _dt.datetime.now()) - at).total_seconds()
    # 负数 = 快照时间比本机时间还晚（容器与库的时钟不一致）。当作「刚结束」，
    # 不要返回负数：负数会一路当成「很新鲜」而不被任何阈值拦住。
    return max(0.0, gap)


def _spill_sql_id(headers: List[str], rows: List[list]) -> str:
    """Top SQL 表里落盘最多的那条的 sql_id。

    溢出那条发现来自库级计数器，它本身不知道是哪条语句落的盘；Top SQL 表里有 spill 列，
    取最大的那条，命令里才填得出 sql_id。
    """
    try:
        i_sid = headers.index("sql_id")
        i_spill = next(i for i, h in enumerate(headers) if str(h).startswith("spill"))
    except (ValueError, StopIteration, AttributeError):
        return ""
    best, best_v = "", 0.0
    for r in rows or []:
        try:
            v = float(r[i_spill])
        except (TypeError, ValueError, IndexError):
            continue
        if v > best_v:
            best, best_v = str(r[i_sid]), v
    return best


def plan(findings, window, top_sql_headers=(), top_sql_rows=(),
         fresh: bool = True) -> List[Step]:
    """确定性发现 → 要执行的检查清单（去重，顺序即建议的执行顺序）。

    `fresh=False` 时撤掉所有 now_only 的检查 —— 它们对历史窗口给不出有效结论。
    """
    begin = str(getattr(window, "begin_id", "") or "")
    end = str(getattr(window, "end_id", "") or "")
    begin_ts = str(getattr(window, "begin_ts", "") or "")[:16]       # lockwait 的 --from/--to 到分钟
    end_ts = str(getattr(window, "end_ts", "") or "")[:16]
    spill = _spill_sql_id(list(top_sql_headers or []), list(top_sql_rows or []))

    steps: List[Step] = []
    seen = set()

    def add(code: str, why: str, cmd: str, now_only: bool) -> None:
        if cmd in seen:
            return
        seen.add(cmd)
        steps.append(Step(code=code, why=why, cmd=cmd, now_only=now_only))

    for f in findings or []:
        hit = _PLAN.get(getattr(f, "code", ""))
        if not hit:
            continue
        why, cmds, now_only = hit
        if now_only and not fresh:
            continue
        sid = getattr(f, "sql_id", "") or ""
        if not sid and f.code == "WDR_TEMP_SPILL":
            sid = spill
        for tpl in cmds:
            if "{sql_id}" in tpl and not sid:
                continue    # 填不出 sql_id 的命令不发 —— 带占位符的命令跑不起来
            if ("{begin}" in tpl or "{end}" in tpl) and not (begin and end):
                continue
            if ("{begin_ts}" in tpl or "{end_ts}" in tpl) and not (begin_ts and end_ts):
                continue
            add(f.code, why, tpl.format(sql_id=sid, begin=begin, end=end, begin_ts=begin_ts, end_ts=end_ts), now_only)

    for why, cmd, now_only in _ALWAYS:
        if now_only and not fresh:
            continue
        add("", why, cmd, now_only)
    return steps


# 给模型的交代。不是给用户的 —— 它走标准错误，而用户看到的是 render 的 stdout。
# 2026-12-01 v1.5.5(噪音报告 N7):原来是一句「下一步（给你执行，不要把命令贴给用户）：…」混在输出里,
# 人直接看很怪。统一成一个有标题的区块,放在输出最后(wdr.py 先冲掉 stdout 再打它);标题全技能同一个写法,
# 提示词按标题引用(wdr SKILL.md 第 6.5 步)。
BLOCK_TITLE = "## 给智能体的下一步（不转述给用户）"
# 2026-12-01 v1.5.5:判断不再写成文件(生产容器禁止),叫「判断(interp)」,由 render 从标准输入读
_HEAD = ("逐条跑完，把结论并进判断(interp)的根因与建议；跑不动的在报告里说明原因。"
         "命令沿用本次登录的连接，api 模式记得带 --session。")

_STALE_NOTE = ("窗口结束已过 %d 分钟，只反映「此刻」的检查（阻塞链、膨胀、正在执行的 SQL）"
               "已不再对应这个窗口，本次不发；报告里说明这几项要现场复测才看得到，"
               "不拿现在的现场去解释当时的窗口。")

_UNKNOWN_NOTE = ("算不出窗口距今多久（快照时间取不到），只反映「此刻」的检查本次不发 ——"
                 "宁可少一条，也不要拿可能无关的现场去解释这个窗口。")

# 本工具做不到、要请用户在库外做的事(_MANUAL)单列一小节:整个区块不转述,唯独这几条要用你自己的话告诉用户
_MANUAL_HEAD = "要请用户做的（这几条用你自己的话告诉用户）："
# 不发命令、改看本报告别处的(_LOOK_INSTEAD)
_LOOK_HEAD = "不发命令，改看本报告与日志的："


# 本工具做不到、但要**明确告诉用户去哪看**的事。按发现码挂。
# 给不出命令时给精确的去处,比给一个看起来有根据的猜测有用得多。
_MANUAL = {
    "WDR_DEADLOCK": (
        "死锁的完整明细（环上几个会话、各自持有/等待什么锁、完整语句、谁被选为牺牲者）"
        "只在**数据库日志**里。本工具读不到日志文件（需 initial account 权限）——"
        "告诉用户：到 `$PGDATA/pg_log/` 下找本窗口时间段的日志，"
        "`grep -A 12 'deadlock detected'`，紧随其后的 DETAIL 段就是完整的环，**把结果贴回对话里**。"
        "贴过来之后交给 `python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --deadlock-log -`"
        "（日志段从标准输入给，不连库），它会逐个解析出环、各自的语句与牺牲者，按模式归类并给出改法。"
        "用户贴之前，从 Top SQL 反推候选语句时**必须标明是候选、不是证据**。"),
}


def _notes_for(findings, table: Dict[str, str]) -> List[str]:
    """按发现码从 table 里取说明。去重,保持发现的顺序。"""
    out, seen = [], set()
    for f in findings or []:
        code = getattr(f, "code", "")
        if code in table and code not in seen:
            seen.add(code)
            out.append(table[code])
    return out


def manual_notes(findings) -> List[str]:
    """本次发现里,有哪些事要让用户自己去库外看。"""
    return _notes_for(findings, _MANUAL)


def look_instead_notes(findings) -> List[str]:
    """本次发现里,哪些不发命令、改看本报告别处(见 _LOOK_INSTEAD)。"""
    return _notes_for(findings, _LOOK_INSTEAD)


def _stale_note(stale_s: Optional[float]) -> str:
    if stale_s is None:
        return _UNKNOWN_NOTE
    return _STALE_NOTE % int(stale_s // 60) if stale_s > STALE_AFTER_S else ""


# Top SQL 表里文本被截断的(2026-12-01 v1.5.6,Harbor A12:截断的文本被按列名猜成不存在的表)。
# 证据包里已给全文的,只提醒照全文说;证据包里也放不全的,先用 gaussdb-sqlfetch 按 sql_id 取全文。
_FETCH_CMD = "python3 $GSDB_SKILLS_DIR/gaussdb-sqlfetch/scripts/sqlfetch.py {sql_id}"
_FETCH_WHY = ("Top SQL 表里这条的文本被截断、证据包里也放不全：先用 gaussdb-sqlfetch 取全文，再解释它做什么"
              "（不要按看得到的列名猜表）")
_CUT_NOTE = ("Top SQL 表里 sql_id %s 的文本被截断，全文在证据包「表里截断了的 SQL 全文」里：照全文解释它做什么，"
             "不要按看得到的列名猜表")


def fulltext_items(cuts) -> Tuple[List[Step], List[str]]:
    """(要先跑的 sqlfetch 步骤, 改看证据包全文的说明)。cuts 是 wdr_topsql.cut_texts 的结果。"""
    steps = [Step(code="", why=_FETCH_WHY, cmd=_FETCH_CMD.format(sql_id=c.sql_id), now_only=False)
             for c in cuts if c.still_cut]
    shown = [c.sql_id for c in cuts if not c.still_cut]
    return steps, ([_CUT_NOTE % "、".join(shown)] if shown else [])


def render_step(script: str, evidence_path: str, save_error: str = "", *, findings=(), overview=False) -> str:
    """区块最后一项:渲染报告的确切命令(2026-12-01 v1.5.5,Harbor 试跑缺陷 A)。

    生产容器禁止 shell 重定向写文件、禁止 write 工具:证据包 collect 已经存好(wdr_store),判断从标准输入给,
    用加引号的 heredoc(`<<'JSON'`,正文里的 $、反引号都不展开)。命令行顶格写 —— heredoc 的收尾 JSON 必须单独顶格一行,
    缩进了就收不了尾。存不下证据包时说清 render 跑不了、怎么收尾。
    """
    if not evidence_path:
        return ("证据包没能存盘(%s),render 这一步跑不了:在回答里直接给出结论,并说明这次报告没能按版式渲染。"
                % (save_error or "原因不明"))
    metrics = []
    entries = {}
    for f in findings:
        metrics.append(f"{f.code}：{f.metric} {f.value}" + (f" (SQL {f.sql_id})" if f.sql_id else ""))
        entry = entries.setdefault((f.code, f.sql_id), {"code": f.code, "rootCause": ""})
        if f.sql_id:
            entry["sqlId"] = f.sql_id
    mapping = "\n".join(metrics)
    draft = {"summary": "", "findings": list(entries.values())}
    output_format = " --format overview" if overview else ""
    return ((mapping + "\n" if mapping else "") +
            "最后渲染报告：按本窗实测填写下方 JSON。summary 写负载与业务对象，rootCause 写该指标的含义和证据边界。"
            "有具体处置时填对应发现的 suggestions。编号已列全，无须查源码或证据文件。\n"
            f"python3 {shlex.quote(script)} render --evidence {shlex.quote(evidence_path)}{output_format} --interp - <<'JSON'\n" +
            json.dumps(draft, ensure_ascii=False) + "\nJSON")


# 一项都没查到时(全挂)区块里只有这一句:不要重试、不要翻源码,照「无法查询的部分」那一句回答(2026-12-01 v1.5.5 缺陷 B)
ALL_DOWN = ("这个实例这次一项都查不了,原因见上面「无法查询的部分」(同一个原因)。再跑 snaps / collect / render 结果一样,"
            "不要重试,也不要去翻脚本源码找绕法;照那一句回答用户 —— 这次 WDR 出不了、原因、该找谁,"
            "不复述报错原文,不对这段时间的负载下任何结论。")


def all_down_block() -> str:
    return "\n".join([BLOCK_TITLE, "", ALL_DOWN]) + "\n"


def build_wdr_dispatch_plan(
    steps: List[Step],
    *,
    session_handle: str = "",
    env: Optional[Dict[str, str]] = None,
):
    """将 WDR collect 的独立后续查证步骤转为受控并行调度计划(RULINGS 第三节 WP6)。"""
    import pathlib
    import sys

    _here = pathlib.Path(__file__).resolve()
    for _anc in _here.parents:
        if (_anc / "common" / "__init__.py").exists():
            if str(_anc) not in sys.path:
                sys.path.insert(0, str(_anc))
            break
    from common.triage import dispatch as tdispatch

    branches: List[tdispatch.DispatchBranch] = []
    seen_cmds: set = set()
    for idx, st in enumerate(steps, 1):
        cmd = st.cmd.strip()
        if not cmd or cmd in seen_cmds:
            continue
        seen_cmds.add(cmd)
        skill = "gaussdb-diagnose"
        for cand in ("gaussdb-sqltune", "gaussdb-explain", "gaussdb-lockwait", "gaussdb-vacuum", "gaussdb-health", "gaussdb-sqlfetch"):
            if cand in cmd:
                skill = cand
                break
        if session_handle and "--session" not in cmd:
            cmd = "%s --session %s" % (cmd, session_handle)
        branches.append(tdispatch.DispatchBranch(
            id="W%d" % idx,
            hypothesis=st.why[:60],
            skill=skill,
            command=cmd,
            args=(),
            question=st.why[:80],
            est_seconds=22.0,
        ))
    return tdispatch.build_dispatch_plan(
        intent="wdr",
        candidates=branches,
        env=env,
    )


def render_plan(steps: List[Step], stale_s: Optional[float],
                manual: Optional[List[str]] = None, look: Optional[List[str]] = None, final: str = "") -> str:
    """给标准错误的文本:「## 给智能体的下一步（不转述给用户）」区块(2026-12-01 v1.5.5 N7)。

    没有任何要说的(无检查、无撤掉检查的说明、无改看别处的、无要请用户做的、无收尾一步)就返回空串(不打空区块)。
    区块里依次是:要执行的检查(带说明与命令)→ 撤掉了哪些检查及原因 → 不发命令、改看本报告别处的
    (look_instead_notes)→ 要请用户做的(manual_notes)→ 收尾一步(final,collect 给的是 render 的确切命令)。
    """
    note = _stale_note(stale_s)
    manual, look = list(manual or []), list(look or [])
    if not (steps or note or manual or look or final):
        return ""
    lines = [BLOCK_TITLE, ""]
    if steps:
        lines.append(_HEAD)
        for i, s in enumerate(steps, 1):
            lines += ["%d) %s" % (i, s.why), "   %s" % s.cmd]
    if note:
        lines.append("注：" + note)
    if look:
        lines.append(_LOOK_HEAD)
        lines += ["- " + m for m in look]
    if manual:
        lines.append(_MANUAL_HEAD)
        lines += ["- " + m for m in manual]
    if final:
        lines.append(final)
    return "\n".join(lines) + "\n"
