"""布尔取值的就地译文(v1.7.3 rc9):白名单行里布尔列的 t / f 写成「f（否）」「t（是）」,原值保留。

写作模型曾把「某标记=f」读成「标记为真」:句末另起的「布尔列读法」离取值太远,复述取值时不会带上它;
模型第一次看到取值是在 record 回执、run 回包里,那里只有原值。这里让译文紧跟取值,回执、台账原文、写作素材、
证据门退回时的台账原文里每次出现都带着。只按取值形态认(t / f / true / false,大小写不论;Python 布尔也算),
不看列名,列名本身的含义不解释。纯函数。
"""
from __future__ import annotations

import re
from typing import Any

YES, NO = "是", "否"
_FLAG = re.compile(r"^(?:t|f|true|false)$", re.I)
_TRUE = frozenset(("t", "true"))


def is_flag(value: Any) -> bool:
    """布尔取值:t / f / true / false(前后空白不论),或 Python 布尔。"""
    return isinstance(value, bool) or bool(_FLAG.match(str(value).strip()))


def meaning(value: Any) -> str:
    """布尔取值的中文:t / true 为「是」,其余(f / false)为「否」。调用前先用 is_flag 判断。"""
    if isinstance(value, bool):
        return YES if value else NO
    return YES if str(value).strip().lower() in _TRUE else NO


def glossed(value: Any) -> str:
    """「f（否）」「true（是）」;不是布尔取值时原样(str)。"""
    text = str(value).strip() if not isinstance(value, bool) else str(value).lower()
    return "%s（%s）" % (text, meaning(value)) if is_flag(value) else str(value)
