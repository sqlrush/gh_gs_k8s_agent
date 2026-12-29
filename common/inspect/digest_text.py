"""压缩结论的文字整理与拼装(v1.7.9):把取材(digest)给的几段拼成一行两句、不超过 120 字。

第一句依次是:所问指标的读数、问题与读数、放得下的同级问题、没取到什么;第二句是处置。各段都带几种长短写法,
放不下时从组合里挑舍得最少的:平台没取到的说明先舍,处置、所问指标、问题依次换短的;问题这一段一定保留,
没有切到所问的业务库这句也尽量留到最后。
文字只来自过了证据门的判断和台账读数;这里再去掉证据编号、IP、平台内部长编号和 SQL 原文 —— 这一行会直接进应用侧的消息。
截短只在小句处断:数字、括号不断开,处置不停在「……后」这种半句上,也不丢掉「不要……」。
"""
from __future__ import annotations

import itertools
import re
from typing import Any, List, Mapping, Sequence, Tuple

LIMIT = 120
_SQL = re.compile(r"\b(?:select|insert|update|delete|merge)\b.+\b(?:from|into|set|where|using)\b"
                  r"|\b(?:alter|drop|create|truncate|grant|revoke)\s+[a-z]|\bselect\s+[\w.]+\s*\(|\bset\s+[\w.]+\s*(?:=|to\b)", re.I)
_PAREN = re.compile(r"[（(](?:[^（）()]|[（(][^（）()]*[）)])*[）)]")
_TAG = re.compile(r"</?[A-Za-z][^<>]*>")
_EVIDENCE = re.compile(r"[（(\[【]\s*E\d+(?:\s*[、,，;；–~-]\s*E?\d+)*\s*[）)\]】]|(?<![A-Za-z0-9_])E\d{1,3}(?![A-Za-z0-9_.])")
_PID = re.compile(r"(?:会话\s*)?(?<![A-Za-z_])pid\s*[=:： ]\s*(\d+)", re.I)
# 平台给备份、节点、实例的内部编号(32 位十六进制加尾缀)与 IP:读这一行的人用不上
_INTERNAL = r"(?:(?<![0-9A-Za-z])[0-9a-f]{28,40}(?:[a-z]{2}\d{2})?(?![0-9A-Za-z])|(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?![\d.]))"
_INTERNAL_GAP = re.compile(r"\s*%s\s*" % _INTERNAL)
_YEAR = re.compile(r"(?<![\d-])\d{4}-(\d{2}-\d{2})(?:[ T](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?)?(?![\d-])")
_ASIDE = re.compile(r"\s*——[^；;。]*")
_CJK = r"\u4e00-\u9fff"
_PUNCT = "，。；：、（）！？"
_CAUTION = re.compile(r"不要|勿|不得|禁止|不能|不可")
_HALF = re.compile(r"(?:之?后|之?前|时|期间|的话)$|^(?:如果?|若|待|当|一旦)")
_PENALTY = {"lead": 4, "asked": 2, "action": 3, "db": 1, "gap": 1}      # 每换短一档扣多少
_DROP = {"asked": 12, "db": 14, "gap": 1}                               # 整段舍掉另扣多少


def _aside(m: "re.Match[str]") -> str:
    """破折号后面的补充说明不要,带「不要……」「须审批」的留下。"""
    said = m.group(0).strip().lstrip("—").strip()
    return "，" + said if _CAUTION.search(said) or "审批" in said else ""


def tidy(text: Any) -> str:
    """一段文字 → 能放进这一行的写法;括注里的 SQL 原文去掉,正文夹着 SQL 的整段不用(返回空串)。"""
    s = " ".join(str(text or "").replace("\x00", "").split())
    s = _PAREN.sub(lambda m: "" if _SQL.search(m.group(0)) else m.group(0), s)
    if not s or _SQL.search(s):
        return ""
    s = _TAG.sub("", s)
    s = re.sub(r"[*`#]", "", s)
    s = _PID.sub(r"会话 \1", _EVIDENCE.sub("", s))
    s = _INTERNAL_GAP.sub(" ", s) if not re.search("[%s]" % _CJK, s) else _INTERNAL_GAP.sub("", s)
    s = _YEAR.sub(lambda m: " ".join(x for x in m.groups() if x), _ASIDE.sub(_aside, s))
    s = s.replace("(", "（").replace(")", "）").replace("<", "＜").replace(">", "＞").replace("。", "；").replace(";", "；")
    s = re.sub(r"(?<=[%s）]),|,(?=[%s（])" % (_CJK, _CJK), "，", s)
    s = re.sub(r"(?<![A-Za-z])dba(?![A-Za-z])", "DBA", s)
    s = re.sub(r"\s*/\s*", "/", s)
    s = re.sub(r"（\s*）", "", s)
    s = re.sub(r"\s*([%s])\s*" % _PUNCT, r"\1", " ".join(s.split()))
    return re.sub(r"[；，]{2,}", "；", s).strip(" " + "，；、：")


def _without_last_parens(text: str) -> str:
    """去掉最后一处括注;括号顺序颠倒、配不成对时原样返回(调用方据此停下)。"""
    end = text.rfind("）")
    depth = 0
    for i in range(end, -1, -1):
        depth += (text[i] == "）") - (text[i] == "（")
        if depth == 0 and i < end:
            head, tail = text[:i], text[end + 1:]
            glued = head and tail and head[-1].isalnum() and tail[0].isalnum() and (head[-1].isascii() != tail[0].isascii())
            return head + (" " if glued else "") + tail
    return text


