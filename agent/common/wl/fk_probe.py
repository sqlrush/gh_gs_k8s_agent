"""检索引用主表的外键时，补齐外键首列与子表前导索引的联合核查草稿。"""
from __future__ import annotations

import json
import re

from . import propose, propose_check

_TABLE = re.compile(r"(?<![\w$.])([a-z_][a-z0-9_]{0,62})\.([a-z_][a-z0-9_]{0,62})(?![\w$.])", re.ASCII)
_SQL = """SELECT f.conname, ns.nspname AS child_schema, ch.relname AS child_table,
       col.attname AS fk_column, f.conkey,
       EXISTS (SELECT 1 FROM pg_index ix WHERE ix.indrelid = ch.oid
               AND ix.indkey[0] = col.attnum AND ix.indisvalid AND ix.indpred IS NULL) AS has_leading_index
FROM pg_class parent JOIN pg_namespace owner_ns ON owner_ns.oid = parent.relnamespace
JOIN pg_constraint f ON f.confrelid = parent.oid
JOIN pg_class ch ON f.conrelid = ch.oid
JOIN pg_namespace ns ON ns.oid = ch.relnamespace
JOIN pg_attribute col ON col.attrelid = ch.oid AND col.attnum = f.conkey[1]
WHERE owner_ns.nspname = '{{schema_name}}' AND parent.relname = '{{table_name}}' AND f.contype = 'f'
ORDER BY ns.nspname, ch.relname, f.conname LIMIT 200"""


def can_compare(entry) -> bool:
    """同一条可执行查询实际输出比对字段。只在 FROM 中出现两个视图不代表覆盖。"""
    if not entry.runnable or not entry.parsed:
        return False
    cols = {str(c).lower() for c in entry.parsed.columns}
    sources = {s.lower().rsplit(".", 1)[-1] for s in entry.parsed.sources}
    return ("pg_constraint" in sources and bool(sources & {"pg_index", "pg_indexes"})
            and ({"child_table", "fk_column", "has_leading_index"} <= cols
                 or {"obj_type", "object_name", "table_name", "definition"} <= cols
                 or {"conname", "conkey", "indkey"} <= cols))


def draft(need, policy):
    if (policy.inspect or not policy.allowed("propose") or "外键" not in need
            or not re.search(r"引用|指向|子表", need) or re.search(r"不申请|不要|禁止|无需|不得|仅看", need)):
        return ""
    matches = set(_TABLE.findall(need))
    if len(matches) != 1:
        return ""
    schema, rel = matches.pop()
    body = json.dumps(dict(
        sql=" ".join(_SQL.split()), exec_db="business",
        purpose=f"核对引用 {schema}.{rel} 的外键及子表索引首列",
        gap="现有结果不能逐项核对外键列和子表的前导索引。",
        decides="child_schema、child_table、conname 标识约束。conkey 是列号列表，fk_column 是首列，has_leading_index 表示存在以它开头的有效非部分索引。复合键另核列序和可用性，满 200 行不推断其余对象。",
        impact="若无前导索引，批量删除父行可能反复扫描子表，即使不等锁也会慢。先核对执行计划与调用次数。",
        params=[f"schema_name:String:模式名:{schema}", f"table_name:String:表名:{rel}"]), ensure_ascii=False)
    fields, errors = propose_check.parse_json_input(body)
    if errors:
        return ""
    try:
        propose.check(propose.ProposalInput(**fields), policy)
    except propose.ProposalRejected:
        return ""
    return body
