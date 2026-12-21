"""白名单读数里布尔列的读法(v1.7.3):素材给出「列=f 即该列为否」,免得正文把 t / f 读反。

取数结果原样记成「列名=值」,布尔列的值是 t / f(或 true / false)。写作模型常把「可用=f」读成「可用」,或者干脆不写。
这里只做字面翻译:t / true 为「是」,f / false 为「否」;列名本身的含义不解释(不同视图的列名不同,不猜)。
只认「列名=t」这种整格取值,值后面紧跟别的字母数字的不算;已带译文(「列名=t（是）」)的不算。纯函数。
"""
from __future__ import annotations

import re
from typing import List

# v1.7.3 rc9:白名单行摘要里的布尔格已就地带译文(「列=f（否）」,common/boolflag),带了译文的格不再在句末重复
_BOOL_CELL = re.compile(r"(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)=(t|f|true|false)(?![A-Za-z0-9_])(?!（[是否]）)", re.I)
_TRUE = ("t", "true")
NOTE = "（布尔列读法：%s）"


def bool_cells(text: str) -> List[tuple]:
    """摘要里出现的(列名, 原值),按出现顺序去重。"""
    seen = {}
    for col, value in _BOOL_CELL.findall(text or ""):
        seen.setdefault(col, value)
    return list(seen.items())


def bool_note(text: str) -> str:
    """「（布尔列读法：a=f 即 a 为否；b=t 即 b 为是）」;没有布尔列时为空串。"""
    cells = bool_cells(text)
    if not cells:
        return ""
    return NOTE % "；".join("%s=%s 即 %s 为%s" % (col, value, col, "是" if value.lower() in _TRUE else "否")
                            for col, value in cells[:4])
