"""申请登记前:白名单里有此前按申请登记的条目(ext.*)与这条申请相关、本会话还没执行,或本会话已经执行过这类条目时,
先退回一次(v1.7.3 rc7)。

**为什么要有。** 按申请登记的条目是为同类缺口拟好、已由人工审核加进白名单的 SQL。实测轨迹里常见两种绕过:
1. 检索草稿读的是别的视图(或本实例没有的视图),登记条目没排进候选,模型就直接申请了 —— 而登记条目读的正是同一批对象;
2. 已经执行过登记条目、拿到了能下结论的数据,又为「排除其他方向」「补全范围」再申请一条。
两种都让人工多审一条用不上的 SQL。

**怎么认相关。** 只看可执行的登记条目,满足其一:
- 条目读的业务对象(带模式名、不是系统视图)出现在申请 SQL 的数据来源里,或在申请的说明文字里点名;
- 条目与申请 SQL 共用一个不常见的系统目录(GENERIC_SOURCES 之外,按同义视图归一;通用系统视图同时算它的基础目录
  (VIEW_BASES,如 pg_indexes 建在 pg_index 上),申请用到视图独有、从基础目录推不出的列时不算);
- 说明文字点名了业务对象、条目按参数过滤对象名列(NAME_COLUMNS),且与申请 SQL 至少共用一个数据来源。

**怎么拦。** 每个会话只退回一次(propose 抛 ProposalRejected,不占申请次数),之后照常放行;已有同指纹的申请不查。
本会话执行过哪些条目按 run 的取数缓存认(runcache.entries_run)。不认具体对象名、列名的取值。

**同一对象不再受理(v1.7.3 rc9)。** 本会话已成功执行过的登记条目与这条申请覆盖同一对象时,每次都退回、不放行
(executed_same):金题实测里退回一次后模型都原样重交,为「补全范围」多申请一条。同一对象只认申请 SQL 本身:
- 条目读的业务对象(模式.对象)也是申请 SQL 的数据来源;
- 执行条目时填的对象类参数(角色、模式、表、序列……,取值是标识符;库名路由、行数上限、数值不算)出现在申请 SQL 里。
说明文字里提到的对象不算(常是「已从条目 #N 拿到 …」这类交代);不是同一对象的照旧只退回一次。
"""
from __future__ import annotations

import hashlib
import re
from typing import Dict, Iterable, List, Mapping, Sequence, Set, Tuple

from ..grmp import routing
from . import sqlparse, syscols
from .catalog import WlEntry
from .match import GENERIC_SOURCES, canon
from .propose_hold import system_scope

KIND = "proposed_entry_first"
ERROR = "先用此前按申请登记的条目，再决定要不要申请"

# 通用系统视图 → (它的基础目录, 视图独有、从基础目录推不出的列)。只收系统视图,不收业务对象。
VIEW_BASES: Dict[str, Tuple[str, frozenset]] = {
    "pg_indexes": ("pg_index", frozenset()),
    "pg_stats": ("pg_statistic", frozenset({"most_common_vals", "most_common_freqs", "histogram_bounds",
                                             "most_common_elems", "most_common_elem_freqs", "elem_count_histogram"})),
    "information_schema.table_constraints": ("pg_constraint", frozenset()),
    "information_schema.referential_constraints": ("pg_constraint", frozenset()),
    "information_schema.key_column_usage": ("pg_constraint", frozenset()),
    "information_schema.constraint_column_usage": ("pg_constraint", frozenset()),
    "information_schema.routines": ("pg_proc", frozenset()),
}
NAME_COLUMNS = frozenset({"nspname", "relname", "schemaname", "tablename", "schema_name", "table_name", "proname",
                          "conname", "indexrelname", "sequencename", "viewname", "typname", "rolname", "usename"})
MAX_LISTED = 3
_QUALIFIED = re.compile(r"(?<![\w.$])([a-z_][a-z0-9_$]*)\.([a-z_][a-z0-9_$]*)(?![\w.$(])")
RECORD_HINT = ("python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py record --session <句柄> --ledger <本轮台账> "
               "-- gaussdb-whitelist run --id %s%s")
UNRUN = ("#%s（%s）是此前按申请登记的条目（为同类缺口拟的 SQL，已由人工审核加进白名单），%s，本会话还没执行过：先执行它（%s），"
         "按它的输出看能不能下结论；执行过以后，同一对象的申请本会话不再受理，它确实不够、这条申请读的是别的对象时再原样重交")
RAN = ("本会话已执行过此前按申请登记的条目 %s：它就是为同类缺口登记的 SQL。先按它的输出下结论 —— 根因已能由实测确证时，"
       "没核对的其余方向在回答里写「本次未核对」，不为排除它们或补全范围再申请；它的输出确实不够、这条申请会改变结论，再原样重交")
