"""同一行结果的解释边界。只给写作提示，不改变证据、置信度或处置权限。"""
from __future__ import annotations

import re
from typing import Iterable, Sequence

from ..skillrecord import index_order
from ..skillrecord.whitelist import ROW_METRIC
from . import readings

_IDENTIFIER = re.compile(r"[a-zA-Z_][a-zA-Z0-9_$]{0,62}")
_MAX_KEY = re.compile(r"max_(?:[a-z0-9_]+_)?id")
_INT = re.compile(r"-?[0-9]{1,20}")


def _sequence(item):
    # 只使用同一条完整的数值行，不能跨库、跨序列或跨时刻拼数字。
    if item.metric.lower() != "last_value" or type(item.value) is not int:
        return ""
    pairs = readings._row_pairs(item)
    fields = {name.lower(): value for name, value in pairs}
    maxima = [v for k, v in fields.items() if _MAX_KEY.fullmatch(k)]
    if (len(fields) != len(pairs) or len(maxima) != 1 or not _INT.fullmatch(maxima[0])
            or fields.get("last_value") != str(item.value) or "…" in item.summary):
        return ""
    high, current = int(maxima[0]), item.value
    term = f"同一行最大键值 {high} 减去序列记录值 {current}，差为 {high-current}。"
    called, step = fields.get("is_called", "").lower(), fields.get("increment_by", "")
    if called in ("t（是）", "true（是）", "true", "t") and _INT.fullmatch(step) and int(step):
        term += f"若无并发、缓存或回绕影响，按步长 {step} 推算下一值为 {current+int(step)}，须核实边界。"
    elif called in ("f（否）", "false（否）", "false", "f"):
        term += "尚未取用时下一次可返回当前值，先核实并发及缓存。"
    else:
        term += "是否已取用、步长、并发和缓存都会影响下一值，信息不足时不要推定。"
    if high > current:
        term += ("已测状态是序列记录值落后于最大键值。若迁移显式写入主键却未推进对应序列，"
                 "默认取号可能撞到已有键。核实导入方式和默认值再归因，不能保证下一个键必冲突。"
                 "取号后插入失败、事务回滚也不退号。")
    return (f"- [{item.id}] {term}差值不能当作连续冲突次数。失败重试也可能取号。"
            "校正前核对序列归属和默认值，先协调暂停相关写入并复核最大键值，审批后由 DBA 操作，再验证新写入、重复键错误及其他迁入表的序列。")


def guidance(items: Iterable) -> Sequence[str]:
    result = []
    for item in items:
        if readings.is_wl(item) and item.metric == index_order.METRIC:
            result.append("- 按父表筛选对应外键，分子表核对前导列。非前导不等于没有索引，"
                          "写出每项约束、列、索引及首列。定义不能证明可用性。父行删除逐次检查子表时可能放大扫描，"
                          "补齐模式、有效性和计划后再决定是否补前导索引，由 DBA 经审批后人工执行，按同批量复测。")
            continue
        if not (readings.is_wl(item) and item.kind == "measured" and item.confirmed):
            continue
        if item.metric == ROW_METRIC:
            # 只识别列名，不能把任意单元格中的自然语言变成指令。
            parts = [p.partition("=") for p in str(item.value).split("，")]
            if not all(eq and _IDENTIFIER.fullmatch(k) and "=" not in v for k, eq, v in parts):
                continue
            keys = {k.lower() for k, _, _ in parts}
            if keys & {"index_usable", "indisusable"}:
                gap = "" if "indisvalid" in keys else "未返回 indisvalid 时不能由可用标志推断有效性。"
                result.append("- 同一对象逐项写出索引名、类型、有效与可用标志原值，保留正常索引作对照。有效和可用分开解释。"
                              "有不可用标记可确认该状态。" + gap + "区分全局索引与局部索引。范围和唯一性分别核实，独立属性列或同一对象的完整索引定义都可作证。CREATE UNIQUE INDEX 明示唯一性，不代表索引可用，不能从名字推断。删除分区未同步维护全局索引可能使其不可用，"
                              "查询可能退化为扫描。关联原始 DDL 和前后计划后再归因。重建前核对锁、空间和回退，审批后由 DBA 处理，复查状态、计划与单次耗时。")
            if {"child_table", "fk_column", "has_leading_index"} <= keys:
                result.append("- 分子表核对外键和索引首列，列出命中与缺口。复合键另查完整列序，"
                              "不能用其他表或后置列替代。缺前导列时删除父行可能反复查找子表，核对实际计划。"
                              "仅对已核实的缺口建议补建索引，说明列序和写入代价，由 DBA 经审批后人工执行，同批量复测。")
            if "schema_usage" in keys and keys & {"can_read", "table_select", "has_select"}:
                result.append("- 逐个模式和对象核对 USAGE 与表级 SELECT。按有效角色说明哪项已具备、哪项缺少，"
                              "只针对已证实的缺口提出最小授权，审批后由管理员操作，用原账号复验。")
        else:
            seq = _sequence(item)
            if seq:
                result.append(seq)
            if item.metric.lower() == "sessions":
                result.append("- 按语句归并时，每组用语句类别紧接数字和单位（个会话），保留完整的分组条件和占比。"
                              "区分同一连接池内占用、数据库总连接与事务中空闲，按最早事务起点核实。复测缺库名、账号或应用时单独列出，不能沿用前次归属。")
            if item.metric == "datconnlimit":
                result.append("- 库级上限约束新建连接，已有连接可继续使用。只有同库、同时刻的实际连接数才可与该上限比较。"
                              "结合服务端原始报错与角色限制核实，不能用全实例连接数证明单库已满。")
        if len(dict.fromkeys(result)) >= 4:
            break
    return list(dict.fromkeys(result))
