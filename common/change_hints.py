"""gaussdb-changes 输出末尾的解读提示:库里查不到的变更、近期新建索引与被删索引的处置顺序。

DDL 对象目录(pg_object)只记现存对象的创建 / 最后修改时间。删除索引、删表、删约束之后对象没了,目录里也就没了:
上线脚本删了一条索引,清单里只看得到同一次上线新建的对象,模型容易据此判断「被慢 SQL 用到的那张表没人动过」。
另一类是上线新建了索引、某条语句的计划被它带偏:最顺手的处置是把新索引删掉,可别的查询也可能已经在用它。
「谁在用、删了会退回多少」要给出能核实的查法(WHO_USES),没查到之前写待核实 —— 只写「多半是别的业务建的」,
模型会照抄成没有依据的定论。
这两条都按清单里的事实给出,不写具体对象之外的推断;具体是谁删的、为什么建,对照变更单。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .grmp.safe_call import safe_run
from .grmp.values import as_bool, is_null

# 首诊 / 变更追溯的 DDL 清单旁固定带的一句(清单为空时也成立):删除不留在目录里
SCOPE_NOTE = "- DDL 对象目录只列现存对象:删掉的索引 / 表在这里看不到,删没删过对照上线变更单或数据库审计日志。"

DROP_NOTE = ("- DDL 对象目录只记**现存**对象:删掉的索引、表、约束不留记录,清单里没有某张表不等于没动过。"
             "上线后某条 SQL 变慢时,把它和同一张表上其他 SQL(gaussdb-slowsql 清单里连到这张表的语句)执行历史里"
             "记下的真实计划用过的索引(gaussdb-explain --sql-id <SQL_ID>),和这张表现在的索引清单(gaussdb-sqltune 的 "
             "## Indexes)比:历史里有、现在没有的就是被删了。结论落到这条索引,是不是这次上线删的对照上线变更单确认。")
REBUILD_NOTE = ("- 补回被删的索引:CREATE INDEX CONCURRENTLY 在线重建(高峰期普通 CREATE INDEX 会挡写入),"
                "按变更流程审批后由 DBA 人工执行,写明耗时与 IO / CPU / 空间代价;失败留下的无效索引先删再建。"
                "回滚应用版本带不回被删的索引。")
# 查「谁在用这条索引、删了会退回多少」的做法(proc_next_steps 的 INDEX_RULE 也引用):两样都在白名单内的 sqltune 输出里
WHO_USES = ("用 gaussdb-topsql(--by time --limit 30,--from / --to 包住建索引前后)找正文引用这张表、条件里含这条索引首列的语句,"
            "再对它们逐条跑 gaussdb-sqltune <sql_id>:## Execution Plan 里扫描节点点名这条索引"
            "(Index Scan using / Bitmap Index Scan on <该索引>)的就是在用它的查询,"
            "## Trend 里建索引前后的平均耗时就是删掉它后那条查询会退回的量级")
UNVERIFIED = "没查到之前只写「谁在用、删了会退回多少待核实」,不凭推测写是哪个业务、哪条查询在用"
NEW_INDEX_NOTE = ("- 窗口内新建或改过的索引(%s):某条语句的计划在它建好之后变慢了,处置先改那条语句(计划提示、改写条件),"
                  "需人工执行(开发 / DBA 走变更);删除或禁用新索引只能当退路,需索引的业务方同意、走变更由人工执行。"
                  "动它之前先查清谁在用它、删了会退回多少:" + WHO_USES + "。" + UNVERIFIED + "。")
USAGE_NOTE = ("- 括号里是索引被扫描的次数(统计重置或建好以来):大于 0 说明已有查询在用它,但看不出是哪条,按上一条查;"
              "查清之前写「已有查询在用它,具体是哪条、删了会退回多少待核实」。")
INDEXES_SCRIPT = "sqlreview.indexes"
MAX_NAMES = 5
MAX_SCHEMAS = 3
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _is_secondary_index(row: Mapping[str, Any]) -> bool:
    if row.get("object_type") != "i":
        return False
    flag = row.get("is_primary")
    if is_null(flag):
        return True
    try:
        return not as_bool(flag)
    except ValueError:
        return True


def new_indexes(ddl_items: Sequence[Mapping[str, Any]]) -> List[str]:
    """DDL 清单里的非主键索引(窗口内新建或改过),模式名.索引名。"""
    out: List[str] = []
    for r in ddl_items:
        if _is_secondary_index(r):
            out.append(".".join(p for p in (r.get("schema_name"), r.get("object_name")) if p))
    return out


def index_usage(runner: Any, ddl_items: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, str], str]:
    """新建索引被扫描的次数 {模式名.索引名: 次数};按模式取(只收合法标识符)。取不到时返回原因。"""
    schemas: List[str] = []
    for r in ddl_items:
        sch = str(r.get("schema_name") or "")
        if _is_secondary_index(r) and _IDENT.match(sch) and sch not in schemas:
            schemas.append(sch)
    usage: Dict[str, str] = {}
    reasons: List[str] = []
    for sch in schemas[:MAX_SCHEMAS]:
        res = safe_run(runner, INDEXES_SCRIPT, {"schema": sch})
        if not res.ok:
            reasons.append(res.reason or "原因未知")
            continue
        usage.update({"%s.%s" % (sch, r.get("name")): str(r.get("scans")) for r in res.rows if r.get("name")})
    return usage, ";".join(reasons)


def _shown(names: Sequence[str], usage: Mapping[str, str]) -> str:
    def one(n: str) -> str:
        return "`%s`(扫描 %s 次)" % (n, usage[n]) if n in usage and usage[n] not in ("", "None") else "`%s`" % n
    more = "等 %d 条" % len(names) if len(names) > MAX_NAMES else ""
    return "、".join(one(n) for n in names[:MAX_NAMES]) + more


def markdown(ddl_items: Sequence[Mapping[str, Any]], usage: Optional[Mapping[str, str]] = None) -> str:
    lines = ["### 解读提示", DROP_NOTE, REBUILD_NOTE]
    names = new_indexes(ddl_items)
    usage = usage or {}
    if names:
        lines.append(NEW_INDEX_NOTE % _shown(names, usage))
        if any(n in usage for n in names):
            lines.append(USAGE_NOTE)
    return "\n".join(lines) + "\n"


def as_json(ddl_items: Sequence[Mapping[str, Any]], usage: Optional[Mapping[str, str]] = None) -> List[str]:
    """同 markdown 的解读提示,每条一句(去掉列表符号),给 JSON 输出与首诊合入处置要点用。"""
    body = markdown(ddl_items, usage).splitlines()[1:]
    return [line[2:] if line.startswith("- ") else line for line in body if line.strip()]
