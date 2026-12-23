"""Render the WDR evidence pack (the `wdr collect` output) — port of report.go.

Fixed ## sections so the skill can parse it deterministically.
markdown 里另有「本行知识库参照」小节(按发现检索本行知识库,失败降级成「未接入」,见 common/kbsection.py)。

2026-12-01 v1.5.5(现场噪音报告 N1):不可用的部分不再逐维打一遍完整原因、Collection Notes 里再打一遍 ——
同一原因合并成「## 无法查询的部分」一段(wdr_degrade.unavailable_md,common/limits 同一口径);各维度那里只留
「不可用（原因见「无法查询的部分」）」。一维都没取到时,整份只给实例级一句话加这一段,不出空的维度小节与发现表。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json

import render
import wdr_degrade
import wdr_topsql
from common import kbsection
from common.reports import metric_text
from model import DIM_CACHE, DIM_FILEIO, DIM_TOPSQL, DIM_WRITES, Evidence, display_rows
from util import minutes_text


def render_evidence_json(ev: Evidence) -> str:
    return json.dumps(ev.to_dict(), ensure_ascii=False, indent=2)


def _title(ev: Evidence) -> str:
    return f"# WDR Evidence — {ev.conn} ({ev.target})\n\n" if ev.target else f"# WDR Evidence — {ev.conn}\n\n"


def _window(ev: Evidence) -> str:
    w = ev.window
    if getattr(ev, "window_error", ""):          # 窗口读不到:只有快照号(原因在「无法查询的部分」)
        return f"## Report Window\n\nsnap {w.begin_id} → snap {w.end_id}（快照时间读不到）\n\n"
    return ("## Report Window\n\n"
            f"snap {w.begin_id} ({w.begin_ts}) → snap {w.end_id} ({w.end_ts})，"
            f"时长 {minutes_text(w.duration_min)}，scope={w.scope} node={w.node}，"
            f"enable_wdr_snapshot={'未知' if w.wdr_enabled is None else 'on' if w.wdr_enabled else 'off'}\n\n")


def _dim_text(d, sql_texts=None, *, compact: bool = False) -> str:
    out = f"## {d.dimension}\n\n"
    if not d.available:
        result = out + "> 不可用" + wdr_degrade.UNAVAILABLE_REF + "\n\n"
        return result + wdr_topsql.footer_md(d.footer) if d.dimension == DIM_TOPSQL else result
    if d.headline:
        out += f"{metric_text(d.headline)}\n\n"
    if compact and not d.findings and d.dimension in (DIM_CACHE, DIM_FILEIO):
        if d.rows:
            out += f"（无越阈值发现，共 {len(d.rows)} 行明细见落盘证据包 JSON 或加 `--full` 查看）\n\n"
        return out
    if d.headers and d.rows:
        rows = display_rows(d.dimension, d.rows)
        live_writes = (compact and not d.findings and d.dimension == DIM_WRITES
                       and any("非本窗口" in h for h in d.headers) and len(rows) > 3)
        shown = rows[:3] if live_writes else rows
        out += render.table(d.headers, shown) + "\n"
        if live_writes:
            out += f"（以上仅列实时累计回退值前 3 表，**非所选窗口**；共 {len(rows)} 表见证据包 JSON）\n\n"
    # 表后几行(排除口径、审计那一句,2026-12-01 v1.5.5):放在表格之后,不占标题,一句一行
    out += wdr_topsql.footer_md(d.footer)
    if d.dimension == DIM_TOPSQL:
        # 表里截断了的那几条给全文(2026-12-01 v1.5.6,试跑发现:截断的文本被按列名猜成不存在的表)
        out += wdr_topsql.fulltext_md(wdr_topsql.cut_texts(d.rows, sql_texts or {}))
    return out


def _ranking_plan_evidence(ev, top):
    ids = top.notes.get("ranking_sql_ids", [row[0] for row in top.rows[:2]])
    lines = ["## 榜内语句的执行证据", ""]
    for sid in ids:
        sample = ev.sql_plans.get(sid) or {}
        plan = str(sample.get("plan") or "").strip()
        if not plan or not sample.get("window_matched"):
            lines.append(f"- 语句 {sid}：本次未取得本窗内与该语句匹配的执行计划。该语句是串行还是并行、用了几个核，均未证实。")
            continue
        kind = ("含节点的实际执行数据" if sample.get("has_actual") else
                "只记录计划结构和估算，未取到节点的实际耗时或行数")
        lines.append(f"- 语句 {sid}：{sample['start_time']} 开始的这一次执行，{kind}。")
        excerpt = plan if len(plan) <= 1400 else plan[:1400] + "…（计划节选）"
        lines.append(render.code_block("text", excerpt))
    lines.extend(["", "CPU 时间/耗时比较的是窗口累计值。两者相近、相等或 CPU 高于耗时，都不能单凭比值确定执行线程数或用核数。一次历史执行只说明该次记录里的节点和指标。"
                  "窗口累计 CPU 不能分摊给某个算子，SQL 中函数或自连接的写法也不能确定实际扫描量、中间行数或业务归属。"])
    return "\n".join(lines) + "\n"


def render_sql_ranking(ev: Evidence) -> str:
    """给只问排名的读者展示同一窗口的榜单、SQL 全文和与该榜相关的取数限制。"""
    header = f"# WDR 窗口 SQL 排名 — {ev.conn}\n\n" + _window(ev)
    top = next((dim for dim in ev.dims if dim.dimension == DIM_TOPSQL), None)
    if top is None:
        return header + "本次采集未返回窗口 SQL 排名。\n"
    limits = wdr_degrade.unavailable_md([top], window_error=ev.window_error)
    report = header + _dim_text(top, ev.sql_texts) + wdr_degrade.block(limits)
    if top.rows:
        report += "本表所列条数是展示范围，窗口内全部有耗时的业务语句须另按全量统计。\n\n"
    if top.rows and top.notes.get("ranking_sql_ids", True):
        report += _ranking_plan_evidence(ev, top)
    return report


def ranking_next_step(ev: Evidence) -> str:
    top = next((dim for dim in ev.dims if dim.dimension == DIM_TOPSQL), None)
    if top and top.available and not ev.window_error and top.notes.get("ranking_sql_ids", True):
        matched = any((ev.sql_plans.get(sid) or {}).get("window_matched")
                      for sid in top.notes.get("ranking_sql_ids", [row[0] for row in top.rows[:2]]))
        if matched:
            facts = "同窗计划只说明对应语句的那一次执行，按所列字段区分实测和估算；判断其他语句是否串行或并行，须看各自的记录。"
        else:
            facts = "本次未取得匹配的历史计划；各语句是否串行或并行、用了几颗核心、扫描方式、算子耗时及中间结果规模均未确认。"
        collected = "本次排名时段已覆盖所选快照窗口。直接成文，报出榜首的语句、次数和窗口指标，全部有耗时的语句数需独立计数。" + facts
    else:
        collected = "本次窗口排名有取数缺口，按已取得的观测和缺口直接作答。"
    return "给智能体的下一步（不转述给用户）：%s只问排名时无需给出改写、索引或预聚合建议。排名报告已生成，无需查看帮助、源码、存档或另行 render。" % collected


def _findings(ev: Evidence) -> str:
    out = "## Deterministic Findings\n\n"
    if not ev.findings:
        return out + "无（所有维度未越阈值）。\n\n"
    rows = [[f.severity.label(), f.dimension, metric_text(f.metric), metric_text(f.value),
             f.threshold, metric_text(f.evidence), f.sql_id] for f in ev.findings]
    return out + render.table(["严重度", "维度", "指标", "值", "阈值", "证据", "sql_id"], rows) + "\n"


def _collection_notes(ev: Evidence) -> str:
    """只列名字,原因不在这里重复(原因在「无法查询的部分」)。原生报告生成了但落盘失败这类不属于查不了,照旧写。"""
    lines = []
    bad = [d.dimension for d in ev.dims if not d.available]
    if bad:
        lines.append("- 降级（不可用）的维度：%s%s" % ("、".join(bad), wdr_degrade.UNAVAILABLE_REF))
    native = ev.native
    if native.note and not native.generated:
        lines.append("- 原生 WDR：未生成" + wdr_degrade.UNAVAILABLE_REF)
    elif native.note:
        lines.append(f"- 原生 WDR：{native.note}")
    elif native.generated:
        lines.append(f"- 原生 WDR：已留底 {native.saved_path}（{native.bytes} 字节）")
    return "## Collection Notes\n\n" + "\n".join(lines or ["- 全部维度采集成功。"]) + "\n"


def render_evidence(ev: Evidence, *, compact: bool = False) -> str:
    unavailable = wdr_degrade.unavailable_md(ev.dims, ev.native, getattr(ev, "window_error", ""))
    if wdr_degrade.nothing_collected(ev.dims):
        return (_title(ev) + wdr_degrade.NOTHING_COLLECTED + "\n\n" + _window(ev)
                + wdr_degrade.block(unavailable))
    out = _title(ev) + f"总体状态：{ev.overall.label()}\n\n" + _window(ev)
    out += "".join(_dim_text(d, getattr(ev, "sql_texts", {}), compact=compact) for d in ev.dims)
    out += wdr_degrade.block(unavailable)
    out += _findings(ev)
    # 本行知识库对每条发现怎么说:写 interp.json 的根因与建议时以它为首选依据(引用带 ID)。
    # 只在 collect 的 markdown 里:--format json 的证据包是 render 的输入和大盘存档,形状不变。
    out += kbsection.markdown(ev.findings)
    return out + _collection_notes(ev)
