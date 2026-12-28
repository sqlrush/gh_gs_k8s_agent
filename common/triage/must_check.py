"""首诊内置必查(v1.7.7):按问题类型挑出同一条 triage 命令里就要跑的只读检查。

起因:首诊只给「照抄执行下面的 record」,模型要再花一两步(每步 20–90 秒)才去跑,
常常跑到截止线也没跑上 —— 事务号回收这类问题到收尾时台账里只有首诊的背景读数,答复只能交模板。
这里按问题类型(报错原文、现象词)和首诊自己的调度计划挑 1–2 项只读检查,triage 当场执行(must_check_run.py),
读数由 record 记进台账并编号;没跑上的(时间不够、技能失败)在收尾稿里写成「未查项」并给出可执行的入口。

类型与检查(都只读,参数只来自首诊实测或问题原文里结构明确的标识符):
  · 事务号回收 / 复制槽 / 冻结水位 → gaussdb-vacuum;
  · 事务中空闲、会话挂着不提交 → gaussdb-health --include overview,conn,xact;
  · 计划变化、语句变慢且首诊锁定了头号语句(调度计划 B_SQL)→ gaussdb-sqltune <语句号>(record 会按易变函数接着取过程定义);
  · 过程 / 函数热点(调度计划 B_PROC 点名了过程)→ gaussdb-procinfo <模式.过程>;
  · 全局索引失效、外键前导索引、表持久性等系统目录事实 → 白名单检索一次,取第一条参数填得上的直接可用条目执行
    (各类带 SQL 草稿检索,见 DRAFTS;此前按申请登记、草稿全覆盖的超集条目也执行,见 must_check_run.pick_entry)。
白名单这几类按优先级只取第一个命中的(原先插件要求恰好命中一类,分区维护里又提到删除时一类也不查)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from . import nextrec

VACUUM, PROCINFO, SQLTUNE, WHITELIST = "gaussdb-vacuum", "gaussdb-procinfo", "gaussdb-sqltune", "gaussdb-whitelist"
IDLE_ARGV = (nextrec.HEALTH, "--include", "overview,conn,xact")
MAX_CHECKS = 2

XID = re.compile(r"can['’]t fit xid into page|事务号(?:回收|回卷|冻结|跨度|耗尽)|复制槽|replication slot|catalog_xmin|"
                 r"datfrozenxid|冻结水位|wraparound", re.I)
IDLE = re.compile(r"挂着|积压|挂起|没提交|未提交|事务中空闲|空闲事务|idle in transaction", re.I)
PLAN = re.compile(r"执行计划|计划变|跑批|超时|变慢|慢了|查询|SQL", re.I)
NOT_PLAN = re.compile(r"CPU|处理器|内存|memory|OOM", re.I)
# 权限类(v1.7.7;问题里可能只写「报 permission denied」):库里的报错带 for schema / relation / table,
# 也常只说单独的 permission denied;操作系统层面的不算 —— 紧跟在「路径 / 程序名 / 引号 + 冒号」之后的
# (`"base/1/2": Permission denied`、`bash: ./gs_om: Permission denied`)、后面跟着括号的(ssh 的 `(publickey)`)、
# 同一行里写了文件路径的。ERROR: / FATAL: 后面紧跟的是库报错,照算。与插件 diagnosis-submission.js 同一口径
PRIVILEGE = re.compile(r"permission denied for (?:schema|relation|table)|(?:ERROR|FATAL|错误)[:：]\s*permission denied"
                       r"|^(?![^\n]*/[^\s/]+/)[^\n]*?(?<![A-Za-z0-9_./\\\"')]: )(?<![A-Za-z0-9_./\\\"')]:)"
                       r"permission denied(?!\s*\()|(?:表|模式).{0,16}(?:无权|权限不足)", re.I | re.M)
# 系统目录事实(与 docker/opencode-plugins/diagnosis-submission.js 的 LOOKUPS 同一组说法,按优先级排)
LOOKUPS = (
    ("dup_key", re.compile(r"重复键|主键冲突|唯一键冲突|duplicate key value", re.I),
     "主键序列与表最大键值 last_value is_called increment_by max_id", "主键序列与表里最大键值"),
    ("global_index", re.compile(r"分区.{0,20}(?:维护|删除|截断|清理|切换)|全局索引"),
     "分区表全局索引与可用性 pg_index indisusable index_usable", "分区表全局索引的可用标志"),
    ("persistence", re.compile(r"(?:重启|宕机|被杀掉|重新拉起|自动拉起|中间表|非日志表)[\s\S]{0,65}"
                               r"(?:清空|是空的|为空|空了|丢失|不见|消失|没了|没有数据)"),
     "表持久性和非日志表 pg_class relpersistence", "表的持久性（是否非日志表）"),
    ("fk_index", re.compile(r"(?:外键|父表|主表).{0,40}(?:清理|删除|慢|删)|(?:删|清理).{0,40}(?:慢|耗时|分钟)"),
     "父表外键约束和子表索引前导列 pg_constraint pg_index", "父表外键约束与子表索引的前导列"),
    ("privilege", PRIVILEGE,
     "实际角色的模式 USAGE 和表 SELECT 权限 schema_usage can_read", "实际角色的模式与表权限"),
    ("trigger", re.compile(r"触发器|(?:流水|明细).{0,16}(?:不涨|不再新增|不再更新|没有新增)"),
     "触发器定义与启用状态 pg_trigger tgenabled", "触发器的定义与启用状态"),
    ("recovery_conflict", re.compile(r"conflict with recovery|与恢复冲突|备库.{0,20}冲突", re.I),
     "备库回放冲突分类 pg_stat_database_conflicts confl_snapshot confl_lock", "备库回放冲突的分类计数"),
    ("conn_limit", re.compile(r"连接数超限|too many connections|数据库连接限额", re.I),
     "业务库连接限制 pg_database datconnlimit", "业务库的连接上限"),
)
LOOKUP_KINDS = frozenset(kind for kind, _pattern, _need, _label in LOOKUPS)
# 检索时一并给的 SQL 草稿(v1.7.7 起权限类,v1.7.8 补齐系统目录各类):「要什么」只按关键词配时,按申请登记的条目
# 列不出来,宽口径条目排在前面;草稿还会被照抄进申请,所以写法按 openGauss 5.0.3 的系统表核对过:分区表的 relkind
# 也是 'r'(没有 'p',是否分区看 pg_class.parttype,'n' 是非分区表),全局索引的可用标志是 pg_index.indisusable,
# 表的持久性是 relpersistence('u' 是非日志表),没有 pg_sequences(序列的当前值只能读序列本身,草稿先取约束列的默认值
# 定位序列)。问题里点名的「模式.表」、账号、约束名写成 {{参数}}(说明与示例取自问题原文,见 draft_params),不写成
# 字面量;没点名对象时按类别取全库(去掉系统模式)。只用来配条目和拟申请草稿,不会直接执行。
# [[…]] 里是只进申请、不进检索的细筛(对象种类、内部触发器、约束类型、子查询的关联条件):匹配器把条目既不输出、
# 也不当参数的过滤列算作没覆盖,带上它们检索,按申请登记的条目(它们把这类过滤写死在条件里)就配不上了
_OBJECT = "<对象条件>"
_SYSTEM_OF = "%s.nspname NOT IN ('pg_catalog', 'information_schema')"
_SYSTEM = _SYSTEM_OF % "n"
_REFINE = re.compile(r"\[\[(.*?)\]\]")
DRAFTS = {
    "privilege": ("SELECT n.nspname, c.relname, has_schema_privilege('{{role_name}}', n.nspname, 'USAGE') AS schema_usage, "
                  "has_table_privilege('{{role_name}}', c.oid, 'SELECT') AS can_read FROM pg_namespace n "
                  "JOIN pg_class c ON c.relnamespace = n.oid WHERE [[c.relkind IN ('r', 'v', 'm', 'f') AND ]]" + _SYSTEM
                  + " ORDER BY n.nspname, c.relname LIMIT 200"),
    "global_index": ("SELECT n.nspname, t.relname AS table_name, i.relname AS index_name, x.indisusable, x.indisvalid "
                     "FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid "
                     "JOIN pg_namespace n ON n.oid = t.relnamespace WHERE " + _OBJECT
                     + " ORDER BY n.nspname, t.relname, i.relname LIMIT 200"),
    "trigger": ("SELECT n.nspname, c.relname AS table_name, t.tgname, t.tgenabled, pg_get_triggerdef(t.oid) AS trigger_def "
                "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE [[NOT t.tgisinternal AND ]]" + _OBJECT + " ORDER BY n.nspname, c.relname, t.tgname LIMIT 200"),
    # 点名的是父表(删 / 改它很慢):按父表找引用它的外键,看子表的外键列上有没有以它开头的有效索引
    "fk_index": ("SELECT k.conname, cn.nspname AS child_schema, c.relname AS child_table, a.attname AS fk_column, "
                 "EXISTS (SELECT 1 FROM pg_index i[[ WHERE i.indrelid = k.conrelid AND i.indkey[0] = k.conkey[1] "
                 "AND i.indisvalid AND i.indpred IS NULL]]) AS has_leading_index FROM pg_constraint k "
                 "JOIN pg_class p ON p.oid = k.confrelid JOIN pg_namespace pn ON pn.oid = p.relnamespace "
                 "JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace cn ON cn.oid = c.relnamespace "
                 "JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1] "
                 "WHERE [[k.contype = 'f' AND ]]" + _OBJECT + " ORDER BY cn.nspname, c.relname, k.conname LIMIT 200"),
    # 问「库里还有没有别的表也这样」:点名的表之外,全库的非日志表一并列出
    "persistence": ("SELECT n.nspname, c.relname, c.parttype, c.relpersistence FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE [[c.relkind = 'r' AND ]]" + _OBJECT
                    + " ORDER BY n.nspname, c.relname LIMIT 200"),
    "dup_key": ("SELECT n.nspname, t.relname AS table_name, k.conname, a.attname AS column_name, "
                "pg_get_expr(d.adbin, d.adrelid) AS default_expr FROM pg_constraint k JOIN pg_class t ON t.oid = k.conrelid "
                "JOIN pg_namespace n ON n.oid = t.relnamespace JOIN pg_attribute a ON a.attrelid = t.oid "
                "AND a.attnum = k.conkey[1] LEFT JOIN pg_attrdef d ON d.adrelid = t.oid AND d.adnum = a.attnum "
                "WHERE [[k.contype IN ('p', 'u') AND ]]" + _OBJECT + " ORDER BY n.nspname, t.relname, k.conname LIMIT 200"),
}
# 草稿里 _OBJECT 换成什么:点名了「模式.表」时按参数过滤(持久性类另把全库的非日志表一并列出);主键冲突类没点名表、
# 报错里有约束名时按约束名;都没有时按类别取全库(全局索引类只看分区表);权限类没点名账号时查当前账号
_TABLE_ALIAS = {"global_index": ("n", "t"), "trigger": ("n", "c"), "fk_index": ("pn", "p"), "persistence": ("n", "c"),
                "dup_key": ("n", "t")}
_NAMED = "%s.nspname = '{{schema_name}}' AND %s.relname = '{{table_name}}'"
_NAMED_WRAP = {"persistence": "(c.relpersistence = 'u' OR %s)"}
_BY_CONSTRAINT = "k.conname = '{{constraint_name}}'"
_UNNAMED = {"persistence": "c.relpersistence = 'u' AND " + _SYSTEM, "global_index": "t.parttype <> 'n' AND " + _SYSTEM,
            "fk_index": _SYSTEM_OF % "cn"}
_ROLE_PARAM = "'{{role_name}}'"
_NO_ROLE = "current_user"
_DRAFT_PARAMS = {"schema_name": "模式名", "table_name": "表名", "role_name": "要核对权限的角色名",
                 "constraint_name": "报错里的约束名"}
# 报错原文里的约束名:duplicate key value violates unique constraint "t_voucher_pkey"
CONSTRAINT = re.compile(r"(?:unique constraint|唯一约束|主键约束)\s*[\"“「]([A-Za-z_][A-Za-z0-9_$]{0,62})[\"”」]", re.I)
# 问题里点名的账号 / 角色:「账号 rpt_user」「用户「app_ro」」「role app_ro」;只认 ASCII 标识符
ROLE = re.compile(r"(?:账号|帐号|用户名?|角色|\brole\b|\buser\b)\s*[:：]?\s*[`\"'「“]?([A-Za-z_][A-Za-z0-9_]{0,62})(?![A-Za-z0-9_])",
                  re.I)
# 问题原文里「不要查 / 只看」这类限定(与插件 allowsLookup 同一口径):有就不自动查
LIMITED = re.compile(r"(?:不(?:要|需|用|许|得)|别|勿|禁止|禁用|无需|仅|只需|只看|不再).{0,18}"
                     r"(?:查|取数|调用|白名单|检索|目录|解释|使用|登录|连库|执行|操作)|(?:白名单|旁路).{0,10}(?:关|禁)|"
                     r"多实例|两件事|do not|don't|without (?:running|querying)", re.I)
_NAME = r"[A-Za-z_][A-Za-z_0-9]{0,62}"
QUALIFIED = re.compile(r"(?<![\w$.])(%s)\.(%s)(?![\w$])" % (_NAME, _NAME), re.A)
_QUALIFIED_FULL = re.compile(r"%s\.%s" % (_NAME, _NAME), re.A)
_SID = re.compile(r"[1-9][0-9]{0,19}")


@dataclass(frozen=True)
class Check:
    """一项必查:类型、给人看的说法、record 之后的技能与参数(白名单类是检索的「要什么」、一并给的 SQL 草稿,
    以及问题里点名的账号,条目要填角色参数时用它)。"""
    kind: str
    label: str
    argv: Tuple[str, ...]
    need: str = ""
    draft: str = ""
    role: str = ""
    params: Tuple[str, ...] = ()       # 草稿里 {{参数}} 的申请写法(draft_params),拟申请时填进 params
    proposal: str = ""                 # 拟申请用的 SQL(草稿加上只进申请的细筛,见 DRAFTS 的 [[…]])

    @property
    def skill(self) -> str:
        return self.argv[0]

    @property
    def lookup(self) -> bool:
        return self.skill == WHITELIST


def qualified_name(text: str) -> str:
    """问题里第一个「模式.对象」(不取 pg_ / information_schema 的系统对象);没有返回空。"""
    for m in QUALIFIED.finditer(text or ""):
        if m.group(1).lower() not in ("pg_catalog", "information_schema") and not m.group(1).lower().startswith("pg_"):
            return "%s.%s" % (m.group(1), m.group(2))
    return ""


def _branch_checks(query: str, branches: Iterable[Any]) -> List[Check]:
    """首诊调度计划里已经点名参数的计划 / 过程分支(B_SQL 带语句号、B_PROC 带模式.过程)。"""
    out = []
    for branch in branches or ():
        skill, args = getattr(branch, "skill", ""), tuple(getattr(branch, "args", ()) or ())
        target = args[-1] if args else ""
        if getattr(branch, "stdin", ""):
            continue
        if skill == SQLTUNE and _SID.fullmatch(target) and PLAN.search(query) and not NOT_PLAN.search(query):
            out.append(Check("plan", "语句 %s 的执行计划与执行历史" % target, (SQLTUNE, target)))
        elif skill == PROCINFO and _QUALIFIED_FULL.fullmatch(target):
            out.append(Check("proc", "过程 %s 的定义与易变性" % target, (PROCINFO, target)))
    return out


def role_name(text: str) -> str:
    """问题里第一个点名的账号 / 角色(ASCII 标识符);没有返回空。"""
    m = ROLE.search(text or "")
    return m.group(1) if m else ""


def constraint_name(text: str) -> str:
    """报错原文里的约束名(ASCII 标识符);没有返回空。"""
    m = CONSTRAINT.search(text or "")
    return m.group(1) if m else ""


def _full_draft(kind: str, name: str = "", constraint: str = "", role: str = "") -> str:
    """这一类的 SQL 草稿(含 [[细筛]]):点名的对象、账号、约束名写成 {{参数}};没有这一类的草稿时为空。"""
    template = DRAFTS.get(kind, "")
    if not role:
        template = template.replace(_ROLE_PARAM, _NO_ROLE)
    if _OBJECT not in template:
        return template
    if name:
        where = _NAMED_WRAP.get(kind, "%s") % (_NAMED % _TABLE_ALIAS[kind])
    elif kind == "dup_key" and constraint:
        where = _BY_CONSTRAINT
    else:
        where = _UNNAMED.get(kind, _SYSTEM)
    return template.replace(_OBJECT, where)


def drafts(kind: str, name: str = "", constraint: str = "", role: str = "") -> Tuple[str, str]:
    """(检索用的草稿, 申请用的 SQL):检索的去掉 [[细筛]],申请的保留;没有这一类的草稿时都为空。"""
    full = _full_draft(kind, name, constraint, role)
    return _REFINE.sub("", full), _REFINE.sub(r"\1", full)


def draft_params(draft: str, name: str = "", role: str = "", constraint: str = "") -> Tuple[str, ...]:
    """草稿里用到的 {{参数}} 的申请写法「名:类型:说明:示例」,示例取自问题原文;取不到示例的不写(申请时自己补)。"""
    parts = name.split(".") if name else ["", ""]
    values = {"schema_name": parts[0], "table_name": parts[-1], "role_name": role, "constraint_name": constraint}
    return tuple("%s:String:%s:%s" % (key, label, values[key]) for key, label in _DRAFT_PARAMS.items()
                 if "{{%s}}" % key in draft and values[key])


def _lookup_check(query: str) -> Optional[Check]:
    for kind, pattern, need, label in LOOKUPS:
        if pattern.search(query):
            name, role, constraint = qualified_name(query), role_name(query), constraint_name(query)
            draft, proposal = drafts(kind, name, constraint, role)
            return Check(kind, label + ("（%s）" % name if name else ""), (WHITELIST,), need + (" " + name if name else ""),
                         draft, role, draft_params(proposal, name, role, constraint), proposal)
    return None


def question_checks(query: str) -> List[Check]:
    """只看问题原文就能定的必查(收尾时也用它列未查项)。"""
    query = query or ""
    if LIMITED.search(query):
        return []
    out = []
    if XID.search(query):
        out.append(Check("xid", "复制槽、最老事务与冻结水位", (VACUUM,)))
    if IDLE.search(query):
        out.append(Check("idle_txn", "事务中空闲会话按语句的分组", IDLE_ARGV))
    found = _lookup_check(query)
    return out + ([found] if found else [])


def plan(query: str, branches: Iterable[Any] = (), available: Sequence[str] = ()) -> Tuple[Check, ...]:
    """本次首诊要当场跑的必查,按「问题原文定的 → 调度计划点名的」排,去重,最多 MAX_CHECKS 项;
    available 给了时只留 record 能用的技能。"""
    if LIMITED.search(query or ""):
        return ()
    usable = set(available)
    picked, seen = [], set()
    for check in question_checks(query) + _branch_checks(query or "", branches):
        if (usable and check.skill not in usable) or check.argv + (check.need,) in seen:
            continue
        seen.add(check.argv + (check.need,))
        picked.append(check)
    return tuple(picked[:MAX_CHECKS])


def covered(check: Check, items: Iterable[Any]) -> bool:
    """台账里已经有这项检查的实测:同一技能 record 记下的(白名单类看 run;带参数的看对象里有没有这个参数)。"""
    for it in items or ():
        source = str(getattr(it, "source", "") or "")
        if nextrec.record_source(it) != "record:" + check.skill:
            continue
        if check.lookup:
            if source.startswith("record:%s run" % WHITELIST):
                return True
        elif len(check.argv) == 1 or check.argv == IDLE_ARGV:
            return True
        elif check.argv[1] in (getattr(it, "objects", ()) or ()) or check.argv[1] in str(getattr(it, "summary", "")):
            return True
    return False


def unchecked(query: str, items: Iterable[Any]) -> List[Check]:
    """按问题类型该查、台账里还没有实测的必查。"""
    items = tuple(items or ())
    return [c for c in question_checks(query) if not covered(c, items)]


def entry(check: Check) -> str:
    """给人看的可执行入口:技能名与参数;白名单类写检索的「要什么」。"""
    if check.lookup:
        return '%s search --need "%s"' % (WHITELIST, check.need)
    return " ".join(check.argv)
