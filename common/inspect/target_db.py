"""触发文字里的业务库名(v1.7.9)。

诊断侧由模型读原话,把实例 IP 和库名写进首诊命令;巡检侧由脚本解析触发,原先只认实例、不认库名,一句话触发
(「巡检 <IP>，业务库 orderdb……」)一律落到 postgres。这里把同样的说法认出来,两个镜像按同一句话登录同一个库:
  · 写明的(「业务库 X」「数据库名称为 X」「database: X」「<IP>/X」):直接用;
  · 写得松的(「数据库 X」「X 库」「database X」),再不然紧跟在实例后面的一个词(「<IP> X CPU 高」):当作猜测
    (guess)。「数据库 OOM」「数据库 hang 住」同样是这个形状,所以不挤掉写明的;登录后库清单里没有它就改按默认库登录;
  · 同一档里有两个不同的库:不猜,由调用方写明原因。
「数据库 CPU 高」「GaussDB 数据库」「dn_6002」这类指标名、故障词、产品名、节点名不是库名(NOT_DB)。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Tuple

_NAME = r"[A-Za-z_][A-Za-z0-9_$\-]{0,62}"
_QUOTE = r"[\s\"'“”‘’「」『』《》【】()（）`]*"
_END = r"(?![A-Za-z0-9_$\-])(?!\.[A-Za-z_])"       # 名字到此为止;后面接「.表」的是 schema.表,不是库名
_START = r"(?<![A-Za-z0-9_$.\-])"
_LABEL = r"(?:业务库|目标库|数据库|库)"
_KEY = _START + r"(?:database|dbname|db_name|datname|db)"
_STATED = (
    re.compile(r"(?:%s\s*(?:名称|名字|名)?|%s(?:\s*name)?)\s*(?:[:：=]|是|为|叫)%s(%s)%s" % (_LABEL, _KEY, _QUOTE, _NAME, _END), re.I),
    re.compile(r"(?:业务库|目标库|库名)(?:名称|名字|名|称)?%s(%s)%s" % (_QUOTE, _NAME, _END), re.I),
    re.compile(r"%s(%s)%s业务库" % (_START, _NAME, _QUOTE), re.I),
)
_LOOSE = (
    re.compile(r"(?:数据库(?:名称|名字|名)?|%s\s)%s(%s)%s" % (_KEY, _QUOTE, _NAME, _END), re.I),
    re.compile(r"%s(%s)%s(?:数据库|库(?![存房]))" % (_START, _NAME, _QUOTE), re.I),
)
_AFTER_SLASH = re.compile(r"^(?::\d{2,5})?/(%s)%s" % (_NAME, _END))
_AFTER_INSTANCE = re.compile(r"^(?::\d{2,5})?[\s,，、]+(%s)%s" % (_NAME, _END))
NAME = re.compile(_NAME)
# 不是库名的词:指标、资源、SQL 与产品名(大小写不论);节点名、sql_id 这类另按形态排除
NOT_DB = frozenset("""cpu cpu_usage io iops iowait load mem memory disk tps qps rt sla sql sqlid sql_id pid sid wal xlog wdr asp
ash awr ddl dml dcl dn cn om cms gtm ha dr ip vip host node port instance db database dbname gaussdb opengauss gauss
postgresql pg mysql oracle redis kafka mq top topsql active idle session sessions active_sessions connections lock locks
lwlock deadlock wait waitevent vacuum autovacuum analyze checkpoint work_mem shared_buffers max_connections error timeout
warning critical major minor alert alarm in is on at of the and or from to for with has have not no p0 p1 p2""".split())
# 只在写得松时排除(写明的库名可以就叫 core、app):跟在「数据库」或实例后面的故障词、形容词;放在「库」前面的种类
_FAULT = frozenset("""oom hang hung failover switchover crash crashed down restart restarted panic core slow query queries high
low usage spike service business app performance issue problem busy table index server servers cluster""".split())
_KIND = frozenset("ustore astore cstore replication standby primary full sharding".split())
_NOT_DB_SHAPE = re.compile(r"(?:dn|cn|gtm|cm)_?\d+(?:_\d+)*|[ep]\d+|sql_?id.*", re.I)


@dataclasses.dataclass(frozen=True)
class Named:
    name: str = ""
    guess: bool = False
    conflict: Tuple[str, ...] = ()          # 写明了几个不同的库:都列出来,不替调用方挑


def _usable(name: str, instance: str) -> bool:
    low = name.lower()
    return low not in NOT_DB and low != instance.lower() and not _NOT_DB_SHAPE.fullmatch(name)


def _loose(text: str) -> list:
    """写得松的:「数据库 X」去掉故障词,「X 库」去掉种类。"""
    return [m.group(1) for p, skip in zip(_LOOSE, (_FAULT | _KIND, _KIND)) for m in p.finditer(text)
            if m.group(1).lower() not in skip]


def _distinct(names: list) -> Tuple[str, ...]:
    return tuple({n.lower(): n for n in reversed(names)}.values())[::-1]


def named_in(text: str, instance: str = "") -> Named:
    """触发文字里写的库名。instance:已认出的实例(别名不当成库名;IP 后面的「/库名」「 库名」按它定位)。"""
    text = text or ""
    at = text.lower().find(instance.lower()) if instance else -1
    after = text[at + len(instance):] if at >= 0 else ""
    masked = text[:at] + " " + after if at >= 0 else text
    slash = _AFTER_SLASH.match(after)
    stated = [m.group(1) for p in _STATED for m in p.finditer(masked)] + ([slash.group(1)] if slash else [])
    bare = _AFTER_INSTANCE.match(after)
    next_word = [bare.group(1)] if bare and bare.group(1).lower() not in _FAULT | _KIND else []
    for names, guess in ((stated, False), (_loose(masked), True), (next_word, True)):
        names = _distinct([n for n in names if _usable(n, instance)])
        if names:
            return Named(names[0], guess) if len(names) == 1 else Named(conflict=names)
    return Named()


def said(name: str, text: str, instance: str = "") -> bool:
    """智能体读出来的库名在原话里确有其词(整词),且不是实例名、指标名:没有的不用,防止凭空写库名。"""
    name = (name or "").strip()
    return bool(NAME.fullmatch(name)) and _usable(name, instance) and bool(
        re.search(_START + re.escape(name) + _END, text or "", re.I))