ONCE = "这次退回不占申请次数；本会话只退回这一次"
SAME_ERROR = "本会话已执行过覆盖同一对象的登记条目，不再为这一对象另行申请"
SAME = ("#%s（%s）%s，本会话已成功执行过：它就是为这一对象登记、已由人工审核加进白名单的 SQL。按它的输出下结论；"
        "它没覆盖到的方向在回答里写「本次未核对」，不为补全范围或排除其他方向另行申请")
SAME_NOTE = "这次退回不占申请次数；本会话里同一对象的申请都会这样退回，改读别的对象时照常受理"
# 执行条目时填的参数里,哪些算「对象」:参数名带角色、账号、模式、表、序列、索引、视图、函数、复制槽这类词或以 name 结尾
_OBJECT_ARG = re.compile(r"(?:^|_)(?:role|rol|user|usename|owner|schema|nsp|nspname|table|tab|tbl|rel|relname|seq|"
                         r"sequence|index|idx|view|func|function|proc|procedure|obj|object|slot|trigger|tg)(?:_|$)|name$",
                         re.I)
_SCHEMA_ARG = re.compile(r"(?:^|_)(?:schema|nsp|nspname)(?:_|$)", re.I)
_IDENT_ARG = re.compile(r"^[a-z_][a-z0-9_$]*(?:\.[a-z_][a-z0-9_$]*)?$", re.I)
_FLAG_ARG = frozenset({"t", "f", "true", "false", "on", "off", "yes", "no"})
MIN_ARG_CHARS = 3


def _user_objects(names: Iterable[str]) -> Set[str]:
    """带模式名、不属于系统模式 / 系统前缀的对象名(小写)。"""
    schemas, prefixes = system_scope(syscols.load())
    out: Set[str] = set()
    for name in names:
        schema, _, short = name.lower().rpartition(".")
        if schema and schema not in schemas and schema not in ("pg_catalog", "information_schema") \
                and not short.startswith(prefixes):
            out.add("%s.%s" % (schema, short))
    return out


def named_objects(texts: Sequence[str]) -> Set[str]:
    """说明文字里点名的业务对象(模式.对象)。"""
    found = ("%s.%s" % m.groups() for t in texts for m in _QUALIFIED.finditer((t or "").lower()))
    return _user_objects(found)


def reach(sources: Iterable[str], refs: Iterable[str] = ()) -> Dict[str, str]:
    """数据来源(按同义视图归一) → 经由的系统视图(本身就是来源时为空串)。通用系统视图同时算它的基础目录;
    refs(用到的列)里有视图独有的列时,这个视图不归到基础目录。"""
    used = {r.lower() for r in refs}
    direct = {canon(s) for s in sources}
    via = {VIEW_BASES[v][0]: v for v in sorted(direct)
           if v in VIEW_BASES and not (VIEW_BASES[v][1] & used) and VIEW_BASES[v][0] not in direct}
    return {**via, **{d: "" for d in direct}}


def _shared(mine: Dict[str, str], theirs: Dict[str, str]) -> List[str]:
    """两边共用的不常见数据来源;经由系统视图才共用的,注明是哪个视图建在它上面。"""
    common = (set(mine) & set(theirs)) - GENERIC_SOURCES
    out: List[str] = []
    for name in sorted(common):
        views = sorted({v for v in (mine[name], theirs[name]) if v})
        if set(views) & common:          # 视图本身也共用,只列视图
            continue
        out.append("%s（%s 建在它上面）" % (name, "、".join(views)) if views else name)
    return out


def _relation(e: WlEntry, sources: Dict[str, str], user: Set[str], named: Set[str]) -> str:
    """条目与申请相关时返回一句缘由,不相关返回空串。sources 是申请的 reach()。"""
    p = e.parsed
    mine = reach(p.sources)
    own_user = _user_objects(p.sources)
    hit = sorted(own_user & (user | named))
    if hit:
        return "读的正是 %s" % "、".join(hit)
    shared = _shared(mine, sources)
    if shared:
        return "与这条申请共用数据来源 %s" % "、".join(shared)
    direct = {n for n, v in sources.items() if not v}
    by_name = [prm for prm, cols in p.param_filters if set(c.lower() for c in cols) & NAME_COLUMNS]
    if named and by_name and {n for n, v in mine.items() if not v} & direct:
        return "可按参数 %s 取说明里点名的 %s" % ("、".join(by_name), "、".join(sorted(named)[:2]))
    return ""


def related(entries: Sequence[WlEntry], parsed: sqlparse.Parsed, texts: Sequence[str]
            ) -> List[Tuple[WlEntry, str]]:
    """与这条申请相关、可执行的登记条目及缘由(按清单顺序)。"""
    sources = reach(parsed.sources, parsed.refs)
    user, named = _user_objects(parsed.sources), named_objects(texts)
    out: List[Tuple[WlEntry, str]] = []
    for e in entries:
        if not (e.from_proposal and e.runnable and e.parsed.sources):
            continue
        why = _relation(e, sources, user, named)
        if why:
            out.append((e, why))
    return out


