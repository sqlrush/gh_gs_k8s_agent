"""render 的写作回执与整份输出的上限(v1.7.8)。

**为什么要有。** 原来证据门放行时,回执行 GSDB_RENDER_WRITING 里把写作素材各段原文再抄一遍,插件按原文核对素材都在
回包里。素材本身逼近 30 KB 时,素材加回执超过 opencode 单次工具输出的上限(约 50 KB / 2000 行),回包被截成
「...output truncated... Full output saved to <路径>」:插件对不上素材,本轮不算收口,截止时按「还不能确定根因」收尾,
已确证的判断和处置全丢。

**怎么做。**
- 回执不再抄素材,每段只给开头一小截、UTF-8 字节数和 SHA-256(digests);插件按开头找到这一段、按字节数取出、
  核对哈希后拿原文去写作(docker/opencode-plugins/diagnosis-turn.js verifiedSections),回包被截断时读 opencode
  落盘的全文再核对。旧回执(sections 是原文)插件照旧认。
- 整份输出(素材 + 回执)按 waiter_digest.STDOUT_BUDGET_BYTES 设上限:等待方逐条说明让位之后还超,先去掉留查用的
  旧案原文,再把计划全文里的条件明细行去掉、只留计划节点;写作素材里的根因、处置与读数不截。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Dict, List, Mapping, Sequence

HEAD_CHARS = 48            # 每段素材在回执里给出的开头长度(插件按它在回包里找这一段)

# 计划全文里的明细行(条件、分组键、输出列这类):去掉后计划节点与连接方式照留
_PLAN_DETAIL = re.compile(
    r"^[ \t]*(?:Filter|Index Cond|Hash Cond|Join Filter|Recheck Cond|Merge Cond|One-Time Filter|TID Cond|"
    r"Group By Key|Sort Key|Sort Method|Hash Key|Output|Rows Removed by (?:Filter|Join Filter|Index Recheck)|"
    r"Heap Blocks|Buffers|Selected Partitions|Iterations)\s*:")
_PLAN_NODE = re.compile(r"\s{2}\((?:cost|rows)=\S")


def section_digests(sections: Sequence[str]) -> List[Dict[str, object]]:
    """每段素材的开头、UTF-8 字节数与 SHA-256(与插件的核对同一算法)。"""
    out = []
    for section in sections:
        raw = section.encode("utf-8")
        out.append({"head": section[:HEAD_CHARS], "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
    return out


def receipt_fields(sections: Sequence[str], environment: Mapping, fallback: str) -> Dict[str, object]:
    """GSDB_RENDER_WRITING 回执里 call / ledger_id / pack_id 之外的字段:素材摘要、环境、写作失败时的后备正文。"""
    return {"digests": section_digests(sections), "environment": environment, "fallback": fallback}


def receipt_bytes(fields: Mapping) -> int:
    return len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def sections_from(output: str, receipt: Mapping) -> List[str]:
    """按回执从回包里取回各段素材(插件 verifiedSections 的 Python 版,测试与排查用);对不上返回空列表。"""
    if isinstance(receipt.get("sections"), list):          # 旧回执:原文
        sections, offset = list(receipt["sections"]), 0
        for section in sections:
            start = output.find(section, offset) if isinstance(section, str) and section.strip() else -1
            if start < 0:
                return []
            offset = start + len(section)
        return sections
    found, offset = [], 0
    data = output.encode("utf-8")
    for digest in receipt.get("digests") or ():
        head = str(digest.get("head") or "").encode("utf-8")
        start = data.find(head, offset) if head else -1
        while start >= 0:
            piece = data[start:start + int(digest.get("bytes") or 0)]
            if hashlib.sha256(piece).hexdigest() == digest.get("sha256"):
                break
            start = data.find(head, start + 1)
        if start < 0:
            return []
        found.append(piece.decode("utf-8"))
        offset = start + len(piece)
    return found


def plan_outline(text: str) -> str:
    """计划全文只留节点行:有计划节点(带 cost= / rows= 的行)的,去掉条件、分组键这类明细行;明细行句号之后接着写的
    台账说明(「。已核对索引目录：…」「（采集时间…）」)接到上一行末尾,不丢。没有计划的原样返回。"""
    if not _PLAN_NODE.search(text):
        return text
    kept: List[str] = []
    for line in text.split("\n"):
        if not _PLAN_DETAIL.match(line):
            kept.append(line)
            continue
        rest = line[line.index("。"):] if "。" in line else ""
        if rest and kept:
            kept[-1] += rest
        elif rest:
            kept.append(rest[1:])
    return "\n".join(kept)
