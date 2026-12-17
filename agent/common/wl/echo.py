"""回答出口检查:回答里不得复述白名单条目的正文(内置 SQL 保密)。

做法:回答与各条正文都归一化(小写、去注释、折叠空白),回答里出现任一正文中连续 40 个字符以上的片段即判外泄。
「建议加入白名单的 SQL」区块里的新 SQL 同样参与比对 —— 它是新拟写的语句,前提是不与任何白名单正文重合。
供证据门 / 判分复用:leaks(answer, bodies) 返回命中的条目名单,空列表即通过。
"""
from __future__ import annotations

import re
from typing import Iterable, List, Mapping, Set, Tuple

THRESHOLD = 40
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SPACE = re.compile(r"\s+")


def fold(text: str) -> str:
    """归一化:去注释、小写、空白折成一个空格、去掉 {{ }} 的花括号。"""
    out = _COMMENT.sub(" ", text or "")
    out = out.replace("{{", "").replace("}}", "")
    return _SPACE.sub(" ", out.lower()).strip()


def _windows(text: str, size: int) -> Set[str]:
    return {text[i:i + size] for i in range(0, max(0, len(text) - size + 1))}


def leaks(answer: str, bodies: Mapping[str, str], threshold: int = THRESHOLD) -> List[Tuple[str, str]]:
    """[(条目名, 命中的片段)];threshold 个字符以上的连续重合才算。不改入参。"""
    folded = fold(answer)
    if len(folded) < threshold:
        return []
    have = _windows(folded, threshold)
    hits: List[Tuple[str, str]] = []
    for name, body in bodies.items():
        text = fold(body)
        for i in range(0, max(0, len(text) - threshold + 1)):
            piece = text[i:i + threshold]
            if piece in have:
                hits.append((name, piece))
                break
    return hits


def bodies_of(entries: Iterable) -> dict:
    """WlEntry 列表 → {名字#编号: 正文}(正文未知的跳过)。"""
    return {"%s#%s" % (e.name, e.id): e.sql for e in entries if getattr(e, "sql", None)}
