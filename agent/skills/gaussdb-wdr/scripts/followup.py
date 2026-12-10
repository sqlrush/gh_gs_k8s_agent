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

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import datetime as _dt
import json
import shlex
from typing import Dict, List, NamedTuple, Optional, Tuple

from wdr_culprit import BROAD_CODE
from wdr_timemodel import prev_pair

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
    # CPU 极低的榜首按数据 IO 分三种(2026-12-08 v1.6.1,见 wdr_lowcpu.py):只有 CPU、IO 都低的才去查锁;
    # 读盘主导的去看物理读与执行计划;分不清的两头都看,不先认定是锁。
    "WDR_TOPSQL_LOW_CPU": (
        "这条在等（CPU、读盘都很低），要查谁挡着它；**不要**去调它的执行计划",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py"],
        True),
    "WDR_TOPSQL_IO_BOUND": (
        "这条主要在读盘（IO 主导），不是被锁住：看它的物理读、缓存命中和执行计划（是不是在大范围读冷数据）；"
        "它也可能是缓存被别的大扫描挤掉的受害者 —— 先对照本报告的物理读冠军，别急着给它建索引；**不要**去查锁",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py {sql_id}"],
        False),
    "WDR_TOPSQL_LOW_CPU_UNCLEAR": (
        "这条 CPU 很低，但时间花在读盘还是锁 / 睡眠上分不清：先对照本报告的等待类与物理读，"
        "再看它的单次读盘与执行计划；锁类再回看这段时间谁持锁（只读已落表的活跃会话采样，最近还没落表的那段看不到）",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py {sql_id}",
         "python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --from '{begin_ts}' --to '{end_ts}'"],
        False),
    # 等待类倾斜是实例级指标,要追到业务(2026-11-05:站在应用 / 运维 DBA 角度)。原先发 waitevent,
    # 它同样只到等待事件、给不出 SQL 与会话,是死胡同:元凶请求在本报告的 Top SQL 里按等待类找。
    # 等待类倾斜(WDR_WAIT_CLASS_SKEW)按倾斜的是哪一类给命令,见下面的 _SKEW_KIND / _SKEW_PLAN。
    # 时间主要花在等待上(WDR_DBTIME_WAIT_HEAVY)本身不知道等的是哪一类(2026-12-08 v1.6.1):同一份报告里有等待类倾斜时
    # 照倾斜的类走 _SKEW_PLAN(见 _hit_for);没有倾斜、判不出类别时才用这里 —— 仍发锁回看,但说明里先让看等待事件一节。
    "WDR_DBTIME_WAIT_HEAVY": (
        "时间主要花在等待上，不是 CPU 不够：等待以哪类为主先看本报告等待事件一节；是锁类再在本报告 Top SQL 里"
        "找 CPU 近零而耗时高的语句（它们在等），回看这段时间谁挡着它们（只读已落表的活跃会话采样，最近还没落表的那段看不到，"
        "照脚本的说明写）",
        ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --from '{begin_ts}' --to '{end_ts}'"],
        False),
    # **死锁不发 lockwait 当"看死锁对"的手段。** lockwait 是在 Python 里对
    # pg_thread_wait_status 的边做环检测 —— 它只能抓**正在发生**的环,而 openGauss 5.0.3 的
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

