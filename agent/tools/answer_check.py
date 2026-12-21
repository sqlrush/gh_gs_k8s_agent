#!/usr/bin/env python3
"""回答格式检查:一份回答是否照「回答模板」写(2026-10-26 回答模板化;评估用,不进现场环境)。

    python3 tools/answer_check.py --kind health  --file answer.md
    python3 tools/answer_check.py --kind qa      < answer.md
    kind: health | fault | sqltune | proctune | explain | ranking | qa | wdr

模板靠提示词执行,模型偶尔会漏段、并段、把出处写回旧格式 —— 这里在回归评估里把它们抓出来。只看格式,
不判断内容对不对(内容由人评审);引用编号在不在库里交给 `kb.py cite-check`。有 ✗ 退出 1。

另有三条「视角」检查(2026-11-05 行方要求站在应用 / 运维 DBA 角度):不出现「数据库缺陷、打补丁、找厂商」这类说法
(v1.7.3 起同一句点名了知识库已知缺陷编号 KD-NNNN 的,归为缺陷不算违规,见 common/red_lines.md「已知缺陷」);
诊断类回答里建议修改的参数都在允许清单里、按本类写法写(common/guc_policy.py);根因段落到业务对象
(sql_id、pid、sessionid、应用、表),或明说「尚未定位到引起它的业务」。
"""
from __future__ import annotations

import argparse
import pathlib
import re
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common import guc_policy  # noqa: E402
from common.kb import citestyle  # noqa: E402

# 各类回答的段落(按顺序)。每段给几种可接受的写法,命中其一即可。
SECTIONS = {
    "health": (("现象",), ("根因和证据链", "根因与证据链"), ("解决方案",), ("总结和结论", "总结")),
    "fault": (("现象",), ("根因",), ("解决方案",), ("总结",)),
    "sqltune": (("现状与趋势",), ("SQL 文本和执行计划解读", "执行计划解读"), ("怎么优化",), ("总结",)),
    "proctune": (("存储过程与热点解读", "热点解读"), ("怎么优化",), ("总结",)),
    "explain": (("一句话结论",), ("执行计划",), ("计划走查",)),
    "ranking": (("榜单",), ("为什么排上来",), ("建议下一步",)),
    "qa": (("解答正文",), ("举例说明",), ("引申和拓展", "引申与拓展")),
    "wdr": (("负载画像",), ("问题与元凶",), ("解决方案",), ("总结和结论",), ("附录",)),
}
STATUS_BAND = {"health": "总体状态", "fault": "总体状态", "wdr": "总体状态", "sqltune": "结论", "proctune": "结论"}
BOTH_VIEWS = ("health", "fault", "sqltune", "wdr")
FORBIDDEN_IN_DIAGNOSIS = ("根据知识库", "知识库显示", "知识库检索", "本行知识库参照")
_FOLLOWUP = re.compile(r"需要(就|我|了解|看|对|把).{0,60}?[吗么][?？]")
_FONT = re.compile(r"<font color=(#[0-9a-fA-F]{6})>(.*?)</font>", re.S)
_AFTER = re.compile(r"\s{0,2}[(（]\s*引用自\s*([^)）]*?)\s+([A-Z][^\s,，;;:：、。)）]*)")
_INSIDE = re.compile(r"[(（]\s*引用自\s*([^)）]*?)\s+([A-Z][^\s,，;;:：、。)）]*)[^)）]*[)）]\s*$")
_HEADING = re.compile(r"^\s*(#{1,6}\s|\*\*|[①②③④⑤])")
# 站在数据库产品开发人员角度的说法:归为数据库缺陷、打补丁、升级版本、找厂商改、讲源码
PERSPECTIVE_BANNED = ("内核缺陷", "数据库缺陷", "产品缺陷", "内核bug", "内核 bug", "数据库bug", "数据库 bug", "打补丁",
                      "热补丁", "升级内核", "升级数据库版本", "联系厂商", "找厂商", "内核源码", "源码实现")
