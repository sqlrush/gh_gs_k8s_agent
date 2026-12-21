"""技能实测 → 诊断台账条目(diagnose.py record 用)。

convert(skill, payload, *, dims=None):payload 是该技能 --format json 的原样输出(dict 或 list),返回条目 dict 列表,
字段对齐 common/evidence/ledger.EvidenceItem(id 由追加台账时分配),另带 scope(时间口径的文字),
severity(发现是技能判定的严重度,概况、表格行为 0)。
- 不带 dims:只记概况与发现(连同附注、排除的系统 SQL、不可用这类说明);
- dims=[维度…]:再加上这些维度表格的逐行明细(每个维度最多 base.DETAIL_ROW_LIMIT 行)。
  维度名不分大小写,可省掉括号里的限定;「*」= 全部明细;
  点了没有明细的维度抛 RecordError 并列出能点的名字(detail_dims 给的就是这份清单)。
纯函数:不连库、不读写文件、不改台账。不认识的技能、形状不对的输出抛 RecordError,不猜。
各技能的转换规则见同目录的 <技能>.py;公共部件(时间口径、表格、发现)见 base.py。
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import changes, config, explain, findings_env, health, lockwait, memanalyze, procinfo, slowsql, sqltune, topsql, wdr
from . import whitelist
from .base import DETAIL_KEY, RecordError, as_background

__all__ = ["ALL_DIMS", "RecordError", "UnknownDimsError", "convert", "detail_dims", "names_dim", "supported"]

ALL_DIMS = "*"
ConvertFn = Callable[[Any], List[Dict[str, Any]]]
_QUALIFIER = re.compile(r"\s*[（(][^（）()]*[）)]\s*$")

# 技能名 → (转换函数, 期望的顶层类型)。放行 record 的技能与参数见 common/evidence/skillrec.SKILLS。
_CONVERTERS: Dict[str, tuple] = {
    health.SKILL: (health.convert, (dict,)),
    memanalyze.SKILL: (memanalyze.convert, (dict,)),
    topsql.SKILL: (topsql.convert, (dict, list)),
    lockwait.SKILL: (lockwait.convert, (dict,)),
    wdr.SKILL: (wdr.convert, (dict,)),
    explain.SKILL: (explain.convert, (dict,)),
    sqltune.SKILL: (sqltune.convert, (dict,)),
    changes.SKILL: (changes.convert, (dict,)),
    procinfo.SKILL: (procinfo.convert, (dict,)),
    slowsql.SKILL: (slowsql.convert, (list,)),
    findings_env.VACUUM_SKILL: (findings_env.convert_vacuum, (dict,)),
    findings_env.WAITEVENT_SKILL: (findings_env.convert_waitevent, (dict,)),
    whitelist.SKILL: (whitelist.convert, (dict,)),           # v1.7.1:白名单通用取数(只记 run)
    config.SKILL: (config.convert, (dict,)),                 # v1.7.2:参数体检与 --show 点名参数的现值
}


def supported() -> List[str]:
    return sorted(_CONVERTERS)


def _all_items(skill: str, payload: Any) -> List[Dict[str, Any]]:
    name = str(skill or "").strip()
    if name not in _CONVERTERS:
        raise RecordError("不认识的技能 %s(能转的:%s)" % (name or "（空）", "、".join(supported())))
    fn, types = _CONVERTERS[name]
    if not isinstance(payload, types):
        raise RecordError("%s 的输出不是 --format json 的形状(期望 %s,拿到 %s)"
                          % (name, "/".join(t.__name__ for t in types), type(payload).__name__))
    return fn(payload)


def _norm(text: str) -> str:
    return "".join(str(text).split()).casefold()


def _names(category: str) -> set:
    """一个维度能被点到的写法:原名,以及去掉末尾括号限定的名字。"""
    return {_norm(category), _norm(_QUALIFIER.sub("", category))}


def _held_back(items: Sequence[Dict[str, Any]]) -> List[str]:
    out: List[str] = []
    for i in items:
        cat = str(i.get("category") or "")
        if i.get(DETAIL_KEY) and cat not in out:
            out.append(cat)
    return out


class UnknownDimsError(RecordError):
    """--dims 点了这次输出里没有逐行明细的维度。unknown:点了却没有的那几个名字(record 据此在技能参数带
    --include / --exclude 时补一句,见 evidence/skillrec.py 的 NARROWED_DIMS_NOTE)。"""

    def __init__(self, message: str, unknown: Sequence[str] = ()):
        super().__init__(message)
        self.unknown = tuple(unknown)


def _selected(items: Sequence[Dict[str, Any]], dims: Sequence[str]) -> set:
    """dims → 要记明细的维度(category);点了没有明细的维度就报错,列出能点的。"""
    available = _held_back(items)
    wanted = [str(d).strip() for d in dims if str(d).strip()]
    if ALL_DIMS in wanted:
        return set(available)
    unknown = [d for d in wanted if not any(_norm(d) in _names(c) for c in available)]
    if unknown:
        raise UnknownDimsError("没有这些维度的逐行明细:%s(能点的:%s)"
                               % ("、".join(unknown), "、".join(available) or "这次输出没有逐行明细"), unknown)
    return {c for c in available if any(_norm(d) in _names(c) for d in wanted)}


def names_dim(category: str, dims: Sequence[str]) -> bool:
    """category 是不是 dims 点名的某一维(写法与 --dims 同一规则:不分大小写,可省掉括号里的限定)。
    「*」是全部明细,不算点名某一维。record 回执据此把点名维度的条目排在前面。"""
    names = _names(str(category or ""))
    return any(_norm(d) in names for d in (str(x).strip() for x in dims) if d and d != ALL_DIMS)


def _public(item: Dict[str, Any]) -> Dict[str, Any]:
    """去掉内部标记;说明类条目(不可用、限制说明)只作背景,见 base.NOTE_METRICS。"""
    return as_background({k: v for k, v in item.items() if k != DETAIL_KEY})


def convert(skill: str, payload: Any, *, dims: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    items = _all_items(skill, payload)
    chosen = _selected(items, dims) if dims else set()
    return [_public(i) for i in items if not i.get(DETAIL_KEY) or i.get("category") in chosen]


def detail_dims(skill: str, payload: Any) -> List[str]:
    """这次输出里有逐行明细、不带 dims 时没记的维度(给 --dims 用的名字)。"""
    return _held_back(_all_items(skill, payload))