def _balanced(text: str) -> bool:
    return text.count("（") == text.count("）") and text.count("「") == text.count("」")


def bare(text: str) -> str:
    """去掉全部括注的写法;括注里有「不要……」这类提醒的不去,原样返回。"""
    out = text
    while "（" in out and _balanced(out):
        less = _without_last_parens(out)
        if less == out:
            break
        out = less
    return out if len(_CAUTION.findall(out)) == len(_CAUTION.findall(text)) else text


def shorten(text: str, limit: int, action: bool = False) -> str:
    """缩到 limit 字以内:先去括注,再在小句处断;断不开返回空串。action:处置文字,见模块说明。"""
    while len(text) > limit and "（" in text and _balanced(text):
        less = _without_last_parens(text)
        if less == text:
            break
        if action and len(_CAUTION.findall(less)) < len(_CAUTION.findall(text)):
            return ""
        text = less
    if len(text) <= limit:
        return text
    for i in range(limit, 0, -1):
        head, rest = text[:i], text[i:]
        if text[i] not in "；，" or not _balanced(head):
            continue
        if action and _CAUTION.search(rest):
            return ""
        if not (action and _HALF.search(re.split("[；，]", head)[-1])):
            return head
    return ""


def _texts(digest: Mapping[str, Any], key: str) -> Tuple[str, ...]:
    raw = digest.get(key)
    return tuple(x for x in raw if isinstance(x, str) and x.strip()) if isinstance(raw, (list, tuple)) else ()


def _order(action: str, urgent: bool) -> str:
    head = "建议" if action.startswith("由") else "请"
    return "%s%s%s。" % (head, "立即" if urgent else "", action)


def _best(prefix: str, slots: Mapping[str, Sequence[str]], tail: str, urgent: bool) -> Tuple[List[str], str]:
    """各段长短写法的组合里,放得下的、舍得最少的那个 → (第一句各段, 处置);都放不下返回 ([], "")。"""
    names = tuple(slots)
    best: Tuple[Tuple[int, int], Tuple[str, ...]] = ((1 << 30, 0), ())
    for combo in itertools.product(*(range(len(slots[n])) for n in names)):
        texts = tuple(slots[n][i] for n, i in zip(names, combo))
        parts = [t for t in texts[:-1] if t] + ([tail] if tail else [])
        size = len(prefix + "；".join(parts) + "。" + _order(texts[-1], urgent))
        cost = sum(_PENALTY[n] * i + (_DROP.get(n, 0) if not t and i else 0) for n, i, t in zip(names, combo, texts))
        if size <= LIMIT and (cost, -size) < best[0]:
            best = ((cost, -size), texts)
    return ([t for t in best[1][:-1] if t], best[1][-1]) if best[1] else ([], "")


def compose(digest: Mapping[str, Any], status: Mapping[str, Any], topic_action: str = "") -> str:
    """取材 + 状态 → 一行结论;没有可用内容、或没有进入巡检(繁忙、被拒)时返回空串,由调用方兜底。
    topic_action:没有可用处置、或处置都放不下时用的那条(调用方按主题给)。"""
    kind = status.get("status")
    asked, db, gap = (_texts(digest, k) for k in ("asked", "db", "gap"))
    partial = bool(db or gap or status.get("unchecked") or status.get("needs_human"))
    fallback = bool(status.get("fallback"))
    if kind == "healthy" and not fallback and (asked or db or gap):
        lead = ("已检查范围内未发现异常" if partial else "本次巡检未发现需处理的异常",)
        action: Tuple[str, ...] = ("补核未完成项后再确认整体状态" if partial else "按原计划继续巡检",)
        more: Tuple[str, ...] = ()
        others, prefix = 0, ""
    elif kind in ("issues", "failed"):
        lead, more = _texts(digest, "lead"), _texts(digest, "more")
        action = _texts(digest, "action") or ((topic_action,) if topic_action else ())
        others = digest.get("others") if isinstance(digest.get("others"), int) else 0
        level = str(status.get("top_severity") or "none")
        prefix = (level + "｜" if level != "none" else "") + ("巡检未完整结束，" if fallback or kind == "failed" else "")
        if not digest.get("sure", True):
            lead = tuple("初步判断：" + t for t in lead)
    else:
        return ""
    if not lead or not action:
        return ""
    urgent = status.get("top_severity") == "P0"
    slots = {"asked": (*asked, ""), "lead": lead, "db": (*db, ""), "gap": (*gap, ""), "action": action}
    parts, todo = _best(prefix, slots, _others(others), urgent)
    if not parts and topic_action:                      # 处置最短的写法也放不下:换主题那条,问题不能丢
        parts, todo = _best(prefix, {**slots, "action": (topic_action,)}, _others(others), urgent)
    if not parts:
        return ""
    notes = [p for p in parts if p in db or p in gap]
    return _with_more(prefix, [p for p in parts if p not in notes], notes, more, others, _order(todo, urgent))


def _others(count: int) -> str:
    return "另有%d项同级发现" % count if count > 0 else ""


def _with_more(prefix: str, head: List[str], notes: List[str], more: Sequence[str], others: int, order: str) -> str:
    """放得下几条同级问题就写几条(排在问题之后、没取到的说明之前),剩下的记条数。"""
    def line(n: int) -> str:
        left = _others(others - n)
        return prefix + "；".join([*head, *more[:n], *([left] if left else []), *notes]) + "。" + order

    fits = [n for n in range(min(len(more), max(others, 0)) + 1) if len(line(n)) <= LIMIT]
    return line(max(fits)) if fits else ""
