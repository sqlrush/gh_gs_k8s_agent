"""素材「以下提交原文未作为写作依据」一节里,未采用的提交原文怎么写(v1.7.3 rc9,renderer._audit_lines 用)。

**为什么要有。** 证据门舍弃一条提交时,改写记录里存的是原文;处置用了不认识的字段名、正文为空时,原文是整个处置的
JSON(序列化后的字典),原样进了素材(一行转义过的 JSON)。素材只需要知道「这条没有正文、没采用」。

**怎么写。** 只管处置(字段 actions…):原文是 JSON 对象 / 数组时,取其中的正文(text、title、description、summary、note)
写出;取不到正文的不写 JSON,写成 EMPTY_ACTION。其余字段、原文是普通字符串的照旧。改写记录本身(日志、回执)不动。纯函数。
"""
from __future__ import annotations

import json
from typing import Any, Mapping

EMPTY_ACTION = "一条提交的处置没有正文，未采用"
CANDIDATE = "候选 %s"
_TEXT_KEYS = ("text", "title", "description", "summary", "note")


def _body(value: Any) -> str:
    if isinstance(value, Mapping):
        return next((value[k].strip() for k in _TEXT_KEYS if isinstance(value.get(k), str) and value[k].strip()), "")
    if isinstance(value, list):
        return "；".join(text for text in (_body(v) for v in value) if text)
    return "" if value is None else str(value).strip()


def audit_line(field: str, original: str, reason: str) -> str:
    """一条未采用的提交原文在素材里的一行。"""
    text = str(original or "")
    if str(field or "").startswith("actions") and text.lstrip().startswith(("{", "[")):
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        else:
            text = _body(value)
            if not text:      # 只挂了候选编号的处置:点名是哪条候选没采用
                picked = value.get("candidate_id") if isinstance(value, Mapping) else ""
                return "- %s（%s）" % (EMPTY_ACTION, "；".join(x for x in (CANDIDATE % picked if picked else "", reason) if x))
    return "- " + json.dumps(text, ensure_ascii=False) + "（" + reason + "）"