# 等待类倾斜追到业务(2026-11-05):先在本报告 Top SQL 里按等待类找元凶请求。**按倾斜的是哪一类给命令**
# (2026-12-08 v1.6.1):原来不管哪类都发 lockwait,倾斜的是磁盘 IO(如 DataFileRead)时
# 也被引去查锁 —— 与「CPU 极低就说成在等锁」(wdr_lowcpu.py)是同一种误导。
# 发现的 value 是「<等待类> <占比>%」(collectors.collect_waits),等待类取第一个词。
_SKEW_CODE = "WDR_WAIT_CLASS_SKEW"
_SKEW_KIND: Dict[str, str] = {
    "LOCK_EVENT": "lock", "LOCK": "lock",            # 常规锁:行锁(transactionid / tuple)、表锁(relation)等
    "IO_EVENT": "io", "IO": "io",                    # 磁盘 IO:DataFileRead / WALWrite 等
    "LWLOCK_EVENT": "lwlock", "LWLOCK": "lwlock",    # 轻量锁:WALWriteLock、BufferContentLock 等
}
_LOCK_HIST_NOTE = "（只读已落表的活跃会话采样，最近还没落表的那段看不到，照脚本的说明写）"
# 等待类 → (为什么要查, 命令模板)。模板占位符同 _PLAN;{sql_id} 在这里是本报告 Top SQL 表里的物理读冠军。
# 锁类回看同一时段谁持锁:`lockwait.py --from/--to`。2026-12-01 v1.5.5:那条原先连 ASP 内存视图一起读
# (生产禁查,概率触发内存耗尽与主备倒换),现在只读落表的 gs_asp(lockwait.hist_*)。**命令必须带本次窗口的时间**:
# 不带窗口跑出来是「现在」,而报告分析的是另一段时间(第一版的实打实的 bug)。
_SKEW_PLAN: Dict[str, Tuple[str, List[str]]] = {
    "lock": ("锁等待集中（行锁 / 表锁）：先在本报告 Top SQL 里找 CPU 近零而耗时高的被阻塞语句，"
             "再回看这段时间谁持锁" + _LOCK_HIST_NOTE,
             ["python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --from '{begin_ts}' --to '{end_ts}'"]),
    "io": ("磁盘 IO 等待集中，这不是锁的问题，不用查锁：元凶请求在本报告 Top SQL 里按耗时和物理读找 ——"
           "物理读冠军（各维度元凶那一行）常不是耗时第一，读盘多的语句也可能是缓存被它挤掉的受害者；"
           "看物理读冠军的单次读盘与执行计划",
           ["python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py {sql_id}"]),
    "lwlock": ("轻量锁等待集中（不是行锁 / 表锁，不用查锁）：主要事件见本报告等待一节"
               "（WALWrite 类 → 写 WAL 跟不上，BufferContentLock / buffer_mapping → 热块争用）；"
               "用同一时段的 Top SQL 找耗时里既不是 CPU 也不是数据 IO 的占比高的语句",
               ["python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py --by time --from '{begin_ts}' --to '{end_ts}'"]),
}
# 磁盘 IO 倾斜而表里找不到物理读冠军(物理读列没采到)时,退到同一时段按耗时的 Top SQL
_SKEW_IO_FALLBACK = ["python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py --by time --from '{begin_ts}' --to '{end_ts}'"]
# 没有对应下钻命令的等待类:只给说明,不发查锁命令
_SKEW_OTHER_NOTE = ("等待集中在 %s 类：本工具没有对应的下钻命令，先在本报告的等待事件与 Top SQL 里找对应的请求；"
                    "它不是锁类，不发查锁命令")


_WAIT_HEAVY_CODE = "WDR_DBTIME_WAIT_HEAVY"
_WAIT_HEAVY_HEAD = "时间主要花在等待上，不是 CPU 不够；"

# DB time 判定为「全体一起变慢、单次全变长」(wdr_culprit.BROAD_CODE)时的第一步(2026-12-09,试跑发现):
# 原来磁盘 IO 等待集中就引导「元凶请求在 Top SQL 里按耗时和物理读找」、直接给物理读冠军的 sqltune 命令,
# 可报告自己已经判了全体一起变慢 —— 问题多半在实例外(存储响应变慢),那条命令会把模型带去调单条 SQL。
# 这时先对比上一窗口与本窗口各等待事件的次数和单次耗时(gaussdb-waitevent 跨两个窗口时逐窗口列出),
# 磁盘 IO 那一类(等待类倾斜 / 时间主要花在等待上且倾斜的是 IO)不再先给 sqltune。锁类、轻量锁类照旧。
_BROAD_WHY = ("DB time 判定为全体一起变慢、单次全变长：先对比上一窗口与本窗口各等待事件的次数和单次耗时（命令逐窗口列出）。"
              "次数持平、单次暴涨的（读盘类事件最常见）→ 问题多半在实例外的存储侧：存储响应变慢、IO 队列堆积、"
              "同一存储上的其他负载；这不是哪条 SQL 的执行计划问题，不要先去调单条 SQL 或建索引。"
              "只有次数明显增加的事件，才回到本报告 Top SQL 找是哪些语句多了（物理读冠军见各维度元凶那一行）")
_BROAD_CMD = "python3 $GSDB_SKILLS_DIR/gaussdb-waitevent/scripts/waitevent.py --begin {begin} --end {end}"


def _is_broad(findings) -> bool:
    return any(getattr(f, "code", "") == BROAD_CODE for f in findings or [])


