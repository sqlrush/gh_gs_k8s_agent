"""变更后写入缺口或表数据消失。用本次目录记录定位，不从历史案例推断当前状态。"""
from __future__ import annotations

import re
from datetime import datetime

from . import action_defaults

_TRIGGER = re.compile(r"触发器|pg_trigger|tgenabled", re.I)
_LOSS = re.compile(r"没有|没了|全没|为空|是空|空了|丢|清空|不见|消失|缺失|归零|没数据|没记录|无数据|没生效|未生效|不触发|停用|禁用|升级")
_TABLE = re.compile(r"中间表|报表|非日志表|数据表|unlogged|relpersistence|重启|拉起来|表里|表中", re.I)
_EMPTY = re.compile(r"没了|全没|为空|是空|空了|丢失|清空|不见|消失|归零|没(?:有)?(?:数据|记录)|(?:内容|记录|数据|行)都?(?:没[有了]|丢|缺失)")
_OBJECT = re.compile(r"[a-z_][\w$]{0,62}\.[a-z_][\w$]{0,62}", re.I | re.ASCII)
_TIMESTAMP = r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d(?::?\d\d)?)?"
_CTIME = re.compile(r"(?:（|，)创建时刻=(" + _TIMESTAMP + r")(?=，|）)")

TRIGGER_READ = ("请 DBA 在源表所在库只读核对 pg_trigger 的触发器名、tgenabled、触发事件、条件和函数，并对照写入会话角色与变更记录。"
                "D 表示禁用，O 在普通会话触发，R 仅在复制会话触发，A 不限这两种角色。若查不到，先核实库、模式、权限及定义是否被移除。")
# 生产变更的风险、回退、复验取 action_defaults.elements(v1.7.7:原先补写流水、补数没写回退,
# 持久化改造只有「保留原表以便回退」)
TRIGGER_FIX = ("若确认禁用且业务仍需要，先核对函数依赖、暂停重复补写，"
               "经审批由 DBA 在维护窗口对已核实的单个触发器人工执行 ENABLE TRIGGER，" + action_defaults.elements("触发器")
               + "重新启用不会补回旧记录：由业务方按业务键逐笔对账、去重，经审批后人工补齐缺口，" + action_defaults.elements("补数"))
TABLE_READ = ("请 DBA 先核对目标库和模式，查 pg_class.relpersistence。u 表示 UNLOGGED，数据不受常规 WAL 回放保护，"
              "异常恢复时可能清空，p 是普通持久表，t 是临时表。登录账号与参数覆盖的目标角色需分别核对。仅有启动时刻或 u 标志都不能确认本次清空原因。"
              "对齐异常退出与恢复日志、上次成功批次、建表时点和清表或重建记录，核实是否在启动后重新建表。"
              "再查业务模式中其他同类表，排除系统和临时对象。统计估算为零不能代替实际行数。")
TABLE_FIX = ("若确认数据缺失，业务方先核实源数据、批次边界和幂等性，经审批后人工从源头重跑汇总，" + action_defaults.elements("补数")
             + "可重算的中间表可保留并增加恢复后自动重跑机制。若必须持久化，由 DBA 经审批在维护窗口改成普通持久表："
               "新建同结构的普通表，导入数据并核对行数和业务合计，再切换表名并复核依赖的视图、权限和作业，"
             + action_defaults.elements("持久化改造"))


def topic(query):
    if _TRIGGER.search(query) and _LOSS.search(query):
        return "trigger"
    if _TABLE.search(query) and _EMPTY.search(query) and re.search(r"表|unlogged|relpersistence", query, re.I):
        return "table"
    return ""


def _timestamp(t):
    if not re.fullmatch(_TIMESTAMP, str(t)):
        return ""
    try:
        datetime.fromisoformat(str(t).replace("Z", "+00:00"))
        return t
    except ValueError:
        return ""


def change_line(row, query):
    if row.source != "record:gaussdb-changes" or not _timestamp(row.value):
        return ""
    if row.metric in ("实例启动时刻", "实例启动时刻（在回溯窗口内，期间重启过）"):
        return f"实例启动时刻为 {row.value}。"
    if row.metric not in ("修改时刻", "创建时刻") or len(row.objects) != 1:
        return ""
    obj = row.objects[0]
    if not _OBJECT.fullmatch(obj) or not re.search(r"(?<![\w$.])" + re.escape(obj) + r"(?![\w$.])", query, re.I | re.ASCII):
        return ""
    ctime = _CTIME.search(row.summary)
    extra = f"，创建时刻为 {ctime[1]}" if row.metric == "修改时刻" and ctime and _timestamp(ctime[1]) else ""
    return f"{obj} 的目录{row.metric}为 {row.value}{extra}。"


def explanation(kind, query, facts, restricted):
    observed = "".join(r.text for r in facts) or "本次还没有取得能核实对象状态的目录读数。"
    if kind == "trigger":
        likely = "优先核实升级期间触发器被停用后未恢复的可能性。" if "升级" in query else "先查触发器是否仍在对应写入事件上生效。"
        lead = likely + "源表写入正常也不能说明派生写入一定执行。"
        read, fix = TRIGGER_READ, TRIGGER_FIX
    else:
        lead = "先区分非日志表在异常恢复时被清空、批次未写入和作业清表。不同表的持久性可能不同，其他表正常不能排除前一种情况。"
        read, fix = TABLE_READ, TABLE_FIX
    return lead + observed, read + ("" if restricted else fix)
