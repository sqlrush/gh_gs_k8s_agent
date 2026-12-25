"""从白名单同一行恢复可交付的分项和语句结构，禁止把不同采样揉成一次。"""
from __future__ import annotations

import re

from . import readings

_ACTIVITY = re.compile(r"连接|会话|事务|挂着|未提交|idle in transaction", re.I)
_RECOVERY = re.compile(r"恢复冲突|快照冲突|备库|备机|conflict with recovery|confl_snapshot", re.I)
_NAME = r"[a-zA-Z_][a-zA-Z_0-9$]{0,62}"
_TARGET = _NAME + r"(?:\." + _NAME + r")?"
_OWNER = r"[\w$.-]{1,63}/[\w$.-]{1,63}/[\w$.-]{1,63}"
_SHAPE = rf"(?:UPDATE {_TARGET}(?: SET {_NAME}(?:,{_NAME}){{0,3}})?|SELECT {_TARGET}(?: FOR UPDATE)?)"
_DATE = r"[\dT:+. -]{10,40}"
_RANGE = rf"(?:{_DATE} 至 {_DATE}|起点不全)"
_RAW = re.compile(rf"(本批|限量样本) ({_OWNER}) 事务中空闲 ({_SHAPE}) (\d+)个会话，"
                  rf"({_RANGE}(?:，近10分钟新开\d+个)?)，(?:语句号 [\w$.-]+|按结构可能合并)")
_GROUP = re.compile(rf"({_OWNER}) ({_SHAPE}) (?:sessions|session_count|cnt) = (\d+)，"
                    rf"起点({_DATE} 至 {_DATE}|范围未给全)(?:，语句号 [\w$.-]+)?")
_NAMES = {"confl_snapshot": "快照冲突", "confl_lock": "锁冲突", "confl_bufferpin": "缓冲区占用冲突",
          "confl_tablespace": "表空间冲突", "confl_deadlock": "死锁冲突"}

IDLE_NEXT = ("请应用负责人分别追查各组事务的请求和异常分支。核对更新后是否漏提交、加锁查询提前返回时是否漏回滚、"
             "连接归还前事务是否结束。确认业务结果后由应用提交或回滚，无法回收时，先评估回滚范围和重试幂等性，"
             "审批后由 DBA 人工执行会话清理，未提交的更改会回滚。修复事务边界后复查各组数量与新开数。"
             "区分客户端连接与全实例分母，分开核对库级与会话级 idle_in_transaction_session_timeout，0 是实测值，不能当成缺失。")
_CONFLICT_NEXT = ("请 DBA 核对备库取消日志、同库故障前后的分项增量和主库维护时刻。"
                  "主库清理旧版本，备库回放相应日志时若查询仍需这些版本，会产生快照冲突。TRUNCATE 等排他锁操作对应锁冲突。"
                  "若对应报表持续占用旧快照，优先缩短查询、拆分批次或错峰，评估跨批读取的一致性。"
                  "请 DBA 核对现值和业务容忍度。max_standby_streaming_delay 越长，回放等待可能越久，备库滞后风险越大。"
                  "hot_standby_feedback 为 on 时，主库可能保留更多旧版本。复查取消次数、回放延迟和表膨胀。")


def _activity(row, when):
    if row.metric not in {"sessions", "session_count", "cnt"} or type(row.value) is not int or row.value < 1:
        return None
    body = re.split(r"条目 #\d+：", row.summary, maxsplit=1)
    if len(body) != 2:
        return None
    raw = _RAW.fullmatch(body[1])
    group = _GROUP.fullmatch(body[1])
    if raw and int(raw[4]) == row.value:
        return (f"{when}{raw[1]} {raw[2]} 事务中空闲，{raw[3]} 后有 {row.value} 个会话，"
                f"事务起点 {raw[5]}。"), IDLE_NEXT
    if group and int(group[3]) == row.value:
        return (f"{when}本次归并中 {group[1]} 的 {group[2]} 有 {row.value} 个会话，"
                f"事务起点{group[4]}。起止时间不能说明净增量。"), IDLE_NEXT
    return None


def _recovery(row, when):
    # 原行同时含库名与计数，保留零值。分项判断沿用已有统计口径。
    if row.metric != "confl_snapshot" or not readings.is_cumulative(row):
        return None
    pairs = readings.family_parts(row)
    values = {name: raw for name, _, raw in pairs if name in _NAMES and raw.isdecimal()}
    db = re.search(r"(?:整行：|，)datname=([\w$.-]{1,63})(?=，|）)", row.summary)
    if (not db or len(values) != len(pairs) or values.get(row.metric) != str(row.value)
            or "confl_lock" not in values):
        return None
    text = "、".join(f"{_NAMES[key]} {key} = {value}" for key, value in values.items())
    lead = f"{_NAMES[pairs[0][0]]}占这些累计冲突的绝大多数。" if readings.separates(row) else ""
    return f"{when}{db[1]} 库累计恢复冲突分项为{text}。{lead}累计值不能逐次定位哪一次查询被取消。", _CONFLICT_NEXT


def reading(row, query):
    if row.source != "record:gaussdb-whitelist run":
        return None
    when = row.ts + "，" if row.ts else "此次采样，"
    if _RECOVERY.search(query):
        detail = _recovery(row, when)
        if detail:
            return detail
    return _activity(row, when) if _ACTIVITY.search(query) else None