def _broad_step(findings, begin: str, end: str) -> Optional["Step"]:
    """有「全体一起变慢」那条发现、且算得出上一窗口时的第一步;否则 None(其余判定的下一步不变)。"""
    if not _is_broad(findings):
        return None
    try:
        pair = prev_pair(int(begin), int(end))
    except ValueError:
        return None
    if pair is None:
        return None
    return Step(code=BROAD_CODE, why=_BROAD_WHY, cmd=_BROAD_CMD.format(begin=pair[0], end=end), now_only=False)


def ordered(fetch_steps: List["Step"], steps: List["Step"]) -> List["Step"]:
    """区块里的顺序:「全体一起变慢」那一步排第一(先于补取全文),其余照原顺序。"""
    lead = [s for s in steps if s.code == BROAD_CODE]
    return lead + list(fetch_steps) + [s for s in steps if s.code != BROAD_CODE]


_SESSION_FLAG = "--session"


def with_session(steps: List["Step"], session_handle: str) -> List["Step"]:
    """把本次 collect 用的登录句柄直接填进每条命令(返回新列表,不改原 Step)。

    模型多半整条照抄区块里的命令;api 模式下不带句柄会按未登录被拒,所以不靠段首那句提醒。
    没有句柄(直连模式)或命令里已经带了 --session 的,原样返回。
    """
    handle = (session_handle or "").strip()
    if not handle:
        return list(steps)
    flag = " %s %s" % (_SESSION_FLAG, shlex.quote(handle))
    return [s if _SESSION_FLAG in s.cmd else s._replace(cmd=s.cmd + flag) for s in steps]


def _skew_words(f) -> List[str]:
    return str(getattr(f, "value", "") or "").split()


def skew_kind(f) -> str:
    """等待类倾斜那条发现倾斜的是哪一类:lock / io / lwlock;认不出返回 ""。"""
    words = _skew_words(f)
    return _SKEW_KIND.get(words[0].upper(), "") if words else ""


def _skew_class(f) -> str:
    words = _skew_words(f)
    return words[0] if words else "未知"


def wait_kind(findings) -> Optional[str]:
    """同一份报告里等待类倾斜的类别:lock / io / lwlock / other(认得出等待类、但没有对应下钻命令);
    没有等待类倾斜那条、或它的等待类为空 → None(判不出类别)。"""
    f = next((x for x in findings or [] if getattr(x, "code", "") == _SKEW_CODE), None)
    if f is None or not _skew_words(f):
        return None
    return skew_kind(f) or "other"


def _skew_hit(kind: str, phys: str, head: str = "") -> Optional[Tuple[str, List[str], bool, str]]:
    """按等待类给 (说明, 命令模板, 是否只反映当前, 填进 {sql_id} 的语句);没有对应命令的类返回 None。"""
    if kind not in _SKEW_PLAN:
        return None                                       # 只给说明,见 look_instead_notes
    why, cmds = _SKEW_PLAN[kind]
    if kind == "io" and not phys:
        cmds = _SKEW_IO_FALLBACK
    return head + why, cmds, False, (phys if kind == "io" else "")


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
    """窗口结束到现在过了多少秒。解析不出来返回 None（= 不知道，按不新鲜处理）。

    快照时刻是库的钟点。now 应当也是库的钟点:wdr.py 按登录时记下的偏移(common/dbclock)给;
    没有偏移时不给(None),退回本机时钟 —— 容器与库不在同一时区时会差出整几个小时,只是没有更好的依据。
    """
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
    # 负数 = 快照时间比「此刻」还晚（退回本机时钟时容器与库不在同一时区，或偏移取整的几分钟误差）。
    # 当作「刚结束」，不要返回负数：负数会一路当成「很新鲜」而不被任何阈值拦住。
    return max(0.0, gap)


def _column_champion(headers: List[str], rows: List[list], prefix: str) -> str:
    """Top SQL 表里某一列(按列名前缀找)最大的那条的 sql_id;找不到列、全是 0 或「未采到」时返回 ""。"""
    try:
        i_sid = headers.index("sql_id")
        i_col = next(i for i, h in enumerate(headers) if str(h).startswith(prefix))
    except (ValueError, StopIteration, AttributeError):
        return ""
    best, best_v = "", 0.0
    for r in rows or []:
        try:
            v = float(r[i_col])
        except (TypeError, ValueError, IndexError):
            continue
        if v > best_v:
            best, best_v = str(r[i_sid]), v
    return best


