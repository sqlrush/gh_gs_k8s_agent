"""sql_id 在统计视图里查不到时的说明:为什么查不到、文本去哪找。explain 与 sqltune 共用一份。

2026-10-19 测试:用户在大盘的时段报告上点「看执行计划」,那条语句来自 10-17 上午,而实例 10-17 21:13
重启过 —— dbe_perf.statement 早就没有它了。原来的报错只列「按可能性排序」的三种原因,再让用户自己
去 WDR 附录里找文本。可这两件事工具自己都知道:
  · 实例什么时候启动的(health.live_counters 给 postmaster_start)—— 原因能直接说出来;
  · 文本在不在我们自己的 WDR 存档里(sql_texts)—— 在就直接给出来,还能接着出计划。
取不到(没导那条脚本、不在容器里、存档没有)都退回原来的三条原因,不报错、不猜。
"""
from __future__ import annotations

import json
import re
from typing import Optional, Tuple

from common import reports, windata

TEXT_SHOWN = 2000


class SqlNotFound(ValueError):
    """按 sql_id 在 statement_history 与 statement 里都查不到。仍是 ValueError(调用方原有的 except 照常接住);
    sqltune 收尾时不给它叠「实例未开启语句跟踪……请 DBA 开启」的通用提示 —— 那条提示是给数据库报错配的,
    这里只是没查到,为什么查不到、下一步做什么都在说明本身里。放在 common 里:各技能的 sqlfetch.py 同名,
    从技能目录按模块名导入会拿错。"""


class StatementRunning(SqlNotFound):
    """查不到是因为语句正在执行(活动会话里找到了它的 pid),说明里已给出 pid 与下一步。
    这是确定性结论,不是失败:sqltune / sqlfetch 把说明打到标准输出、退出码 0,免得模型当报错反复重试。
    仍是 SqlNotFound(没改的调用方照常按「查不到」接住)。"""

    def __init__(self, message: str, pid=None):
        super().__init__(message)
        self.pid = pid


def running_session(runner, sid):
    """(正在执行该 sql_id 的会话或 None, 查没查成)。用运行态计划本来就用的已登记脚本;查不了不报错。"""
    from common import kernel_funcs as kf
    try:
        return kf.active_session_for_sql(runner, sid), True
    except Exception:  # noqa: BLE001 —— 说明文字的附加判断,查不了就按「可能还在执行」写
        return None, False


def running_head(raw_id: str, sess) -> list:
    """正在执行时说明的前两行:为什么查不到(不是统计没开)、下一步看运行态计划与内存。"""
    since = ",开始于 %s" % sess.query_start if getattr(sess, "query_start", "") else ""
    return ["sql id %s 正在执行(pid=%s%s),dbe_perf.statement_history 与 dbe_perf.statement 里还没有它:"
            "语句级的执行统计在语句执行结束时才计入这两个视图,执行中查不到是正常的,不是统计没开。" % (raw_id, sess.pid, since),
            "看它此刻实际在走的计划:gaussdb-explain 的 `explain.py --pid %s`(运行态计划,不再执行这条 SQL);"
            "看它占了多少内存、哪个算子在占:gaussdb-memanalyze 的 snapshot。" % sess.pid]
# 只剥开头的注释(与 topsql.top_sql / wdr 的显示同一规则):开头的注释可能写着别人的推断,
# 照抄进回答就成了「诊断结论」;中间的注释可能是 hint,不动。
_LEAD_COMMENTS = re.compile(r"^(\s*(--[^\n]*(\n|$)|/\*([^*]|\*+[^*/])*\*+/))+\s*")


def archived_text(sql_id: str) -> Optional[Tuple[str, str, str]]:
    """(全文, 时段起, 时段止):最近一份含这条语句的 WDR 存档。没有存档目录 / 没找到 → None。"""
    base = reports.reports_dir()
    if base is None:
        return None
    files = sorted((base / "wdr").glob("*/*.json"), key=lambda p: p.name, reverse=True)
    for path in files:
        if path.name in (reports.LATEST, reports.INDEX):
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        texts = d.get("sql_texts") if isinstance(d, dict) else None
        text = texts.get(str(sql_id)) if isinstance(texts, dict) else None
        if text:
            w = d.get("window") or {}
            return str(text), str(w.get("begin_ts") or ""), str(w.get("end_ts") or "")
    return None


