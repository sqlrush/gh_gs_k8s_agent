"""三级申请登记前的「退回一次」(v1.7.2 rc8):执行计划预检拦不住、或预检没过却看不出原因的两类写法。

**为什么要有。** 预检只把 SQL 交给白名单里的执行计划条目做一次 EXPLAIN:
1. 中间件把库的原始报错吞了、只回「agent诊断脚本执行失败」时,propose.column_note 认不出「列不存在」,申请照常登记。
   这时 SQL 读的系统视图样来源(名字落在本地列字典覆盖的系统模式 / 系统前缀里)在字典里查不到,
   本实例多半也没有这个视图 —— 这是预检没过最可能的原因(opaque_problems)。系统模式与前缀都从字典自身的视图名里取。
2. 拿种类不一的系统目录里的对象标识调函数、种类限定只写在 WHERE / ON 里:执行时不保证先过滤,
   有的函数遇到别的种类的对象直接报错;EXPLAIN 不执行语句,拦不住(kind_problems,怎么认见 kindcheck)。

**怎么拦。** 两类都只退回一次(propose 抛 ProposalRejected,不占申请次数):同一条 SQL(指纹)同一类原样重交即放行;
第 1 类带 --columns-checked 时不拦。已有同指纹的申请(复用原编号)不查。退回记号写在 <state_dir>/wl-propose-held/;
记不下时不拦(否则每次重交都会被拦)。目录、视图都按本地列字典认,不认具体函数,也不认具体题目里的对象。
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from typing import Dict, FrozenSet, List, Sequence, Tuple

from .. import io_util
from ..config import state_dir
from ..grmp import hints
from . import kindcheck, sqlparse, syscols

logger = logging.getLogger(__name__)

OPAQUE = "opaque_precheck"
KIND = "kind_strict"
SUBDIR = "wl-propose-held"
# 字典里不带模式的视图名按首个下划线前的前缀归组,够这么多个视图的前缀才算系统前缀(pg_ / gs_ 这类)
PREFIX_MIN_VIEWS = 10
_DETAIL_SHOWN = 160

OPAQUE_ERROR = "执行计划预检没过，中间件没回数据库的原始报错：先按下面改好 SQL 再 propose"
KIND_ERROR = "按对象种类才能调用的函数请用 CASE WHEN 包住，WHERE 不保证先过滤（执行计划预检只生成计划，查不出这类执行时错误）"
ONCE_NOTE = "这次退回不占申请次数；同一条 SQL 只退回这一次"


# ---------------------------------------------------------------- 第 1 类:预检没过、原因不透明

def opaque_failure(pre: Dict[str, object]) -> bool:
    """预检没过,且失败原文只有中间件那一句(数据库的原始报错只在中间件日志里)。"""
    return str(pre.get("status") or "") == "failed" and hints.MIDDLEWARE_ONLY in str(pre.get("detail") or "")


def system_scope(dic: syscols.SysColumns) -> Tuple[FrozenSet[str], Tuple[str, ...]]:
    """字典覆盖的系统模式(带模式的视图名里的模式)与系统前缀(不带模式的视图名里够 PREFIX_MIN_VIEWS 个的前缀)。"""
    schemas = frozenset(k.split(".")[0] for k in dic.views if "." in k)
    counts = Counter(k.split("_")[0] + "_" for k in dic.views if "." not in k and "_" in k)
    return schemas, tuple(sorted(p for p, n in counts.items() if n >= PREFIX_MIN_VIEWS))


def _system_like(name: str, schemas: FrozenSet[str], prefixes: Tuple[str, ...]) -> bool:
    schema, _, short = name.rpartition(".")
    return schema in schemas if schema else short.startswith(prefixes)


def unknown_system_sources(parsed: sqlparse.Parsed) -> List[str]:
    """SQL 的数据来源里像系统视图、本地列字典里却查不到的(函数源不算);字典读不了时返回空列表(不据此退回)。"""
    dic = syscols.load()
    if dic.load_error or not dic.views:
        return []
    schemas, prefixes = system_scope(dic)
    funcs = {sqlparse.source_name(f) for f in parsed.functions}
    return [src for src in parsed.sources
            if src not in funcs and _system_like(src, schemas, prefixes) and not dic.view_key(src)]


def opaque_problems(pre: Dict[str, object], parsed: sqlparse.Parsed, columns_checked: bool) -> List[str]:
    """预检没过、原因不透明、SQL 又读了字典里查不到的系统视图样来源时的退回说明;不拦返回空列表。"""
    if columns_checked or not opaque_failure(pre):
        return []
    unknown = unknown_system_sources(parsed)
    if not unknown:
        return []
    label = syscols.load().label
    detail = " ".join(str(pre.get("detail") or "").split())[:_DETAIL_SHOWN]
    out = ["预检原话：%s" % detail]
    out += ["数据来源 %s 不在本地系统视图列字典（%s）里：本实例多半也没有这个视图，这是预检没过最可能的原因。"
            "改读字典里有的系统视图或系统表（可先 gaussdb-whitelist search 看哪些来源能读），改好后重新 propose" % (src, label)
            for src in unknown]
    out.append("已按产品文档确认现场版本有这个视图时，带 --columns-checked（JSON 里 \"columns_checked\": true）"
               "原样重交即可登记；%s" % ONCE_NOTE)
    return out


# ---------------------------------------------------------------- 第 2 类:按对象种类才能调用的函数

def kind_problems(sql: str) -> List[str]:
    """函数参数取自种类不一的系统目录里的对象标识、种类限定只写在 WHERE / ON 里(不在 CASE WHEN 里)时的退回说明。
    怎么认见 kindcheck(按机制认,不认具体函数)。"""
    out = kindcheck.problems(sql)
    if out:
        out.append("确认这里碰不到别的种类的对象、或这个函数遇到别的种类不报错时，原样重交即可登记；%s" % ONCE_NOTE)
    return out


# ---------------------------------------------------------------- 只退回一次

def _held_path(fingerprint: str):
    return state_dir() / SUBDIR / ("%s.json" % re.sub(r"[^0-9a-f]", "", fingerprint.lower())[:40])


def _held_kinds(fingerprint: str) -> Tuple[str, ...]:
    try:
        data = json.loads(_held_path(fingerprint).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return ()
    kinds = data.get("kinds") if isinstance(data, dict) else None
    return tuple(str(k) for k in kinds) if isinstance(kinds, list) else ()


def once(fingerprint: str, kind: str, problems: Sequence[str]) -> List[str]:
    """problems 非空、这条 SQL 这一类还没退回过时,记下「已退回」并原样返回;否则返回空列表(放行)。
    记不下时放行(返回空列表),否则每次重交都会被拦。"""
    if not problems or not fingerprint:
        return []
    held = _held_kinds(fingerprint)
    if kind in held:
        return []
    record = {"kinds": list(held) + [kind], "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    try:
        io_util.atomic_write_0600(_held_path(fingerprint), json.dumps(record, ensure_ascii=False))
    except OSError as exc:
        logger.warning("记「申请已退回一次」失败,本次放行: %s", exc)
        return []
    return list(problems)

