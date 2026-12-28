"""潜在根因「还差」一行只放给用户也通顺的话(v1.7.3 rc9,renderer.confirm_gaps 用)。

**为什么要有。** 证据门的退回原话是写给提交判断的人看的:里面有判断字段名(primary_object、*_ids)、取数命令,
还有核对规则自己的说法(「跨对象根因」「没有登记可核对的作用机理」「确证条件」)。confirm_gaps 原先把退回原话
原样放进素材的「还差」一行,写作者照着改写,这些内部说法就进了回答(曾写出「该参数没有登记可核对的作用机理，
不能当跨对象根因来确证」)。

**怎么分。** 退回给提交者的原话一字不动(diagnose 的退回照旧);进素材的只留不带内部用语的部分:
  · 带内部用语的括注整段去掉(多半是给提交者的操作说明);
  · 跨对象的退回(grounding.CROSS_OBJECT 开头,「条件引用了另一个对象的记录（E49 的对象是 实例）：…」)先换成读者
    能懂的缺口:「直接落在这个对象上的读数（现有读数记的是实例）」(v1.7.8;原来引子照留,正文写出了
    「E49 的对象是实例」);
  · 第一个顶层冒号前是引子(「参数变更作根因的证据不全」),后面按顶层「；」切成分句,带内部用语的分句去掉;
    都去掉了只留引子,引子本身也带内部用语的整条不进素材;
  · 不带内部用语的原话原样放进去。
内部用语是数据(INTERNAL):核对规则自己的说法(含「E12 的对象是」这种以台账编号作主语的写法)、判断 JSON 的字段名和
取数命令,不认具体场景。纯函数,只用标准库。
"""
from __future__ import annotations

import re
from typing import List

INTERNAL = re.compile(r"跨对象根因|登记(?:可核对)?的?作用机理|作用机理登记|证据门|确证条件|条件引用了另一个对象"
                      r"|(?<![0-9A-Za-z_])E\d{1,4}\s*的?对象是"
                      r"|(?<![A-Za-z_])(?:(?:exists|time_match|magnitude|chain_closed|evidence|root_cause)_ids?"
                      r"|primary_object|db_mechanism|confirm_check)(?![A-Za-z_])"
                      r"|(?<![A-Za-z])record\s+gaussdb|(?<![\w-])--[a-z]")
_NOTE = re.compile(r"[（(][^（）()]*[）)]")
# 跨对象退回的引子(与 grounding.CROSS_OBJECT 同一句;这里不 import grounding,免得纯函数带上整个证据门)
_CROSS = re.compile(r"条件引用了另一个对象的记录(?:[（(][ \t]*E\d{1,4}[ \t]*的对象是[ \t]*([^（）()]+?)[ \t]*[）)])?")
CROSS_GAP = "直接落在这个对象上的读数"
CROSS_NOTE = "（现有读数记的是%s）"
_OPEN, _CLOSE = "（(「", "）)」"


def _top_parts(text: str, sep: str) -> List[str]:
    """按不在括号、引号里的分隔符切开。"""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        if char in _OPEN:
            depth += 1
        elif char in _CLOSE:
            depth = max(depth - 1, 0)
        elif char == sep and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def public(detail: str) -> str:
    """一条退回原话里能放进素材的部分;整条都是写给提交者的话时为空串。"""
    text = _CROSS.sub(lambda m: CROSS_GAP + (CROSS_NOTE % m.group(1) if m.group(1) else ""), str(detail or ""))
    if not INTERNAL.search(text):
        return text
    text = _NOTE.sub(lambda m: "" if INTERNAL.search(m.group(0)) else m.group(0), text)
    head, *rest = _top_parts(text, "：")
    lead, body = (head.strip(), "：".join(rest)) if rest else ("", head)
    kept = [part.strip() for part in _top_parts(body, "；") if part.strip() and not INTERNAL.search(part)]
    if INTERNAL.search(lead):
        lead = ""
    return "：".join(part for part in (lead, "；".join(kept)) if part)
