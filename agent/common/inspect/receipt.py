"""巡检首诊回执(start 的输出):在诊断首诊回执前面加一段巡检头。

巡检头说清:级别、七槽填充、告警核实、推断起点、健康检查(日检)、平台发现、查不了的部分、触发方说法(待核实)、
下一步命令。
后半段沿用诊断首诊回执(候选原因、竞争假设、照抄即可执行的 record / detail / plan-branch / render 命令与提交块),
命令里的脚本路径换成本技能的 inspect.py —— 子命令由 inspect.py 转交诊断脚本执行,巡检会话不直接调诊断技能。
长度纪律与诊断回执一致:巡检头有上限,后半段按诊断回执自己的预算截断。
"""
from __future__ import annotations

import dataclasses
import re
import shlex
from typing import Any, Dict, List, Optional, Sequence, Tuple

HEAD_MAX_BYTES = 4200                 # 日检多一段健康检查(关键健康数字与发现)、平台发现多列关键读数,比原来的 2400 放宽
PLATFORM_LINE_CHARS = 180             # 平台发现每条截到这么多字(全文在台账里,detail --source platform 看)
ATTRIBUTION_PREFIX = "程序对齐的库外负荷归因"   # 口径不一致时合成的归因记录(flow.ATTRIBUTION_LINE)整条保留,不截
PLATFORM_MIN_LINES = 4                # 平台发现至少列这么多条(变化记录、存储空间、可恢复时间段、备份),回执超长先截别的部分
VERDICT_WORDS = {"confirmed": "属实（confirmed）", "recovered": "曾经发生、此刻已恢复（recovered）",
                 "not_reproduced": "本次没有复现（not_reproduced）", "metric_mismatch": "指标口径对不上（metric_mismatch）",
                 "n/a": "没有结论（n/a）"}          # 巡检头上限;超了先截平台发现与查不了的部分的条数
MAX_LINES_PER_PART = 8
TITLE = "## 巡检首诊回执"
HEALTH_TITLE = "健康检查（start 已跑完整体检、结果已在台账，不用再 record gaussdb-health；正文报出关键健康数字并带编号）"
HEALTH_DONE = "已跑整体体检：%s–%s 共 %d 条"
MEMORY_TITLE = ("内存分析（动态内存过了告警档，start 已补跑 memanalyze snapshot、结果已在台账；"
                "正文写清内存落在哪个上下文、占了多少）")
HEALTH_MISSING = ("体检这次没跑成（原因见「查不了的部分」）：先补 record -- gaussdb-health，"
                  "没有体检实测不能下「健康」的结论")
_CODE = re.compile(r"发现 ([A-Z][A-Z0-9_]+)")
# 诊断首诊回执里写给诊断会话的两样,巡检会话照做会被拒(不派子代理、不直接调诊断脚本),改成巡检的说法
FANOUT_LINE = ("同一步用 task 工具为每个分支指定 subagent_type=gsdb-worker，各自执行对应命令。"
               "回包随 render 的 branch_results 提交。")
INSPECT_FANOUT = ("巡检会话不派子代理：下面的分支按顺序自己执行（诊断脚本的命令已换成 inspect.py）；"
                  "其他技能直接跑看不进台账，要引用就改用 inspect.py record -- <技能> <参数> 记进台账。")
DIAGNOSE_PATHS = ("$GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py", "${GSDB_SKILLS_DIR}/gaussdb-diagnose/scripts/diagnose.py")


@dataclasses.dataclass(frozen=True)
class Head:
    instance: str
    db: str
    role: str
    version: str
    level: str
    level_reason: str
    limit_s: float
    cutoff_s: float
    elapsed_s: float
    slot_line: str
    work: str
    ledger_path: str
    handle: str
    script_path: str
    verdict: str = ""                     # 空:本次没有告警,不核实
    verdict_basis: str = ""
    onset: str = ""
    window: str = ""
    findings: Tuple[str, ...] = ()
    unchecked: Tuple[str, ...] = ()
    claims: Tuple[str, ...] = ()
    notes: Tuple[str, ...] = ()
    health: Tuple[str, ...] = ()          # 日检的健康检查一段(flow._health_lines);不是日检为空
    memory: Tuple[str, ...] = ()          # 动态内存挤占时补跑的内存分析(mem_round.context_lines);没跑为空


def finding_lines(ledger: Any, ids: Sequence[str]) -> Tuple[str, ...]:
    """体检发现按代码归并成一行:「发现：ARCHIVE_LAG（E20）、STORAGE_LARGE（E21、E22）」;没有发现为空。"""
    by_code: Dict[str, List[str]] = {}
    by_id = ledger.by_id()
    for eid in ids:
        m = _CODE.search(str(getattr(by_id.get(eid), "summary", "") or ""))
        if m:
            by_code.setdefault(m.group(1), []).append(eid)
    if not by_code:
        return ("体检没有发现越过阈值的项",)
    return ("发现：" + "、".join("%s（%s）" % (code, "、".join(ids_)) for code, ids_ in by_code.items()),)


