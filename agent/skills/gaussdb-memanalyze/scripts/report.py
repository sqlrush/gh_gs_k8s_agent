"""Report rendering (pure — no DB, no judgement).

The capability probe goes first, on purpose: before reading a single number the
user must know which layers had data and which were blind, and why.

唯一读外部的是 markdown 里的「本行知识库参照」小节(读知识库文件 / 索引,不连业务库;
失败只降级成「未接入」,见 common/kbsection.py)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json

import capability
import render
from common import kbsection, limits
from model import (
    DIM_CONFIG, DIM_CONTEXT, DIM_INSTANCE, DIM_OPERATOR, DIM_SESSION, DIM_SQL, LAYER_OF_DIM,
    MemEvidence, Severity,
)

_LAYER_ROWS = (
    ("L1 实例级", DIM_INSTANCE, "instance", None),
    ("L2 上下文", DIM_CONTEXT, "session_ctx", "L2"),
    ("L3 会话级", DIM_SESSION, "session_mem", None),
    ("L4 SQL 级", DIM_SQL, "wlm_session", "L4"),
    ("L5 算子级", DIM_OPERATOR, "wlm_operator", "L5"),
    ("L6 配置面", DIM_CONFIG, None, None),
)


# 每层的状态(2026-12-01,v1.5.5 降噪):现场噪音报告 N4 —— 6 个库的内存分析开头逐层列 ✓ / ✗、
# 采不到的层与「查到了但没有数据」的层在后面各层明细里又各说一遍。改成:有数据的一行、没数据的一行、
# 采不到的按原因合并进「无法查询的部分」;各层明细只展开有数据的层。「没有数据不代表没问题」只说一次。
_OK, _EMPTY, _BLIND = "ok", "empty", "blind"


def _probed_status(ev: MemEvidence, slot, reason_key) -> tuple:
    """这一层本次没有采集结果(watch 只采 L1/L3/L6)时,按能力探测说。"""
    reason = ev.capability.reasons.get(reason_key) if reason_key else None
    vi = ev.catalog.get(slot) if slot else None
    if reason:
        return _BLIND, reason
    if vi is not None and not vi.available:
        return _BLIND, vi.reason
    return _OK, vi.name if vi is not None else "pg_settings"


def _dim_status(d, fallback_source: str) -> tuple:
    """有采集结果时以结果为准(2026-12-01 v1.5.5):L4 / L5 会换来源(SQL 执行历史、按会话的内存上下文、
    排序与哈希连接统计),原来先看能力探测,L4 换来源取到了数据还写「采不到」,同一层前后矛盾。"""
    if not d.available:
        return _BLIND, d.note or "原因不明"
    if not d.rows:
        return _EMPTY, d.note or "无数据"
    return _OK, d.source or fallback_source


def _layer_status(ev: MemEvidence) -> list:
    """[(层名, 状态, 说明)],按 L1–L6 顺序。说明:有数据 = 数据来源;没数据 / 采不到 = 原因。"""
    by_dim = {d.dimension: d for d in ev.dims}
    out = []
    for label, dim, slot, reason_key in _LAYER_ROWS:
        d = by_dim.get(dim)
        if d is None and ev.mode == "watch":
            continue                # watch 只采 L1 / L3 / L6:没采的层不列,免得把没去采的层说成「采不到」或「有数据」
        if d is None:
            status = _probed_status(ev, slot, reason_key)
        else:
            vi = ev.catalog.get(slot) if slot else None
            status = _dim_status(d, vi.name if vi is not None and vi.name else "pg_settings")
        out.append((label, status[0], status[1]))
    return out


def _capability_block(ev: MemEvidence) -> str:
    layers = _layer_status(ev)
    ok = ["%s（%s）" % (label, why) for label, st, why in layers if st == _OK]
    empty = ["%s（%s）" % (label, why) for label, st, why in layers if st == _EMPTY]
    blind = [(label, why) for label, st, why in layers if st == _BLIND]
    lines = ["## 能力与视图探测", "", "- 有数据：" + ("、".join(ok) if ok else "无")]
    if empty:
        lines.append("- 查到了但没有数据：" + "、".join(empty))
    if blind:
        lines.append("- 采不到：%s（原因见「无法查询的部分」）" % "、".join(label for label, _w in blind))
    if empty or blind:
        lines += ["", "> 没有数据、采不到的层**不代表那一层没有问题**。"]
    return "\n".join(lines) + "\n" + limits.unavailable_section(blind, total=len(layers))


def _findings_block(ev: MemEvidence) -> str:
    findings = sorted(ev.findings, key=lambda f: -int(f.severity))
    if not findings:
        return "## Deterministic Findings\n\n未发现越过阈值的内存问题。\n"

    body = [[f.severity.label(), f.dimension, f.metric, f.value,
             f.threshold] for f in findings]
    out = ["## Deterministic Findings", "",
           render.table(["级别", "层", "指标", "实测值", "阈值"], body), ""]
    for f in findings:
        out.append(f"- **{f.metric}**（{f.severity.label()}）：{f.evidence}")
    return "\n".join(out) + "\n"


def _extra_block(d) -> str:
    """L1–L6 之外的节(history 的时段回看):不在「能力与视图探测」里,没数据、取不到都在本节自己说清。"""
    out = [f"## {d.dimension}", ""]
    if not d.available:
        return "\n".join(out + ["> 取不到：%s\n" % (d.note or "原因不明")])
    if d.headline:
        out.append(d.headline + "\n")
    if d.note:
        out.append(f"> {d.note}\n")
    if d.headers and d.rows:
        out.append(render.table(d.headers, [[str(c) for c in r] for r in d.rows]))
    return "\n".join(out)


def _dim_block(d) -> str:
    """只展开有数据的层;不可用、没数据的层已经在「能力与视图探测」里合并说过,这里不再各说一遍。"""
    if d.dimension not in LAYER_OF_DIM:
        return _extra_block(d)
    if not d.available or not d.rows:
        return ""
    out = [f"## {d.dimension}", ""]
    if d.headline:
        out.append(d.headline + "\n")
    if d.note:                      # 口径 / 换了来源的说明
        out.append(f"> {d.note}\n")
    if d.headers:
        out.append(render.table(d.headers, [[str(c) for c in r] for r in d.rows]))
    return "\n".join(out)


def _tracking_appendix(ev: MemEvidence) -> str:
    """WLM 算子级因参数取值没有数据时,在报告最后说一次事实与边界(2026-12-01 v1.5.5)。

    现场反馈:回答把「resource_track_level 改成 operator、风险低」当首要建议;而生产参数固定,开了也只记代价超过
    resource_track_cost 的语句,存储层、共享缓存这类非算子内存(如 StorageTopMemoryContext)它根本记不到。
    所以只陈述事实、放在最后,参数按 common/guc_policy 的口径交 DBA 按配置基线评估,不作为处置。"""
    l5 = next((d for d in ev.dims if d.dimension == DIM_OPERATOR), None)
    facts = capability.param_facts(ev.capability, historical=ev.mode == "history") if l5 is not None else ()
    if not facts:
        return ""
    cost = ev.capability.gucs.get("resource_track_cost") or "?（没读到）"
    if l5.available and l5.rows:
        alt = "上面「%s」一节的数据来源是「%s」，不依赖这些参数。" % (DIM_OPERATOR, l5.source or "其他来源")
    else:
        alt = "按会话的内存上下文、SQL 的排序与哈希连接统计这次也没取到（见「无法查询的部分」）。"
    lines = ["## 附：算子级资源跟踪的边界（不作为这次的处置）", ""]
    lines += ["- 本实例 %s。" % fact for fact in facts]
    lines += ["- 即使打开算子级资源跟踪，也只记录代价超过 resource_track_cost（本实例 = %s）的语句；"
              "存储层、元数据缓存、共享内存这类非算子内存（例如 StorageTopMemoryContext）它记不到。" % cost,
              "- " + alt + "参数是否调整属于配置基线，请 DBA 按配置基线评估。"]
    return "\n".join(lines) + "\n"


def render_markdown(ev: MemEvidence) -> str:
    parts = [
        f"# 动态内存分析（{ev.mode}）\n",
        f"- 连接：`{ev.conn}`",
        f"- 范围：{ev.target}",
        f"- 总体：{ev.overall.label()}\n",
    ]
    if ev.notes:
        parts.append("\n".join(f"> 注：{n}" for n in ev.notes) + "\n")
    parts.append(_capability_block(ev))
    parts.append(_findings_block(ev))
    # 本行知识库对每条发现怎么说 —— 紧跟在确定性发现之后、各层明细之前(与 health 同一位置):
    # 处置建议以本行先例为首选依据,不能让读者看完通用分析再想起它。JSON 输出不带(形状不变)。
    parts.append(kbsection.markdown(ev.findings))
    parts += [b for b in (_dim_block(d) for d in ev.dims) if b]
    appendix = _tracking_appendix(ev)
    if appendix:
        parts.append(appendix)
    return "\n".join(parts)


def render_json(ev: MemEvidence) -> str:
    return json.dumps(ev.to_dict(), ensure_ascii=False, indent=2)
