"""指定查询计划的建索引处置(1.6.2):索引扫描的等值列排在范围列之后。

**为什么要有。** 首诊原先只在「全表扫描 + 简单等值过滤 + 该列无索引」时给建索引,其余计划一律 P2 复查。
另一类常见的慢法是走了索引、却扫了一大段:索引按 (范围列, 等值列) 建,Index Cond 里两个条件都在,
可 B-tree 只能用「打头列上的等值条件,加第一个不是等值的列上的条件」缩小扫描范围(btcostestimate 的
indexBoundQuals,与 gaussdb-sqltune indexquals.boundary_quals 同一口径),范围列后面那一列上的等值条件
只在扫到的索引项上逐条判断。范围一宽,要扫的索引项就是那一段的全部。把等值列提到范围列前面的索引才对症。

**什么时候给。** 计划节点是索引扫描、Index Cond 里有「范围列之后的等值条件」,且索引目录里没有以这个
等值列打头的索引:给 (等值列, 范围列) 的建索引处置,线上用 CREATE INDEX CONCURRENTLY,需审批、由 DBA 人工执行。
计划证据带「突然变慢」时定 P0 止血,否则 P1 根治;同一语句同时是此刻 CPU 集中的那条时,也排到 P0。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import List, Optional, Sequence, Tuple

from .. import action_risk
from ..skillrecord import analyze_moment

RANGE_OPS = ("<", "<=", ">", ">=")
_EQ_OPS = ("=", "isnull", "saop")            # btcostestimate 里算「这一列是等值」的
_CMP = re.compile(r">=|<=|<>|!=|=|<|>")
_AND = re.compile(r"\s+AND\s+", re.I)
_IS_NULL = re.compile(r"^(.*?)\s+IS\s+(NOT\s+)?NULL$", re.I | re.S)
_IDENT = r'(?:"[^"]+"|[A-Za-z_][A-Za-z0-9_$]*)'
_COLUMN = re.compile(r'^(?:' + _IDENT + r'\.)*"?([A-Za-z_][A-Za-z0-9_$]*)"?$')
_SCAN = re.compile(r"\bIndex(?:\s+Only)?\s+Scan(?:\s+Backward)?\s+using\s+(" + _IDENT + r")\s+on\s+(" + _IDENT
                   + r"(?:\." + _IDENT + r")*)", re.I)
_BITMAP = re.compile(r"\bBitmap\s+Index\s+Scan\s+on\s+(" + _IDENT + r")", re.I)
_INDEX_DEF = re.compile(r"\bINDEX\s+(?:CONCURRENTLY\s+)?(" + _IDENT + r")\s+ON\s+(?:ONLY\s+)?(" + _IDENT
                        + r"(?:\." + _IDENT + r")*)\s*(?:USING\s+\w+\s*)?\(", re.I)
_SUDDEN = re.compile(r"突然变慢")
_SUDDEN_DENIED = re.compile(r"没有|未|无|不了|判不")
_LITERAL = re.compile(r"'(?:[^']|'')*'?|(?<![\w$])[-+]?\d+(?:\.\d+)?(?![\w$])|\$\d+")

TITLE = "指定查询的索引扫描先按范围列取行，排在后面的等值条件不缩小扫描范围"
VERIFY = ("在测试库对比建索引前后的执行计划和实测耗时：新计划先按等值列定位、再取范围，要扫的索引项明显减少；"
          "上线后复查该语句的耗时。")
URGENT_VERIFY = "测试库验证新计划先按等值列定位、要扫的索引项明显减少；线上建好后复查该语句的耗时与实例 CPU 是否回落。"
CHANGE_VERIFY = "上线前后该语句的计划是否变化、它要用的索引现在是否还在，都有结论。"


def _online_risk() -> str:
    """风险与 common/action_risk 的 create_index_concurrently 同一套(锁级别不写数字:数字要出自实测)。"""
    card = action_risk.assess_table_ddl("create_index_concurrently", {})
    lock = re.sub(r"[（(][^()（）]*[)）]", "", card.lock_level).strip()
    note = card.notes[0] if card.notes else ""
    return ("在线建索引只持 %s，%s；但大表上耗时长，期间多占磁盘读写、CPU 和空间，并多写日志，备机回放也跟着增加；"
            "建索引失败会留下 INVALID 索引，要先删掉再重建；建好后每次写入都要多维护这个索引。") % (lock, note)


INDEX_RISK = _online_risk()


@dataclass(frozen=True)
class Clause:
    column: str = ""
    op: str = "other"


@dataclass(frozen=True)
class Reorder:
    """索引扫描里「范围列之后的等值条件」:proposal 是建议的新索引列序,covered 表示目录里已有以等值列打头的索引。"""
    table: str
    index: str
    equal: Tuple[str, ...]
    range_column: str
    proposal: Tuple[str, ...]
    covered: bool


# ---------------------------------------------------------------- 解析(与 sqltune indexquals 同一口径,只取列与运算符)

def _closing(text: str, start: int) -> int:
    depth, quote = 0, False
    for i in range(start, len(text)):
        ch = text[i]
        if quote:
            quote = ch != "'"
        elif ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
    return -1


def _strip_parens(text: str) -> str:
    body = (text or "").strip()
    while body.startswith("(") and _closing(body, 0) == len(body) - 1:
        body = body[1:-1].strip()
    return body


def _top_mask(text: str) -> List[bool]:
    mask, depth, quote = [], 0, False
    for ch in text:
        if quote:
            quote = ch != "'"
            mask.append(False)
            continue
        if ch == "'":
            quote = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        mask.append(depth == 0 and ch not in "'()")
    return mask


def _split_top(text: str, sep: "re.Pattern[str]") -> List[str]:
    body = _strip_parens(text)
    if not body:
        return []
    mask, parts, start = _top_mask(body), [], 0
    for match in sep.finditer(body):
        if all(mask[match.start():match.end()]):
            parts.append(body[start:match.start()])
            start = match.end()
    parts.append(body[start:])
    return [p.strip() for p in parts if p.strip()]


def _peel(text: str) -> str:
    body = (text or "").strip()
    while True:
        body = _strip_parens(body)
        mask = _top_mask(body)
        cut = max((i for i in range(len(body) - 1) if body[i:i + 2] == "::" and mask[i]), default=-1)
        if cut < 0:
            return body
        body = body[:cut]


def _column_of(text: str) -> str:
    match = _COLUMN.match(_peel(text))
    return match.group(1).lower() if match else ""


def parse_clause(text: str) -> Clause:
    body = _strip_parens(text)
    null_test = _IS_NULL.match(body)
    if null_test:
        return Clause(_column_of(null_test.group(1)), "other" if null_test.group(2) else "isnull")
    mask = _top_mask(body)
    found = next((m for m in _CMP.finditer(body) if mask[m.start()]), None)
    if found is None:
        return Clause()
    column, op, rhs = _column_of(body[:found.start()]), found.group(0), body[found.end():].strip()
    if re.match(r"^(ANY|ALL)\s*\(", rhs, re.I):
        return Clause(column, "saop" if op == "=" and rhs[:3].upper() == "ANY" else "other")
    return Clause(column, "other" if op in ("<>", "!=") else op)


def boundary_quals(clauses: Sequence[Clause], index_columns: Sequence[str]) -> Tuple[Clause, ...]:
    """btcostestimate 的 indexBoundQuals:等值前缀,加第一个不是等值的那一列,到此为止。"""
    out: List[Clause] = []
    for column in index_columns:
        here = [c for c in clauses if c.column == column]
        if not here:
            break
        out.extend(here)
        if not any(c.op in _EQ_OPS for c in here):
            break
    return tuple(out)


def _bare(name: str) -> str:
    return name.rpartition(".")[2].strip('"').lower()


def _index_columns(body: str) -> Tuple[str, ...]:
    """索引定义括号里的列;遇到表达式列就停(它之后的列不参与这里的判断)。"""
    columns = []
    for part in _split_top("(" + body + ")", re.compile(r",")):
        match = re.match(r'^("[^"]+"|[A-Za-z_][A-Za-z0-9_$]*)(?:\s|$)', part.strip())
        if not match:
            break
        columns.append(match.group(1).strip('"').lower())
    return tuple(columns)


def catalog(indexes_text: str) -> Tuple[Tuple[str, str, Tuple[str, ...]], ...]:
    """「已核对索引目录」里的 (索引名, 表名, 列序)。"""
    found = []
    for match in _INDEX_DEF.finditer(indexes_text):
        close = _closing(indexes_text, match.end() - 1)
        if close < 0:
            continue
        found.append((_bare(match.group(1)), _bare(match.group(2)), _index_columns(indexes_text[match.end():close])))
    return tuple(found)


def _scan_conds(operators: str):
    """(索引名, 表名或空, Index Cond 原文):每个索引扫描节点下的 Index Cond。"""
    current = None
    for line in operators.splitlines():
        scan, bitmap = _SCAN.search(line), _BITMAP.search(line)
        if scan or bitmap:
            current = (_bare(scan.group(1)), _bare(scan.group(2))) if scan else (_bare(bitmap.group(1)), "")
            continue
        if "->" in line:
            current = None
            continue
        cond = re.match(r"\s*Index Cond:\s*(.+)$", line)
        if current and cond:
            yield current[0], current[1], cond.group(1).strip().rstrip("。").strip()


def _split_summary(summary: str) -> Tuple[str, str]:
    """计划证据摘要 → (计划段, 索引目录段)。"""
    plan = re.split(r"(?:估算|实际)执行计划[：:]|运行态计划（[^）]*）[：:]", summary, maxsplit=1)
    if len(plan) != 2:
        return "", ""
    operators, _, indexes = plan[1].partition("已核对索引目录")
    return operators, indexes.lstrip("：:").partition("。")[0]


def reorder(summary: str, table: str = "") -> Optional[Reorder]:
    """计划里第一处「范围列之后的等值条件」;table 给了时只看这张表上的扫描。"""
    operators, indexes = _split_summary(summary)
    known = catalog(indexes)
    for index, relation, cond in _scan_conds(operators):
        entry = next((e for e in known if e[0] == index), None)
        if entry is None or (table and _bare(table) not in (relation or entry[1], entry[1])):
            continue
        found = _reorder_of(entry, cond, known)
        if found:
            return found
    return None


def _reorder_of(entry, cond: str, known) -> Optional[Reorder]:
    index, relation, columns = entry
    clauses = tuple(parse_clause(part) for part in _split_top(cond, _AND))
    bound = boundary_quals(clauses, columns)
    if not bound or any(c.op in _EQ_OPS for c in bound if c.column == bound[-1].column):
        return None
    range_column = bound[-1].column
    if not all(c.op in RANGE_OPS for c in bound if c.column == range_column):
        return None
    prefix = tuple(dict.fromkeys(c.column for c in bound if c.column != range_column))
    later = columns[columns.index(range_column) + 1:]
    equal = tuple(col for col in later if any(c.column == col and c.op == "=" for c in clauses if c not in bound))
    if not equal:
        return None
    lead = (*prefix, equal[0])
    covered = any(tbl == relation and cols[:len(lead)] == lead for _, tbl, cols in known)
    return Reorder(relation, index, equal, range_column, (*prefix, *equal, range_column), covered)


def sudden(summary: str) -> bool:
    """计划证据写着「突然变慢」(排除「没有突然变慢」「判不了突然变慢」这类否定)。"""
    return any(not _SUDDEN_DENIED.search(summary[max(0, m.start() - 8):m.start()]) for m in _SUDDEN.finditer(summary))


# ---------------------------------------------------------------- 处置文字

def index_text(table: str, columns: str, *, urgent: bool) -> str:
    head = "为 %s 建立 (%s) 索引" % (table, columns)
    if urgent:
        return head + "：先在测试库验证，再由 DBA 走变更、用在线方式（CREATE INDEX CONCURRENTLY）建索引（需人工执行）。"
    return (head + "：先在测试库用原语句和同一绑定值对照计划与耗时；验证有效后经审批，线上由 DBA 用 "
            "CREATE INDEX CONCURRENTLY 在线建索引（需人工执行）。")


def urgent(action, table: str):
    """同一语句此刻吃 CPU、或计划证据带「突然变慢」:建索引排到 P0 止血,话术改成测试库验证后走变更在线建。"""
    match = re.search(r"\(([^()]+)\)\s*索引", action.text)
    if not match:
        return action
    return replace(action, priority="P0", role="止血", text=index_text(table, match.group(1), urgent=True),
                   verify=URGENT_VERIFY, risk_reason=INDEX_RISK)


def _shape(sql: str) -> str:
    body = re.sub(r"\s+", " ", _LITERAL.sub("?", str(sql or ""))).strip().lower()
    return body.rstrip(";… ").strip()


def same_statement(plan_item, cpu_item) -> bool:
    """计划证据的语句与此刻 CPU 集中的那条是同一条:表相同,去掉常量后的写法互为前缀(采样里的正文会被截断)。"""
    if not plan_item.objects:
        return False
    table = str(plan_item.objects[0]).lower()
    if table not in {str(o).lower() for o in cpu_item.objects}:
        return False
    sql = plan_item.summary.partition("。")[0].removeprefix("本次语句 ")
    brief = cpu_item.summary.rpartition("；语句 ")[2] if "；语句 " in cpu_item.summary else ""
    plan_shape, cpu_shape = _shape(sql), _shape(brief)
    if not cpu_shape:
        return True
    return bool(plan_shape) and (plan_shape.startswith(cpu_shape) or cpu_shape.startswith(plan_shape))


def change_check_text(item) -> str:
    """问题带上线 / 变更时 CPU 头号语句的复查:上线前后的计划与索引。"""
    tables = [str(o) for o in item.objects[1:] if "." in str(o)]
    where = "（%s）" % "、".join(tables) if tables else ""
    return ("核对上线（变更）前后语句 %s 的计划与索引：取它此刻的执行计划，再取同表%s其他语句上线前的历史计划，"
            "与现在的索引清单对照，看是否少了它要用的索引、或换了计划。") % (item.objects[0], where)


# ---------------------------------------------------------------- 计划突变且通用计划在倾斜列上低估(v1.7.3 rc8)
# 计划证据(sqltune ledgerfacts)里同时有「计划变化」与「通用计划估算」两句实测时才给:止血二选一(语句级 SQL PATCH 绑
# use_cplan / 应用账号级 plan_cache_mode),外加根治方向。语句号只取计划证据记下的编号,账号只取同一语句的长语句读数里
# 记下的数据库账号,取不到写「应用账号」。不给调大超时、全局关嵌套循环、关自动分析这类处置。
_FLIP_ID = re.compile(r"本次语句的编号\(unique_sql_id\):(-?\d+)")
_ACCOUNT = re.compile(r"^会话 pid=\d+（[^，（）]+，([A-Za-z_][A-Za-z0-9_$]*)）的语句 (-?\d+) ")
APP_ACCOUNT = "应用账号"
CUSTOM_PARAM = "plan_cache_mode"
MANUAL = "由 DBA 走紧急变更审批后人工执行"
ANALYZE_CAVEAT = "手工 ANALYZE 虽会让缓存计划重建，但不保证翻回原来的计划，只能当权宜，之后要复核"
PATCH_VERIFY = "复查这条语句之后的执行：语句历史里的计划回到按值规划的连接方式，单次耗时回落到平时的量级。"
# 补丁只管之后新生成的计划(v1.7.3 rc8):已经在跑的那几次仍走原计划,要取消后重跑;只取消不打补丁,重跑仍是原计划
IN_FLIGHT = "已经在跑的那几次不会换计划，打完补丁要把它们取消后重跑；只取消、不打补丁，重跑还是原来的计划"
PATCH_RISK = ("每次执行都按绑定值重新生成计划，解析开销略增；补丁按语句号匹配，语句写法一变就不再生效。"
              + IN_FLIGHT + "。" + ANALYZE_CAVEAT + "。")
CUSTOM_VERIFY = "该账号的连接重连后，复查这条语句的计划按绑定值生成、单次耗时回落到平时的量级。"
CUSTOM_RISK = ("该账号下所有预编译语句都改成每次按值规划，解析开销上升；只对新建连接生效，已建好的连接要重连才用上。"
               + ANALYZE_CAVEAT + "。")
FIX_TEXT = ("根治方向：固化这条语句的计划（语句级提示长期保留，或按计划管理固定）；倾斜列上的取值不再走缓存的通用计划"
            "（应用对高频值按值执行）；必要时，核实是否需要补索引，让两种连接方式都不至于大幅变慢；"
            "把这条语句纳入计划变化监控，计划再变时及时发现。")
FIX_VERIFY = "分别用高频值与一般取值执行这条语句，计划与耗时都稳定；计划变化监控能报出这条语句的计划切换。"
FIX_RISK = "应用改调用方式要发版；长期固化计划后数据分布变了要重新评估。"


def generic_flip(summary: str) -> bool:
    """计划证据同时带「计划变化」与「通用计划在倾斜列上的估算」两句实测。"""
    return analyze_moment.CHANGE_HEAD in summary and analyze_moment.SKEW_HEAD in summary


def custom_plan_ready(summary: str) -> bool:
    """账号级止血要调的参数在计划证据里有读数:证据门(grounding._parameter_scope)要求调参处置的参数出现在所挂根因的
    实测里。sqltune 的相关参数清单不含它,没有读数时这条不给,免得一选就被退回。"""
    return CUSTOM_PARAM in (summary or "")


def flip_sql_id(summary: str) -> str:
    """计划证据记下的语句编号(unique_sql_id);没记时空串。"""
    found = _FLIP_ID.search(summary or "")
    return found.group(1) if found else ""


def account_of(summary: str, sql_id: str) -> str:
    """长语句读数「会话 pid=N（应用名，账号）的语句 <编号> ……」里同一语句的数据库账号;两项不全或语句不同时空串。"""
    found = _ACCOUNT.search(summary or "")
    return found.group(1) if found and sql_id and found.group(2) == sql_id else ""


def patch_text(sql_id: str, alternative: bool = False) -> str:
    """语句级止血(alternative:同时给了账号级那条)。做法放在一个分句里、以语句号结尾:证据门(corrections.action_step)
    按分句采用,做法分句要点得出对象。函数不写成「包.函数」:带点的名字会被证据门当成对象,与根因实测的对象对不上。"""
    head = "止血（与账号级设置二选一）" if alternative else "止血"
    return ("%s：用 DBE_SQL_UTIL 包的 create_hint_sql_patch 创建 SQL PATCH 把 use_cplan 提示按 unique_sql_id 绑定到语句 %s，"
            "补丁名可取 cplan_%s，让这条语句每次按绑定值生成定制计划、不改应用代码；%s。") % (
                head, sql_id, sql_id.lstrip("-"), MANUAL)


def patch_rollback(sql_id: str) -> str:
    return "用 DBE_SQL_UTIL 包的 drop_sql_patch 删除补丁 cplan_%s" % sql_id.lstrip("-")


def custom_plan_text(account: str) -> str:
    """应用账号级止血;账号只在读数里有时点名并给出命令。"""
    who = "%s %s" % (APP_ACCOUNT, account) if account else APP_ACCOUNT
    command = "ALTER USER %s SET plan_cache_mode = force_custom_plan，" % account if account else ""
    return ("止血（与语句级 SQL PATCH 二选一）：把%s的 plan_cache_mode 设为 force_custom_plan（%s账号级设置，"
            "只对新建连接生效，设置后提醒应用重连）；%s。") % (who, command, MANUAL)


def custom_plan_rollback(account: str) -> str:
    return ("ALTER USER %s RESET plan_cache_mode，撤销该账号上的这项设置" % account if account
            else "撤销应用账号上的这项账号级设置")