def _bullets(title: str, lines: Sequence[str], limit: int, empty: str = "", more_hint: str = "见台账") -> list:
    if not lines and not empty:
        return []
    shown = ["- " + ln for ln in lines[:limit]] or ["- " + empty]
    more = len(lines) - limit
    return ["", "### " + title, *shown, *(["- 另有 %d 条，%s" % (more, more_hint)] if more > 0 else [])]


def _clip(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1] + "…"


def _detail_hint(source: str) -> str:
    return "全文与其余条目用 detail 加 --source %s 看（--session、--ledger 与下一步的命令相同）" % source


def _object_line(h: Head) -> str:
    bits = "，".join(b for b in (h.role, h.version) if b)
    return "- 实例：%s / 库 %s%s" % (h.instance, h.db or "未指定", "（%s）" % bits if bits else "")


def _next_steps(h: Head) -> list:
    py = "python3 %s" % shlex.quote(h.script_path)
    ledger, session = shlex.quote(h.ledger_path), shlex.quote(h.handle)
    return [
        "", "### 下一步（按顺序做，全程不向现场提问）",
        "1. 针对下面的候选原因和竞争假设做区分性取证，每次只取能把一个假设和其他假设分开的证据：",
        "   `%s record --ledger %s --session %s --why \"<为什么取这一项>\" -- <技能> <参数>`" % (py, ledger, session),
        "2. 取证后跑充分性检查，按它列出的缺口补采（最多两轮）：`%s check`" % py,
        "3. 提交判断：check 输出的末尾是按台账预填好、已在本地过了证据门的提交块（健康发现、候选、归因都已填好编号），"
        "照抄执行即可；不要读源码、不要先写文件，判断 JSON 直接写在命令后的 <<'JSON' 输入块里。"
        "第一次会返回同行复核清单，自检后加 --peer-reviewed 重交；通过后自动定级并给出状态注释。",
        "4. 到取证截止线（第 %.0f 秒）还没确证的，写成潜在根因或「待人工确认」，不再取证。" % h.cutoff_s,
    ]


def _head_lines(h: Head, limit: int) -> list:
    lines = [TITLE, _object_line(h),
             "- 级别：%s（%s）" % (h.level, h.level_reason),
             "- 时限：%.0f 秒，取证截止在第 %.0f 秒，已用 %.0f 秒" % (h.limit_s, h.cutoff_s, h.elapsed_s),
             "- 信息槽：%s（✔ 本次实测，△ 只有触发方说法，✘ 空）" % h.slot_line]
    if h.verdict:
        word = VERDICT_WORDS.get(h.verdict, h.verdict)
        lines.append("- 告警核实：%s%s" % (word, "，" + h.verdict_basis if h.verdict_basis else ""))
    if h.window:
        lines.append("- 时间窗：%s" % h.window)
    if h.onset:
        lines.append("- 推断起点：%s" % h.onset)
    lines += ["- 台账：%s" % h.ledger_path, "- 工作目录：%s" % h.work, *("- " + n for n in h.notes)]
    lines += _bullets(HEALTH_TITLE, h.health, MAX_LINES_PER_PART)      # 关键健康数字不随长度截短,截别的部分
    lines += _bullets(MEMORY_TITLE, h.memory, MAX_LINES_PER_PART)
    lines += _bullets("平台发现（管控接口实测；正文引用时数字照抄并注明接口）",
                      [f if f.startswith(ATTRIBUTION_PREFIX) else _clip(f, PLATFORM_LINE_CHARS) for f in h.findings],
                      max(limit, PLATFORM_MIN_LINES), "管控接口本次没有取到数据", _detail_hint("platform"))
    lines += _bullets("查不了的部分（正文要逐项写明）", h.unchecked, limit)
    lines += _bullets("触发方说法（待核实，不能当证据）", h.claims, limit)
    return lines + _next_steps(h)


def head_text(h: Head) -> str:
    for limit in (MAX_LINES_PER_PART, 5, 3, 1):
        text = "\n".join(_head_lines(h, limit)) + "\n"
        if len(text.encode("utf-8")) <= HEAD_MAX_BYTES:
            return text
    return text


def for_inspection(text: str, script_path: str) -> str:
    """诊断首诊回执改成巡检会话能照做的:派子代理的说法换掉,直接调诊断脚本的命令换成 inspect.py。"""
    out = (text or "").replace(FANOUT_LINE, INSPECT_FANOUT)
    for path in DIAGNOSE_PATHS:
        out = out.replace(path, script_path)
    return out


def triage_part(pack: Optional[Any], ledger: Any, h: Head) -> str:
    """诊断首诊回执的后半段;首诊没做成时只给提交块(按台账现有事实提交)。"""
    from ..triage import summary as tsummary
    if pack is not None:
        stdout, _block = tsummary.triage_stdout_parts(pack, h.ledger_path, session_handle=h.handle,
                                                      script_path=h.script_path)
        return for_inspection(stdout, h.script_path)
    return "台账文件：%s\n" % h.ledger_path + tsummary.ledger_submission(
        ledger, h.ledger_path, h.handle, (), script_path=h.script_path, pending=())


def render(h: Head, pack: Optional[Any], ledger: Any) -> str:
    return head_text(h) + "\n" + triage_part(pack, ledger, h)
