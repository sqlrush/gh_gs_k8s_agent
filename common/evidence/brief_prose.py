"""巡检档写作素材:处置要素与潜在根因的缺口写成能直接读的句子(v1.7.0)。

诊断素材里处置写成「执行人=应用侧」「审批状态=需要且待审批」「复查要点=…」这类字段,潜在根因写「还差什么才能确证
(提交者):…」。巡检正文是模型一次写成的,常把这些字段原样搬进正文(「(审批需要且待审批)」「做完复查:」),读起来
像填表。巡检台账上把同一批信息改写成句子:做法、对象、谁来做、审批、理由、复查、风险、出处一样不少,只是不带「键=值」。
只用于巡检台账(renderer 在 ledger.is_inspect 时调用);诊断素材原样不变。纯函数,不读写文件。
"""
from __future__ import annotations

import re
from typing import Dict, List, Sequence

_FIELD = re.compile(r"^  (动作要点|针对根因|处置类别|执行人|目标对象|审批状态|选择理由|复查要点|适用条件|代价与风险|风险说明|回退|"
                    r"实施方式|所据记录|知识库出处|前置要求|对象|影响)=(.*)$", re.S)
_APPROVAL = {"需要且待审批": "执行前要走审批", "需要且已取得": "已取得针对这一步的审批", "不需要": "",
             "已被驳回": "审批已被驳回，不能执行"}
MISSING = "  还差什么才能确证（提交者）："
GAPS = "  证据门核对未齐的确证条件："
MANUAL_RULE = "- 处置里写着「需人工执行」的，正文里原样写出「需人工执行」，不改成别的说法，也不省略。"
NO_LABELS = ("- 处置的执行人、审批、复查、风险，以及潜在根因还差什么，都融进句子里写，不加「执行人：」「复查：」「还差：」"
             "这类标签。")
# 潜在根因骨架要求「实测依据与还差哪项证据」写成缩进子项(结构不变),巡检档点明子项也写成句子,免得与上一句读着打架
_SUB_ITEMS = "写成这一条下缩进的子项，不另起编号"
_SUB_ITEMS_PROSE = "写成这一条下缩进的子项（子项写成完整的句子，不加「依据：」「还差：」这类标签），不另起编号"


def _plain(value: str) -> str:
    """「a\n    · b」→「a，b」,去掉末尾句号。"""
    parts = [p.strip() for p in re.split(r"\n\s*·\s*", value.strip()) if p.strip()]
    return "，".join(parts).rstrip("。；;，,")


def _sentences(fields: Dict[str, str]) -> List[str]:
    out: List[str] = []
    say = lambda text: out.append("  " + text + "。")   # noqa: E731
    if fields.get("对象"):                               # 根因块的对象与影响
        say("涉及的对象是 %s" % _plain(fields["对象"]))
    if fields.get("影响"):
        say("影响是%s" % _plain(fields["影响"]))
    if fields.get("动作要点"):
        say(_plain(fields["动作要点"]))
    if fields.get("针对根因"):
        say("这是针对「%s」的处置" % _plain(fields["针对根因"]))
    if fields.get("目标对象"):
        say("对象是 %s" % _plain(fields["目标对象"]))
    who = [("需人工执行" if fields.get("实施方式") else ""),
           ("由%s负责" % _plain(fields["执行人"]) if fields.get("执行人") else ""),
           ("属于%s" % _plain(fields["处置类别"]) if fields.get("处置类别") else ""),
           _APPROVAL.get(_plain(fields.get("审批状态", "")), "审批情况为%s" % _plain(fields.get("审批状态", "")))
           if fields.get("审批状态") else ""]
    who = [w for w in who if w]
    if who:
        say("这一步" + "，".join(who))
    if fields.get("前置要求"):
        say("做之前，%s" % _plain(fields["前置要求"]))
    if fields.get("选择理由"):
        say("这样做的理由是%s" % _plain(fields["选择理由"]))
    if fields.get("适用条件"):
        say("前提是%s" % _plain(fields["适用条件"]))
    if fields.get("复查要点"):
        say("做完后，%s" % _plain(fields["复查要点"]))
    for key in ("代价与风险", "风险说明"):
        if fields.get(key):
            say("要注意%s" % _plain(fields[key]))
    if fields.get("回退"):
        say("需要撤回时，%s" % _plain(fields["回退"]))
    if fields.get("知识库出处"):
        say("出自%s" % _plain(fields["知识库出处"]))
    if fields.get("所据记录"):
        say("依据的实测是 %s" % _plain(fields["所据记录"]))
    return out


def naturalize(lines: Sequence[str]) -> List[str]:
    """把素材里连续的「  键=值」处置字段、根因块的对象与影响改写成句子;潜在根因的缺口两行也改写。其余行原样。"""
    out: List[str] = []
    fields: Dict[str, str] = {}

    def flush() -> None:
        if fields:
            out.extend(_sentences(fields))
            fields.clear()

    for line in lines:
        hit = _FIELD.match(line) if isinstance(line, str) else None
        if hit:
            fields[hit[1]] = hit[2]
            continue
        flush()
        if isinstance(line, str) and line.startswith(MISSING):
            out.append("  要确证这个原因，提交者交代还差的是%s。" % _plain(line[len(MISSING):]))
        elif isinstance(line, str) and line.startswith(GAPS):
            out.append("  证据门核对下来，还没齐的确证条件是%s。" % _plain(line[len(GAPS):]))
        else:
            out.append(line)
    flush()
    return out


def rules(instructions: Sequence[str]) -> List[str]:
    """巡检写作要求:「实施方式=需人工执行」那条换成按句子写的说法,潜在根因的缩进子项写成句子,并要求不加标签。"""
    from .relayed_facts import MANUAL_RULE as FIELD_RULE

    def rule(line):
        if line == FIELD_RULE:
            return MANUAL_RULE
        return line.replace(_SUB_ITEMS, _SUB_ITEMS_PROSE) if isinstance(line, str) else line

    out = [rule(line) for line in instructions]
    return out + ([NO_LABELS] if NO_LABELS not in out else [])