def _spill_sql_id(headers: List[str], rows: List[list]) -> str:
    """Top SQL 表里落盘最多的那条的 sql_id。

    溢出那条发现来自库级计数器，它本身不知道是哪条语句落的盘；Top SQL 表里有 spill 列，
    取最大的那条，命令里才填得出 sql_id。
    """
    return _column_champion(headers, rows, "spill")


def _phys_sql_id(headers: List[str], rows: List[list]) -> str:
    """Top SQL 表里物理读最多的那条(磁盘 IO 倾斜时要下钻的那条)。"""
    return _column_champion(headers, rows, "物理读")


def _hit_for(f, spill: str, phys: str, waits: Optional[str] = None,
             broad: bool = False) -> Optional[Tuple[str, List[str], bool, str]]:
    """一条发现 → (为什么要查, 命令模板, 是否只反映当前, 填进 {sql_id} 的语句);不发命令返回 None。
    waits 是同一份报告里等待类倾斜的类别(wait_kind),「时间主要花在等待上」按它分流。
    broad:有「全体一起变慢」那条发现,磁盘 IO 类不再先给物理读冠军的 sqltune(算不出两窗口对比那一步也不退回去给)。"""
    code = getattr(f, "code", "")
    sid = getattr(f, "sql_id", "") or ""
    if code == _SKEW_CODE:
        kind = skew_kind(f)
        return None if broad and kind == "io" else _skew_hit(kind, phys)
    if code == _WAIT_HEAVY_CODE and waits is not None:
        return None if broad and waits == "io" else _skew_hit(waits, phys, _WAIT_HEAVY_HEAD)
    hit = _PLAN.get(code)
    if not hit:
        return None
    why, cmds, now_only = hit
    return why, cmds, now_only, (spill if not sid and code == "WDR_TEMP_SPILL" else sid)


def plan(findings, window, top_sql_headers=(), top_sql_rows=(),
         fresh: bool = True) -> List[Step]:
    """确定性发现 → 要执行的检查清单（去重，顺序即建议的执行顺序）。

    `fresh=False` 时撤掉所有 now_only 的检查 —— 它们对历史窗口给不出有效结论。
    """
    begin = str(getattr(window, "begin_id", "") or "")
    end = str(getattr(window, "end_id", "") or "")
    begin_ts = str(getattr(window, "begin_ts", "") or "")[:16]       # lockwait 的 --from/--to 到分钟
    end_ts = str(getattr(window, "end_ts", "") or "")[:16]
    headers, rows = list(top_sql_headers or []), list(top_sql_rows or [])
    spill, phys = _spill_sql_id(headers, rows), _phys_sql_id(headers, rows)

    steps: List[Step] = []
    seen = set()

    def add(code: str, why: str, cmd: str, now_only: bool) -> None:
        if cmd in seen:
            return
        seen.add(cmd)
        steps.append(Step(code=code, why=why, cmd=cmd, now_only=now_only))

    waits = wait_kind(findings)
    broad = _broad_step(findings, begin, end)
    if broad is not None:
        add(broad.code, broad.why, broad.cmd, broad.now_only)
    is_broad = _is_broad(findings)
    for f in findings or []:
        hit = _hit_for(f, spill, phys, waits, is_broad)
        if not hit:
            continue
        why, cmds, now_only, sid = hit
        if now_only and not fresh:
            continue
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
    """本次发现里,哪些不发命令、改看本报告别处(见 _LOOK_INSTEAD;等待类倾斜在没有对应下钻命令的类上也在这里)。"""
    out = _notes_for(findings, _LOOK_INSTEAD)
    for f in findings or []:
        if getattr(f, "code", "") == _SKEW_CODE and wait_kind([f]) == "other":   # 类别为空的判不出,不说「不是锁类」
            note = _SKEW_OTHER_NOTE % _skew_class(f)
            if note not in out:
                out.append(note)
    return out


def _stale_note(stale_s: Optional[float]) -> str:
    if stale_s is None:
        return _UNKNOWN_NOTE
    return _STALE_NOTE % int(stale_s // 60) if stale_s > STALE_AFTER_S else ""


# Top SQL 表里文本被截断的(2026-12-01 v1.5.6,试跑发现:截断的文本被按列名猜成不存在的表)。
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
    """区块最后一项:渲染报告的确切命令(2026-12-01 v1.5.5,试跑发现)。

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
        for cand in ("gaussdb-sqltune", "gaussdb-explain", "gaussdb-lockwait", "gaussdb-vacuum", "gaussdb-health",
                     "gaussdb-sqlfetch", "gaussdb-topsql", "gaussdb-waitevent"):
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