def _strip_lead(text: str) -> str:
    out = _LEAD_COMMENTS.sub("", text, count=1).strip()
    return out or text


def message(runner, raw_id: str, degraded: str = "", maybe_running: bool = True) -> str:
    """查不到时的完整说明(多行)。不抛异常:取不到的部分就不写。

    maybe_running:调用方没能确认它不在执行(没查活动会话,或查不了)时为真,原因里列上「还在执行」;
    调用方已经查过、确实不在执行时传 False(在执行时调用方自己给确定的说明,不走这里)。"""
    ck = None
    try:
        ck = windata.clock(runner, with_stats_reset=False)
    except Exception:          # noqa: BLE001 —— 说明文字的附加信息,取不到不影响主报错
        ck = None
    pm = ck.postmaster_start if ck else None
    found = archived_text(raw_id)
    head = "sql id %s 在 dbe_perf.statement_history 与 dbe_perf.statement 里都查不到。" % raw_id
    lines = [head]
    seen_before_restart = False
    if found and pm:
        end = windata.parse_ts(found[2] + (":00" if len(found[2]) == 16 else ""))
        seen_before_restart = end is not None and end < pm
    if pm and seen_before_restart:
        lines.append("**原因已确定**：这条语句出现在 %s – %s，而实例在 %s 重启过 —— dbe_perf.statement "
                     "是自实例启动以来的累计视图，重启之前的语句都已不在里面。这是正常的，不是统计没开。"
                     % (found[1], found[2], pm.strftime("%Y-%m-%d %H:%M:%S")))
    else:
        if pm:
            lines.append("实例在 %s 启动（统计从那时起算），dbe_perf.statement 只有这之后执行过的语句。"
                         % pm.strftime("%Y-%m-%d %H:%M:%S"))
        lines.append(_causes(maybe_running))
    if found:
        text = _strip_lead(found[0])
        n = text.count("?")
        clip = text if len(text) <= TEXT_SHOWN else text[:TEXT_SHOWN] + " …(截断)"
        lines.append("这条语句的文本在 WDR 存档里找到了(时段 %s – %s，开头的注释已去掉):\n```sql\n%s\n```"
                     % (found[1], found[2], clip))
        lines.append(("它是参数化模板(%d 个 ?)。取计划:把它用 --sql-stdin 交给 gaussdb-sqltune"
                      "(会按列类型合成占位符值出计划);或填上真实值后用 gaussdb-explain --sql-stdin。" % n) if n else
                     "它不带占位符，可以直接用 gaussdb-explain --sql-stdin 取计划。")
    else:
        lines.append("已经有 SQL 文本时(WDR 报告的「SQL 附录」、大盘点 sql_id 的抽屉里都有),"
                     "改用 --sql-stdin 把文本传进来即可;参数化语句里的 ? 要先填上真实值才能出计划。")
    if degraded:
        lines.append("另:statement_history 本身不可用:%s" % degraded)
    return "\n".join(lines)


# 「还在执行」(试跑发现:按 id 调优一条正在跑的语句,说明里只有重启 / 老化 / 统计没开,
# 跟着的通用提示又让 DBA 去开语句跟踪 —— 其实别的语句都查得到,只是这条还没跑完)
_RUNNING_CAUSE = ("**语句还在执行** —— 语句级的执行统计在执行结束时才计入这两个视图;刚从活动会话、内存或锁排行里拿到的 sql_id "
                  "多半是这种情况:用 gaussdb-explain 的 explain.py --pid <pid> 看运行态计划,gaussdb-memanalyze 看内存")
_TRACK_CAUSE = ("语句跟踪没开(enable_stmt_track / track_stmt_stat_level)—— 只有别的语句也都查不到时才是这个原因,"
                "别的 sql_id 查得到就不是")


def _causes(maybe_running: bool) -> str:
    items = ["**实例重启过** —— 重启之前的 sql_id 一律查不到",
             "这条语句已从 statement_history 里**老化**出去(历史是滚动的)"]
    items += [_RUNNING_CAUSE] if maybe_running else []
    items.append(_TRACK_CAUSE)
    return "常见原因按可能性排序:\n" + ";\n".join("  %d. %s" % (i, t) for i, t in enumerate(items, 1)) + "。"
