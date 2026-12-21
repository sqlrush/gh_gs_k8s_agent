"""写作素材证据行里的英文维度名换成中文简称(v1.7.2 rc8)。

体检(gaussdb-health)、清理(gaussdb-vacuum)的发现与 record 摘要里,维度名是英文的小节标题
(「Overview 概况：…」「Idle-in-Transaction by Statement：…」),连接概况的标题行写「active N、idle N、IIT N」。
这些是技能输出、回执和台账摘要的固定格式,别的解析方按它认,一律不改;只在写作素材的证据行里换成简称,
写作照抄进正文时就是中文。简称与 gaussdb-health model.py 的 DIM_LABELS、gaussdb-vacuum rules.py 的 DIMENSION
一致,出口 docker/opencode-plugins/answer-codes.js 的 DIMENSIONS 是同一张表、另做一层兜底(单测核对三处一致)。

只换挨着中文(含中文标点)或后面跟「概况」的;英文句子里的不动。前面已经写了简称开头的汉字时只换后半
(「主机 Host CPU」→「主机 CPU」)。只换名字,数字一个不动。
"""
from __future__ import annotations

import re

LABELS = {
    "Overview": "概览", "Wait Events": "等待事件", "Slow SQL": "慢 SQL", "Long & Idle Transactions": "长事务与空闲事务",
    "Dead Tuples & Bloat": "死元组与膨胀", "Lightweight Locks (LWLock)": "轻量锁",
    "Transaction Locks & Blocking Chains": "锁与阻塞链", "Connections": "连接", "Connections by App": "按应用的连接",
    "Idle-in-Transaction by Statement": "事务中空闲（按语句）", "Checkpoint / WAL / Archiving": "Checkpoint/WAL/归档",
    "Replication / Standby": "复制", "Schema / Objects": "对象", "Transactions / Concurrency": "事务与并发",
    "Storage Usage": "占用量", "WAL / Write Sources": "WAL 写入来源", "Evaluation Window": "评估时段",
    "Window Load": "时段负载", "Window Transactions": "时段事务", "Window IO / Temp / Checkpoint": "时段 IO/临时文件/Checkpoint",
    "Window Waits": "时段等待", "Window Top SQL": "时段 Top SQL", "Window Active Sessions by App": "时段活跃会话（按应用）",
    "Host CPU": "主机 CPU",
    "Dead Tuples": "死元组",          # gaussdb-vacuum 的维度
}
OVERVIEW_LABEL = "概览"               # 「Overview 概况」整个换成它,不写成「概览概况」

_NAMES = "|".join(re.escape(name) for name in sorted(LABELS, key=len, reverse=True))
_DIMENSION = re.compile(r"([ \t]*)(?<![0-9A-Za-z_\-/&])(" + _NAMES + r")(?![0-9A-Za-z_\-])([ \t]*)(概况)?")
# 连接概况的标题行(gaussdb-health collectors.py 的 headline)
_HEADLINE = re.compile(r"([ \t]*)(?<![0-9A-Za-z_])active[ \t]*(\d+)[ \t]*([、，,])[ \t]*idle[ \t]*(\d+)[ \t]*([、，,])"
                       r"[ \t]*IIT[ \t]*(\d+)(?![\d.])")
_NEAR_CJK = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")
_PRINTABLE = re.compile(r"[\x21-\x7e]")
_HAN_HEAD = re.compile(r"[\u3400-\u9fff]+")


def _around(m: "re.Match[str]") -> tuple:
    text, start, end = m.string, m.start(), m.end()
    return (text[start - 1] if start else ""), (text[end] if end < len(text) else "")


def _dimension(m: "re.Match[str]") -> str:
    lead, name, trail, survey = m.groups()
    prev, nxt = _around(m)
    if not survey and not _NEAR_CJK.match(prev or " ") and not _NEAR_CJK.match(nxt or " "):
        return m.group(0)
    full = LABELS[name]
    head = _HAN_HEAD.match(full)
    han = head.group(0) if head else ""
    label = full[len(han):].lstrip() if han and han != full and m.string[:m.start()].endswith(han) else full
    tail = ("" if label.endswith(OVERVIEW_LABEL) else "概况") if survey else ""
    keep_lead = lead if prev and _PRINTABLE.match(label[0]) else ""
    keep_trail = trail if not survey and _PRINTABLE.match(label[-1]) else ""
    return keep_lead + label + tail + keep_trail


def _headline(m: "re.Match[str]") -> str:
    lead, active, sep1, idle, sep2, iit = m.groups()
    prev, _next = _around(m)
    return (lead if prev and _PRINTABLE.match(prev) else "") + "活跃 %s%s空闲 %s%s事务中空闲 %s" % (
        active, sep1, idle, sep2, iit)


def plain(text: str) -> str:
    """证据行里的英文维度名与连接概况标题行换成中文;没有可换的原样返回。"""
    if not text:
        return text
    return _HEADLINE.sub(_headline, _DIMENSION.sub(_dimension, text))