def _param_hint(e: WlEntry) -> str:
    return "".join(" --param %s=<%s>" % (p.name, p.type) for p in e.user_params)


# 本问题执行次数已用完时不退回,只在 propose 回包里提示(v1.7.3 rc9):退回叫先执行登记条目,可这时已经执行不了
EXHAUSTED = ("白名单里有此前按申请登记、与这条申请相关的条目 %s，但本问题执行次数已用完，这次没法执行它：申请照常登记；"
             "回答里写明这条登记条目可取这项数据、本次未执行")


def exhausted_note(unrun: Sequence[Tuple[WlEntry, str]]) -> str:
    """执行次数用完时代替退回的一句;没有没执行过的相关登记条目时为空串。"""
    return EXHAUSTED % "、".join("#%s（%s）" % (e.id, e.name) for e, _why in unrun[:MAX_LISTED]) if unrun else ""


def problems(unrun: Sequence[Tuple[WlEntry, str]], ran: Sequence[WlEntry]) -> List[str]:
    """退回时列出的几句:没执行过的相关登记条目逐条叫先执行;都执行过的叫先按输出下结论。"""
    if unrun:
        return [UNRUN % (e.id, e.name, why, RECORD_HINT % (e.id, _param_hint(e))) for e, why in unrun[:MAX_LISTED]] \
            + [ONCE]
    if ran:
        return [RAN % "、".join("#%s（%s）" % (e.id, e.name) for e in ran[:MAX_LISTED]), ONCE]
    return []


def _object_args(values: Mapping[str, str]) -> List[str]:
    """执行条目时填的对象类参数取值(小写);库名路由、数值、布尔、过短的不算。有模式以外的对象参数(表、角色、序列……)
    时只认它们 —— 同一模式下的别的对象不算同一对象;只有模式参数时才认模式。"""
    found = []
    for name, value in values.items():
        text = str(value or "").strip().lower()
        if name == routing.PARAM or not _OBJECT_ARG.search(name) or not _IDENT_ARG.match(text):
            continue
        if len(text) >= MIN_ARG_CHARS and text not in _FLAG_ARG:
            found.append((text, bool(_SCHEMA_ARG.search(name))))
    specific = [v for v, schema in found if not schema]
    return specific or [v for v, _schema in found]


def _in_sql(value: str, sql: str) -> bool:
    return bool(re.search(r"(?<![\w$.])" + re.escape(value) + r"(?![\w$])", sql))


def same_object(e: WlEntry, values: Mapping[str, str], parsed: sqlparse.Parsed, sql: str) -> str:
    """本会话执行过的登记条目(执行时的参数 values)与申请 SQL 覆盖同一对象时返回一句缘由,否则空串。"""
    hit = sorted(_user_objects(e.parsed.sources) & _user_objects(parsed.sources))
    if hit:
        return "读的正是 %s" % "、".join(hit)
    text = (sql or "").lower()
    args = [v for v in dict.fromkeys(_object_args(values)) if _in_sql(v, text)]
    return "执行时按参数取的 %s 也是这条申请读的对象" % "、".join(args) if args else ""


def executed_same(entries: Sequence[WlEntry], runs: Sequence[Tuple[str, Mapping[str, str]]],
                  parsed: sqlparse.Parsed, sql: str) -> List[Tuple[WlEntry, str]]:
    """本会话成功执行过、与申请覆盖同一对象的登记条目及缘由(按清单顺序,同一条目只列一次)。"""
    by_id = {e.id: e for e in entries if e.from_proposal}
    out: Dict[str, Tuple[WlEntry, str]] = {}
    for entry_id, values in runs:
        e = by_id.get(entry_id)
        why = same_object(e, values, parsed, sql) if e is not None and entry_id not in out else ""
        if why:
            out[entry_id] = (e, why)
    return [out[e.id] for e in entries if e.id in out]


def same_problems(found: Sequence[Tuple[WlEntry, str]]) -> List[str]:
    """同一对象不再受理时列出的几句。"""
    if not found:
        return []
    return [SAME % (e.id, e.name, why) for e, why in found[:MAX_LISTED]] + [SAME_NOTE]


def hold_key(session: str, fingerprint: str) -> str:
    """退回记号的键(十六进制):按会话,每个会话只退回一次;没有会话句柄时按这条 SQL。"""
    raw = ("session:" + session) if session else ("sql:" + fingerprint)
    return hashlib.sha256((KIND + "|" + raw).encode("utf-8")).hexdigest()
