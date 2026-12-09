"""WDR 报告的 markdown 版式(2026-10-26 回答模板化 R7,需求 docs/design/2026-10-26-answer-template-requirements.md)。

用户看 WDR 最想知道的是:这段时间库忙不忙、时间花在哪、是哪几条语句造成的。所以正文是:

    开头      评估窗口 → 总体状态带 → 判断校验 → 短结论
    ① 负载画像  维度概览、等待类占比图、Load Profile / 库级统计 / 等待事件,外加「应用视角 / 数据库机制」两小段
    ② 问题与元凶  Top SQL 多维表(含「各维度元凶」行,原样保留)+ 每条发现:证据、两种视角、根因、引发它的语句、知识引用
    ③ 解决方案  按 P0 / P1 / P2 分组的建议(只放验证过的)
    ④ 总结和结论  总结、收尾一句、展开提议
    附录      其余全景数据、本报告没覆盖的、SQL 附录、校验区

版式由脚本固定,模型只写 interp.json 的字段 —— 每次长得一样,不靠提示词。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from typing import Dict, List, Tuple

import render
import wdr_degrade
import wdr_topsql
from appendix import _emit_next_steps, _emit_quarantine_md, _emit_sql_appendix
from interp import PRIORITIES
from model import DIM_DBSTAT, DIM_LOADPROFILE, DIM_TOPSQL, DIM_WAITS
from util import minutes_text

LOAD_DIMS = (DIM_LOADPROFILE, DIM_DBSTAT, DIM_WAITS)     # ① 负载画像里的表
CULPRIT_DIMS = (DIM_TOPSQL,)                             # ② 问题与元凶里的表
_PRIORITY_LABEL = {"P0": "P0(最优先)", "P1": "P1(次优先)", "P2": "P2"}
CLOSING = "—— 本报告经脚本只读采集；结论已对确定性发现锚定校验，建议经实证。"

# 图示里每类最多画几条 —— 画满十条就成了另一张表,失去「一眼看出比例」的意义。
CHART_ROWS = 5


def split_tables(raw_tables: list) -> Tuple[list, list, list]:
    """全景表按落在哪一段分三组:① 负载画像、② 问题与元凶、附录。组内保持原来的自顶向下顺序。"""
    load = [t for t in raw_tables if t.title in LOAD_DIMS]
    culprit = [t for t in raw_tables if t.title in CULPRIT_DIMS]
    rest = [t for t in raw_tables if t.title not in LOAD_DIMS + CULPRIT_DIMS]
    return load, culprit, rest


def _col(t, *names):
    """按列名找下标;找不到返回 -1。**不按下标取值** —— 列顺序变过一次,
    按下标取会静默地把另一列的数当成这一列。"""
    for n in names:
        for i, h in enumerate(t.headers or []):
            if str(h).startswith(n):
                return i
    return -1


def _f(x) -> float:
    try:
        return float(str(x).replace("%", "").strip())
    except (TypeError, ValueError):
        return 0.0


def _chart(t) -> str:
    """一张方块字符图:等待类占比、Top SQL 占 DB time。

    **为什么要有它:** 纯数字表格看不出倾斜 —— 「LOCK_EVENT 86%、IO_EVENT 10%、LWLOCK 3%」
    要读三个数再在脑子里比;一条占了八成的横条一眼就看出来。
    对话窗口渲染不了 SVG/图片,所以用方块字符;真正的曲线图与柱状图在大盘上。
    取不到数据就不出现(宁可没有图,也不要画一张空图)。
    """
    if t.title == "Wait Events / Classes":
        i_name, i_pct, title = _col(t, "等待类"), _col(t, "占比"), "等待类占比（窗口内总等待时长的分布）"
    elif t.title == "Top SQL":
        i_name, i_pct = _col(t, "sql_id"), _col(t, "占DB time", "占本榜合计")
        title = "Top SQL 的 %s" % (t.headers or [])[i_pct] if i_pct >= 0 else ""
    else:
        return ""
    if i_name < 0 or i_pct < 0:
        return ""
    body = render.share_lines([(r[i_name], _f(r[i_pct])) for r in t.rows[:CHART_ROWS]])
    return "**%s**\n\n%s\n" % (title, render.code_block("", body)) if body else ""


def _table(t) -> str:
    out = "### %s\n\n" % t.title
    if t.headline:
        out += "%s\n\n" % t.headline
    if t.headers and t.rows:
        out += render.table(t.headers, t.rows) + "\n"
    out += wdr_topsql.footer_md(getattr(t, "footer", ""))     # 表后几行(排除口径、审计那一句,2026-12-01 v1.5.5)
    return out


def _two_views(app: str, mech: str) -> str:
    out = ""
    if app:
        out += "应用视角：%s\n\n" % app
    if mech:
        out += "数据库机制：%s\n\n" % mech
    return out


def demote(text: str) -> str:
    """标题降一级(挂到「## 附录」下);代码块里的行不动。"""
    out, in_code = [], False
    for line in text.split("\n"):
        if line.startswith("```"):
            in_code = not in_code
        out.append("#" + line if (line.startswith("#") and not in_code) else line)
    return "\n".join(out)


def _head(m) -> str:
    w = m.window
    out = "# WDR 报告 — %s%s\n\n" % (m.conn, " (%s)" % m.target if m.target else "")
    out += ("评估窗口：snap %s (%s) → snap %s (%s)，时长 %s，scope=%s node=%s\n\n"
            % (w.begin_id, w.begin_ts, w.end_id, w.end_ts, minutes_text(w.duration_min), w.scope, w.node))
    out += "总体状态 %s  驱动：%s\n\n" % (m.overall.label(), m.driver)
    out += "判断校验 %s\n\n" % m.badge
    if m.summary:
        out += "**短结论**：%s\n\n" % m.summary
    return out


def _load_section(m, load: list) -> str:
    out = "## ① 负载画像\n\n"
    out += render.table(["维度", "严重度", "关键指标"], [[r.dim, r.sev.label(), r.headline] for r in m.matrix]) + "\n"
    out += _two_views(m.load_app_view, m.load_mechanism)
    for t in load:
        out += _chart(t) + _table(t)
    return out


def _finding(m, f) -> str:
    out = "### %s %s · %s\n\n- 证据：%s\n" % (f.sev.label(), f.name, f.dim, f.evidence_line)
    if f.app_view:
        out += "- 应用视角：%s\n" % f.app_view
    if f.mechanism:
        out += "- 数据库机制：%s\n" % f.mechanism
    out += "- 根因：%s\n" % f.root_cause
    if f.sql_id:
        where = "（全文与执行计划见附录）" if f.sql_id in (m.sql_texts or {}) else ""
        out += "- 引发它的语句：sql_id `%s`%s\n" % (f.sql_id, where)
    for line in f.kb_lines:
        out += "- %s\n" % line
    return out + "\n"


def cut_fulltext(m, t) -> List[str]:
    """Top SQL 表里被截断的前几条的全文(2026-12-01 v1.5.6,评测试跑发现:读的人别按截断的片段去猜语句)。"""
    return wdr_topsql.report_fulltext(t.rows, m.sql_texts or {}) if t.title == DIM_TOPSQL else []


def _culprit_section(m, culprit: list) -> str:
    out = "## ② 问题与元凶\n\n"
    for t in culprit:
        lines = cut_fulltext(m, t)
        out += _table(t) + _chart(t) + ("\n".join(lines) + "\n\n" if lines else "")
    if not m.findings:
        out += "无确定性发现被解读。\n\n"
    for f in m.findings:
        out += _finding(m, f)
    return out


def _solutions(m) -> str:
    out = "## ③ 解决方案\n\n"
    groups: Dict[str, List[str]] = {p: [] for p in PRIORITIES}
    for f in m.findings:
        groups.setdefault(f.priority, []).extend("%s：%s" % (f.name, s) for s in f.suggestions)
    if not any(groups.values()):
        return out + "本次没有经验证的优化建议（没通过验证的见附录的校验区）。\n\n"
    for p in PRIORITIES:
        if groups.get(p):
            out += "### %s\n\n%s\n" % (_PRIORITY_LABEL[p], "".join("- %s\n" % s for s in groups[p]))
    return out


def _conclusion(m) -> str:
    out = "## ④ 总结和结论\n\n%s\n\n%s\n\n" % (m.conclusion or "本次未给出总结。", CLOSING)
    if m.followups:
        out += "".join("- %s\n" % q for q in m.followups) + "\n"
    return out


def _kb_dropped(m) -> str:
    if not m.kb_dropped:
        return ""
    return "## ⚠ 知识引用未展示（编号核对不过）\n\n" + "".join("- %s\n" % x for x in m.kb_dropped) + "\n"


def _nothing_collected(m) -> str:
    """一维都没取到:实例级一句话 + 「无法查询的部分」,不出空的维度表、空的发现(2026-12-01 v1.5.5 N1)。"""
    w = m.window
    out = "# WDR 报告 — %s%s\n\n" % (m.conn, " (%s)" % m.target if m.target else "")
    out += ("评估窗口：snap %s (%s) → snap %s (%s)，时长 %s，scope=%s node=%s\n\n"
            % (w.begin_id, w.begin_ts, w.end_id, w.end_ts, minutes_text(w.duration_min), w.scope, w.node))
    return out + wdr_degrade.NOTHING_COLLECTED + "\n\n" + wdr_degrade.block(m.unavailable_text)


def emit_overview(m) -> str:
    """用核对过的发现成文。全景表、校验回执和本地路径留在工具侧。"""
    if m.nothing_collected:
        return _nothing_collected(m)
    w = m.window
    paragraphs = [f"# WDR 报告\n\n快照 {w.begin_id}（{w.begin_ts}）至 {w.end_id}（{w.end_ts}），"
                  f"时长 {minutes_text(w.duration_min)}。窗口总体状态为{m.overall.label()}。"]
    if m.summary and not (m.unanchored or m.unverified):
        paragraphs.append(m.summary)
    for f in m.findings:
        paragraphs.extend([f.root_cause or f.evidence_line, *f.kb_lines, *f.suggestions])
    if m.missing:
        paragraphs.append("以下指标越过阈值，原因尚待核实：" + "、".join(m.missing) + "。")
    if m.unavailable_text:
        paragraphs.append(m.unavailable_text)
    return "\n\n".join(paragraphs) + "\n"


def emit_markdown(m, *, compact_appendix: bool = False, appendix_dir=None) -> str:
    if getattr(m, "nothing_collected", False):
        return _nothing_collected(m)
    load, culprit, rest = split_tables(m.raw_tables)
    # 「无法查询的部分」紧跟开头的结论,在 ① 之前:先说清这次没查到什么,再进正文(2026-12-01 v1.5.5 N1)
    out = (_head(m) + wdr_degrade.block(getattr(m, "unavailable_text", "")) + _load_section(m, load)
           + _culprit_section(m, culprit) + _solutions(m) + _conclusion(m))
    appendix = ""
    if rest:
        appendix += "## 其余全景数据\n\n" + "".join(_table(t) for t in rest)
    appendix += _emit_next_steps(m) + _emit_sql_appendix(m) + _emit_quarantine_md(m) + _kb_dropped(m)
    rendered_appendix = demote(appendix)
    if compact_appendix and len(rendered_appendix.encode("utf-8")) > 2048:
        from common import output_split  # 仅在紧凑落盘模式导入,保持旧单测零额外路径依赖
        saved = output_split.persist_text_appendix(
            "gaussdb-wdr", "## 附录\n\n" + rendered_appendix,
            name_prefix="wdr-appendix", instance_key=m.conn or "default", detail_dir=appendix_dir,
        )
        if saved is not None:
            quarantine = _emit_quarantine_md(m) + _kb_dropped(m)
            brief = "## 附录\n\n- 完整全景数据与 SQL/执行计划附录已落盘：`%s`（共 %d 字节，需要查看全部原始表格时可展开）。\n\n" % (
                saved, len(rendered_appendix.encode("utf-8")),
            )
            return out + brief + (demote(quarantine) if quarantine else "")
    return out + "## 附录\n\n" + rendered_appendix