# 已知缺陷例外:同一句里点名了知识库缺陷编号,归为缺陷的说法不算违规(补丁、找厂商仍算)
_DEFECT_WORDS = ("内核缺陷", "数据库缺陷", "产品缺陷")
_KD_ID = re.compile(r"KD-\d{4}")
_SENTENCE_END = re.compile(r"[。！？!?;；\n]")
DIAGNOSIS = ("health", "fault", "sqltune", "proctune", "explain", "ranking", "wdr")
ROOT_SECTION = {"health": ("根因和证据链", "根因与证据链"), "fault": ("根因",), "wdr": ("问题与元凶",)}
# 「应用视角:」是段内标签,不算业务对象;应用要带名字(应用 xxx、应用「xxx」、application_name)
_BUSINESS = re.compile(r"sql_id|unique_sql_id|SQL ?ID|sqlid|\bpid\b|sessionid|会话\s*\d|应用(名)?\s*[「“\"'`]|应用名|"
                       r"应用\s*[A-Za-z0-9_\-]{2,}|application|"
                       r"(?<![\w.])[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_$]*(?![\w(])|尚未定位到引起它的业务", re.I)


@dataclass(frozen=True)
class Check:
    ok: bool
    name: str
    detail: str = ""


def _heading_lines(text: str) -> List[Tuple[int, str]]:
    out, pos = [], 0
    for line in text.splitlines(keepends=True):
        if _HEADING.match(line):
            out.append((pos, line))
        pos += len(line)
    return out


def check_sections(text: str, kind: str) -> Check:
    heads = _heading_lines(text)
    found: List[int] = []
    for alts in SECTIONS[kind]:
        hit = next((p for p, line in heads if any(a in line for a in alts)), None)
        if hit is None:
            return Check(False, "段落", "缺「%s」" % alts[0])
        found.append(hit)
    if found != sorted(found):
        return Check(False, "段落", "顺序不对:应为 " + " → ".join(a[0] for a in SECTIONS[kind]))
    return Check(True, "段落", " → ".join(a[0] for a in SECTIONS[kind]))


