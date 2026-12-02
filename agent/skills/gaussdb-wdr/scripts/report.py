"""Render the WDR evidence pack (the `wdr collect` output) — port of report.go.

Fixed ## sections so the skill can parse it deterministically.
markdown 里另有「本行知识库参照」小节(按发现检索本行知识库,失败降级成「未接入」,见 common/kbsection.py)。

2026-12-01 v1.5.5(现场噪音报告 N1):不可用的部分不再逐维打一遍完整原因、Collection Notes 里再打一遍 ——
同一原因合并成「## 无法查询的部分」一段(wdr_degrade.unavailable_md,common/limits 同一口径);各维度那里只留
「不可用（原因见「无法查询的部分」）」。一维都没取到时,整份只给实例级一句话加这一段,不出空的维度小节与发现表。
"""
from __future__ import annotations

import json

import render
import wdr_degrade
import wdr_topsql
from common import kbsection
from model import DIM_TOPSQL, Evidence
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
            f"enable_wdr_snapshot={'on' if w.wdr_enabled else 'off'}\n\n")


def _dim_text(d, sql_texts=None) -> str:
    out = f"## {d.dimension}\n\n"
    if not d.available:
        return out + "> 不可用" + wdr_degrade.UNAVAILABLE_REF + "\n\n"
    if d.headline:
        out += f"{d.headline}\n\n"
    if d.headers and d.rows:
        out += render.table(d.headers, d.rows) + "\n"
    # 表后几行(排除口径、审计那一句,2026-12-01 v1.5.5):放在表格之后,不占标题,一句一行
    out += wdr_topsql.footer_md(d.footer)
    if d.dimension == DIM_TOPSQL:
        # 表里截断了的那几条给全文(2026-12-01 v1.5.6,Harbor A12:截断的文本被按列名猜成不存在的表)
        out += wdr_topsql.fulltext_md(wdr_topsql.cut_texts(d.rows, sql_texts or {}))
    return out


def _findings(ev: Evidence) -> str:
    out = "## Deterministic Findings\n\n"
    if not ev.findings:
        return out + "无（所有维度未越阈值）。\n\n"
    rows = [[f.severity.label(), f.dimension, f.code, f.metric, f.value,
             f.threshold, f.evidence, f.sql_id] for f in ev.findings]
    return out + render.table(["严重度", "维度", "Code", "指标", "值", "阈值", "证据", "sql_id"], rows) + "\n"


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


def render_evidence(ev: Evidence) -> str:
    unavailable = wdr_degrade.unavailable_md(ev.dims, ev.native, getattr(ev, "window_error", ""))
    if wdr_degrade.nothing_collected(ev.dims):
        return (_title(ev) + wdr_degrade.NOTHING_COLLECTED + "\n\n" + _window(ev)
                + wdr_degrade.block(unavailable))
    out = _title(ev) + f"总体状态：{ev.overall.label()}\n\n" + _window(ev)
    out += "".join(_dim_text(d, getattr(ev, "sql_texts", {})) for d in ev.dims)
    out += wdr_degrade.block(unavailable)
    out += _findings(ev)
    # 本行知识库对每条发现怎么说:写 interp.json 的根因与建议时以它为首选依据(引用带 ID)。
    # 只在 collect 的 markdown 里:--format json 的证据包是 render 的输入和大盘存档,形状不变。
    out += kbsection.markdown(ev.findings)
    return out + _collection_notes(ev)