def check_opening(text: str, kind: str) -> Optional[Check]:
    if kind == "qa":
        first = next((line for line in text.splitlines() if line.strip()), "")
        ok = "解答来源" in first
        return Check(ok, "开头", "第一行是解答来源" if ok else "第一行不是「解答来源」")
    band = STATUS_BAND.get(kind)
    if not band:
        return None
    head = text[: max(400, len(text) // 4)]
    return Check(band in head, "开头", ("开头有%s" % band) if band in head else "开头没有「%s」" % band)


def check_followup(text: str, kind: str = "") -> Check:
    if kind == "wdr" and "## ④" in text:            # WDR 的展开提议在第 ④ 段,后面还有很长的附录
        end = text.find("## 附录")
        tail = text[text.index("## ④"):end if end > 0 else len(text)]
    else:
        tail = text[-max(600, len(text) // 5):]
    ok = bool(_FOLLOWUP.search(tail))
    return Check(ok, "展开提议", "结尾有「需要就 … 吗?」" if ok else "结尾没有展开提议")


def check_views(text: str, kind: str) -> Optional[Check]:
    if kind not in BOTH_VIEWS:
        return None
    a, m = text.count("应用视角"), text.count("数据库机制")
    return Check(a > 0 and m > 0, "两种读者", "应用视角 %d 处、数据库机制 %d 处" % (a, m))


def citation_checks(text: str, kind: str) -> List[Check]:
    out: List[Check] = []
    if "〔" in text and re.search(r"〔(规范|案例|手册|缺陷|基线|产品文档|Wiki|画像|修正)\s", text):
        out.append(Check(False, "引用写法", "还在用旧写法〔类型 ID〕"))
    if "本行无先例" in text:
        out.append(Check(False, "兜底说法", "旧兜底说法「本行无先例」,应为「知识库中未找到相关内容…」"))
    if kind != "qa":
        bad = [w for w in FORBIDDEN_IN_DIAGNOSIS if w in text]
        if bad:
            out.append(Check(False, "不特意声明来源", "出现了 " + "、".join(bad)))
    spans = list(_FONT.finditer(text))
    no_src, wrong = [], []
    for sp in spans:
        m = _AFTER.match(text, sp.end()) or _INSIDE.search(sp.group(2))   # 括号写进了标签里也认(只是括号也上了色)
        if m is None:
            if kind != "qa":                      # 知识问答的出处在第一行,句后可以不带括号
                no_src.append(sp.group(2)[:20])
            continue
        lib, tok = m.group(1).strip(), m.group(2)
        found = citestyle.library_for(tok)
        if found is None:
            continue
        if found[0] != lib:
            wrong.append("%s 写成了「%s」(应为%s)" % (tok, lib, found[0]))
        if found[1].lower() != sp.group(1).lower():
            wrong.append("%s 的颜色应为 %s" % (tok, found[1]))
    if no_src:
        hint = ";出处括号被包进了反引号(显示成代码),括号要写成普通文字" if re.search(r"</font>\s*`[(（]\s*引用自", text) else ""
        out.append(Check(False, "出处括号", "%d 处上色的句子后面没有「(引用自 …)」%s:%s" % (len(no_src), hint, ";".join(no_src[:3]))))
    if wrong:
        out.append(Check(False, "库名与颜色", ";".join(wrong[:5])))
    if spans and not no_src and not wrong:
        out.append(Check(True, "引用", "%d 处上色引用,出处与颜色都对" % len(spans)))
    return out


def _section(text: str, names: Sequence[str]) -> str:
    """从标题含 names 之一的那一段到下一个段落标题(① ② ③ ④ 或 #)之间的正文。"""
    heads = _heading_lines(text)
    for i, (pos, line) in enumerate(heads):
        if any(n in line for n in names):
            end = next((p for p, l in heads[i + 1:] if re.match(r"^\s*(#{1,6}\s|\*\*)?\s*[①②③④⑤]", l)), len(text))
            return text[pos:end]
    return ""


_DENIED = re.compile(r"(不是|并非|也不是|不属于|而非|排除|不建议|不要|无需|不必|没有必要)[^。;；\n]{0,10}$")


def _sentence(text: str, i: int) -> str:
    starts = [m.end() for m in _SENTENCE_END.finditer(text, 0, i)]
    end = _SENTENCE_END.search(text, i)
    return text[(starts[-1] if starts else 0):(end.start() if end else len(text))]


def _said(text: str, phrase: str) -> bool:
    """说了这个说法(否定的不算:「不是内核 bug」「不建议据此打补丁」恰恰是对的说法;
    归为缺陷的说法同一句点名了 KD-NNNN 也不算——那是知识库登记过的已知缺陷)。"""
    low, p = text.lower(), phrase.lower()
    i = low.find(p)
    while i >= 0:
        named = phrase in _DEFECT_WORDS and _KD_ID.search(_sentence(text, i))
        if not named and not _DENIED.search(low[max(0, i - 16):i]):
            return True
        i = low.find(p, i + 1)
    return False


def perspective_checks(text: str, kind: str) -> List[Check]:
    """视角三条:说法、参数、根因落到业务。"""
    said = [w for w in PERSPECTIVE_BANNED if _said(text, w)]
    out = [Check(not said, "视角:说法", "出现了 " + "、".join(said) if said else "没有归为数据库缺陷 / 打补丁 / 找厂商的说法")]
    if kind in DIAGNOSIS:
        bad = guc_policy.violations(text)
        out.append(Check(not bad, "视角:参数", ";".join("%s:%s" % (n, why) for n, _s, why in bad[:4]) if bad
                         else "建议的参数都在允许清单里"))
    if kind in ROOT_SECTION:
        sec = _section(text, ROOT_SECTION[kind])
        ok = bool(sec) and bool(_BUSINESS.search(sec))
        out.append(Check(ok, "视角:根因落到业务", "根因里有业务对象" if ok else
                         "根因只停在指标,没有 SQL / 会话 / 应用 / 表,也没写「尚未定位到引起它的业务」"))
    return out


def perspective(text: str, kind: str) -> Check:
    """视角三条合成一项(验收评分用:一题一项,不改变其它格式项的权重分配之外的东西)。"""
    bad = [c for c in perspective_checks(text, kind) if not c.ok]
    return Check(not bad, "视角", ";".join("%s(%s)" % (c.name, c.detail) for c in bad) or "应用 / 运维 DBA 视角")


def check(text: str, kind: str) -> List[Check]:
    if kind not in SECTIONS:
        raise ValueError("kind 只能是 %s" % " / ".join(SECTIONS))
    checks = [check_sections(text, kind), check_opening(text, kind), check_followup(text, kind), check_views(text, kind)]
    return [c for c in checks if c is not None] + citation_checks(text, kind) + perspective_checks(text, kind)


def render(checks: Sequence[Check]) -> str:
    lines = ["%s %s:%s" % ("✓" if c.ok else "✗", c.name, c.detail) for c in checks]
    bad = sum(1 for c in checks if not c.ok)
    return "\n".join(lines + ["合计 %d 项,%d 项不合格" % (len(checks), bad)])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kind", required=True, choices=sorted(SECTIONS))
    ap.add_argument("--file")
    args = ap.parse_args(argv)
    text = pathlib.Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    checks = check(text, args.kind)
    print(render(checks))
    return 1 if any(not c.ok for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
