"""候选匹配:「要什么」一句话 + SQL 草稿 → 白名单里能覆盖它的条目,按得分排序,每条一个结论。

信号:指纹一致(直接置顶)、数据来源覆盖、输出列覆盖、过滤可满足(条目里是参数,或被过滤的列在输出里能本地筛)、
关键词(「要什么」与条目名称、说明、数据来源、列名的词重合;草稿给不出或解析不了时只看它)。
结论:direct 直接可用 / superset 超集可用(给本地 SQL 建议)/ partial 部分覆盖(缺什么)/
use_skill 我方技能在用的条目(先用技能;登录、应急类条目除外)/ not_runnable 不予执行(带原因)。

v1.7.2 rc7:
- 草稿解析正常、但「要什么」点名的列不在草稿任何来源里时,按列字典反查所属视图各加配一份(得分打 0.9 折),
  配上的条目只算覆盖点名的这几列(部分覆盖,说明写明能取到哪几列);
- 按现象检索时「下一步」按相关视图逐个交代(可读的先 show 核对或执行、没有条目能读的给申请草稿),不叫人「先用技能」;
- 不予执行、正文未知、按名称排第一(或得分不低于 0.5)的条目算「可能覆盖」(名称是终止、删除这类动作的不算),
  与真覆盖的不予执行条目一样交给「下一步」与台账,申请写法里「现在缺什么」预填它。

v1.7.2 rc8:我方技能在用的条目里,整个 IN (…) 列表就是一个取值原样替换的参数的(list_params:要调用方带好引号拼成
'a','b',白名单 run 的参数校验不放行单引号,永远传不了),「怎么用」与「下一步」只叫人用技能取,不再提 run;其余条目措辞不变。

v1.7.3 rc5:草稿只调函数(没有数据来源)时,条目正文调用了同样的取数函数也算覆盖(matchfuncs),
按申请登记、只认得出函数的条目再次诊断时能被找到。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import matchcols, matchfuncs, matchorigins, sqlparse, symptoms, syscols
from . import sqltoken as st
from .catalog import NO_BODY, TRUNCATED, WlEntry
from .localsql_hint import local_hint

DIRECT, SUPERSET, PARTIAL, USE_SKILL, NOT_RUNNABLE = "direct", "superset", "partial", "use_skill", "not_runnable"
_RANK = {DIRECT: 0, SUPERSET: 1, USE_SKILL: 2, PARTIAL: 3, NOT_RUNNABLE: 4}
MIN_SCORE = 0.2
# 草稿只调函数、按函数配上时的说明(写给模型;出口清理按 answer-notes.js 去掉照抄)
FUNCTION_REASON = "草稿只调函数，条目正文调用了同样的取数函数 %s：输出列是否满足要先用 show 核对"
DEFAULT_TOP, MAX_TOP = 5, 10

# 同义视图(人工维护):左边归到右边
SYNONYMS: Dict[str, str] = {
    "dbe_perf.session_stat_activity": "pg_stat_activity",
    "dbe_perf.global_session_stat_activity": "pg_stat_activity",
    "pg_stat_get_activity": "pg_stat_activity",
    "dbe_perf.locks": "pg_locks",
    "dbe_perf.global_locks": "pg_locks",
    "dbe_perf.statement_history": "statement_history",
    "dbe_perf.thread_wait_status": "pg_thread_wait_status",
    "dbe_perf.replication_stat": "pg_stat_replication",
    "pg_stat_get_wal_senders": "pg_stat_replication",
    "dbe_perf.replication_slots": "pg_replication_slots",
    "dbe_perf.stat_database": "pg_stat_database",
    "dbe_perf.stat_database_conflicts": "pg_stat_database_conflicts",
    "dbe_perf.bgwriter_stat": "pg_stat_bgwriter",
    "dbe_perf.stat_user_tables": "pg_stat_user_tables",
    "dbe_perf.stat_user_indexes": "pg_stat_user_indexes",
    "dbe_perf.statio_user_tables": "pg_statio_user_tables",
    "dbe_perf.stat_xact_user_tables": "pg_stat_xact_user_tables",
    "dbe_perf.stat_user_functions": "pg_stat_user_functions",
    "pg_authid": "pg_roles",
    "pg_user": "pg_roles",
}

# 「要什么」里的常见中文词 → 视图与列名里的英文词(只扩展关键词,不参与覆盖判定)
GLOSSARY: Dict[str, Tuple[str, ...]] = {
    "会话": ("activity", "session", "sessions"), "锁": ("lock", "locks"), "冲突": ("conflicts",),
    "复制": ("replication",), "复制槽": ("slots", "slot"), "等待": ("wait", "waits"), "参数": ("settings", "setting"),
    "连接": ("connections", "activity"), "表": ("tables", "table"), "索引": ("indexes", "index"),
    "内存": ("memory",), "函数": ("functions", "function"), "事务": ("xact", "transaction"),
    "检查点": ("checkpoint", "bgwriter"), "库": ("database", "datname"), "账号": ("roles", "role"),
    "角色": ("roles", "role"), "审计": ("audit",), "慢": ("slow",), "历史": ("history",), "大小": ("size", "sizes"),
    "备库": ("standby", "replication"), "回放": ("replay",), "空闲": ("idle",), "统计": ("stat",),
}
_ASCII = re.compile(r"[a-z0-9_]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


@dataclasses.dataclass(frozen=True)
class Candidate:
    entry: WlEntry
    verdict: str
    score: float
    how: str = ""
    local_sql_hint: str = ""
    missing: Tuple[str, ...] = ()
    reason: str = ""
    covered: bool = False                 # 草稿(或「要什么」里点名的)数据来源与列都覆盖到了
    may_cover: bool = False               # 不予执行、正文未知,按名称看可能覆盖(见 mark_possible)
    col_cov: float = 0.0                  # 草稿的列能取到的比例(按草稿配上时;只供「下一步」用,不进输出)

    def to_dict(self) -> Dict[str, object]:
        e = self.entry
        return {"id": e.id, "name": e.name, "origin": e.origin, "owner_skill": e.owner_skill,
                "verdict": self.verdict, "score": round(self.score, 2), "summary": e.summary(), "how": self.how,
                "local_sql_hint": self.local_sql_hint, "missing": list(self.missing), "reason": self.reason,
                "covered": self.covered, "may_cover": self.may_cover, "from_proposal": e.from_proposal}


def canon(source: str) -> str:
    """数据来源归一:人工同义表优先;其余按通用规则把同类视图归到 pg_stat_* / pg_statio_* 一族。
    gs_stat_x → pg_stat_x;dbe_perf.[global_]stat_x / statio_x → pg_stat_x / pg_statio_x;pg_stat_get_x(函数源)→ pg_stat_x。"""
    name = sqlparse.source_name(source)
    if name in SYNONYMS:
        return SYNONYMS[name]
    if name.startswith("dbe_perf."):
        rest = name[len("dbe_perf."):]
        rest = rest[len("global_"):] if rest.startswith("global_") else rest
        if rest.startswith(("stat_", "statio_")):
            return "pg_" + rest
        return SYNONYMS.get("dbe_perf." + rest, "dbe_perf." + rest)
    if name.startswith("gs_stat_"):
        return "pg_stat_" + name[len("gs_stat_"):]
    if name.startswith("pg_stat_get_"):
        return "pg_stat_" + name[len("pg_stat_get_"):]
    return name


_NEED_SOURCE = re.compile(r"(?<![a-z0-9_.])((?:dbe_perf|information_schema|snapshot|pg_catalog)\.[a-z0-9_]+"
                          r"|(?:pg|gs|adm)_[a-z0-9_]+)", re.I)
_NEED_WORD = re.compile(r"(?<![a-z0-9_.])[a-z][a-z0-9_]{2,}(?![a-z0-9_.])", re.I)


# 「要什么」里当普通英文用的数据库概念词(v1.7.3 rc5):碰巧也是个别视图的列名(statement 是 pg_cursors 的列、transaction 是
# pg_prepared_xacts 的列……),按列反查会配到无关视图、给出误导的列提示。只在「按列反查视图」时不算它们;
# 草稿或「要什么」点名了数据来源时,它们照旧可以当那个来源的列。
PROSE_WORDS = frozenset("""statement statements query queries transaction transactions vacuum autovacuum analyze
tablespace tablespaces page pages session sessions lock locks wait waits event events table tables index indexes
plan plans state status user users database databases application applications client clients backend role roles
name type mode size count time object objects schema relation sequence sequences function procedure job jobs
memory cpu io disk""".split())


def lookup_columns(words) -> Tuple[str, ...]:
    """可以拿来按列反查视图的词:去掉 PROSE_WORDS。"""
    return tuple(w for w in words if w.lower() not in PROSE_WORDS)


def need_terms(need: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """「要什么」里点名的数据来源(pg_* / gs_* / dbe_perf.* …)与可能的列名(其余英文标识符,小写)。"""
    text = need or ""
    sources = [m.group(1).lower() for m in _NEED_SOURCE.finditer(text)]
    words = [w.lower() for w in _NEED_WORD.findall(text)]
    columns = [w for w in words if w not in sources and w not in {s.split(".")[-1] for s in sources}]
    return tuple(dict.fromkeys(sources)), tuple(dict.fromkeys(columns))


def need_draft(need: str, entries: Sequence[WlEntry]) -> Optional[sqlparse.Parsed]:
    """没给草稿(或解析不了)时,用「要什么」里点名的表名、列名拼一份草稿来配。列只取白名单条目里确有的
    (带 * 的按列字典展开)或系统视图里有的;没点表名时,要有够专门的列名(按列字典反查视图)才拼。"""
    sources, words = need_terms(need)
    dic, known = syscols.load(), matchcols.known_columns(entries)
    cols = tuple(w for w in words if w in known or (dic.views_of(w) and (sources or dic.distinct(w))))
    if not sources:
        cols = tuple(c for c in lookup_columns(cols) if dic.distinct(c) or c in known)
    if not sources and not any(dic.distinct(c) for c in cols):
        return None
    return sqlparse.Parsed(ok=True, kind="select", sources=sources, columns=cols, refs=cols)


def need_tokens(need: str) -> Set[str]:
    """「要什么」的词:英文按词、中文按两字一组,外加词表扩展。"""
    text = (need or "").lower()
    out = {w for w in _ASCII.findall(text) if len(w) > 1}
    for run in _CJK.findall(text):
        out |= {run[i:i + 2] for i in range(max(1, len(run) - 1))}
    for word, extra in GLOSSARY.items():
        if word in text:
            out |= set(extra)
    return out


def _entry_tokens(e: WlEntry) -> Set[str]:
    p = e.parsed
    text = " ".join([e.name, e.description] + list(p.sources) + sorted(matchcols.entry_columns(e)[0]) +
                     [s.description for s in e.user_params]).lower()
    words = {w for w in _ASCII.findall(text) if len(w) > 1}
    for w in list(words):
        words |= {x for x in w.split("_") if len(x) > 1}
    for run in _CJK.findall(text):
        words |= {run[i:i + 2] for i in range(max(1, len(run) - 1))}
    return words


_NAME_LEAD = re.compile(r"^(?:查看|查询|获取|统计)")
_NAME_STOP = frozenset({"adhoc", "ext", "sql"})


def _name_tokens(e: WlEntry) -> Set[str]:
    """条目名称自己的词(去掉「查看 / 查询」这类开头、宽口径前缀):正文未知时只能靠名称认。"""
    name = _NAME_LEAD.sub("", e.name.strip().lower())
    words = {x for w in _ASCII.findall(name) for x in w.split("_") if len(x) > 1 and x not in _NAME_STOP}
    for run in _CJK.findall(_NAME_LEAD.sub("", name)):
        words |= {run[i:i + 2] for i in range(max(1, len(run) - 1))}
    return words


def keyword_score(need: str, e: WlEntry) -> float:
    """「要什么」的词有多少落在条目的名称 / 说明 / 来源 / 列上;或条目名称的词有多少被「要什么」覆盖,取大的。"""
    want = need_tokens(need)
    if not want:
        return 0.0
    by_need = len(want & _entry_tokens(e)) / float(len(want))
    own = _name_tokens(e)
    by_name = len(want & own) / float(len(own)) if own else 0.0
    return max(by_need, by_name)


@dataclasses.dataclass(frozen=True)
class Coverage:
    src_cov: float
    col_cov: float
    filter_ok: bool
    missing: Tuple[str, ...]
    needs_local: bool
    restricted: Tuple[str, ...] = ()
    renamed: matchorigins.Renamed = ()    # 草稿的列在条目里换了名或用来算出了输出列(v1.7.3 rc6,按正文认作覆盖)


def coverage(entry: WlEntry, draft: sqlparse.Parsed) -> Coverage:
    ep = entry.parsed
    esrc = {canon(s) for s in ep.sources}
    dsrc = [canon(s) for s in draft.sources]
    src_missing = [s for s in dsrc if s not in esrc]
    src_cov = 1.0 - len(src_missing) / float(len(dsrc)) if dsrc else 0.0
    lacks = matchcols.lacks_column(entry, draft)         # 带 * 的按列字典展开;展开不了的照旧不判缺列
    bound = {c.lower() for _p, cols in ep.param_filters for c in cols}
    want = [c for c in draft.refs if c.lower() not in bound]
    col_missing = [c for c in want if lacks(c)]
    col_cov = 1.0 - len(col_missing) / float(len(want)) if want else 1.0
    bad_filters = [f for f in draft.filters if f.lower() not in bound and lacks(f)]
    local_filters = [f for f in draft.filters if f.lower() not in bound]
    needs_local = bool(local_filters) or (draft.aggregated and not ep.aggregated) or \
        (draft.ordered and not ep.ordered) or (draft.limited and not ep.limited)
    dfilters = {f.lower() for f in draft.filters}
    restricted = [(p, cols) for p, cols in ep.param_filters
                  if cols and not any(c.lower() in dfilters for c in cols)]
    missing = tuple(["数据来源 " + s for s in src_missing] + ["列 " + c for c in col_missing if c not in bad_filters] +
                    ["过滤列 %s（条目里既不是参数也不在输出里）" % f for f in bad_filters])
    # 条目要求按参数过滤、草稿没写这个条件:不算缺,只是一次只取一个取值(要几个取值就分次执行)
    notes = tuple("条目按参数 %s 过滤 %s，一次只取一个取值；要几个取值就分次执行" % (p, "、".join(cols))
                  for p, cols in restricted)
    renamed = matchcols.renamed_columns(entry, [c for c in list(want) + local_filters if not lacks(c)], draft)
    return Coverage(src_cov, col_cov, not bad_filters, missing, needs_local, notes, renamed)


def _param_hint(e: WlEntry) -> str:
    return "".join(" --param %s=<%s>" % (p.name, p.type) for p in e.user_params if p.required)


# 登录、应急快查用的条目:技能的输出(登录回包、应急快报)不是取数入口,不叫人「先用技能」,按普通条目判
_NO_SKILL_FIRST_PREFIX = ("login.", "emergency.")
_NO_SKILL_FIRST_SKILLS = frozenset({"gaussdb-login"})


def skill_first(e: WlEntry) -> bool:
    """「先用 <技能>」的对象:我方技能在用、可执行,且不是登录、应急类条目。"""
    return (bool(e.owner_skill) and e.runnable and e.owner_skill not in _NO_SKILL_FIRST_SKILLS
            and not e.name.lower().startswith(_NO_SKILL_FIRST_PREFIX))


# 取值原样替换进 SQL、本身要带引号的参数类型(与 propose_check 的口径一致)
_LIST_PARAM_TYPES = ("String", "DateTime")
SKILL_ONLY_HOW = "用 %s 取这项数据；这条的参数 %s 要填带引号的取值列表，白名单 run 传不了，不要 run 它"
SKILL_ONLY_STEP = "首选是我方技能在用、且覆盖所需数据的条目：用 %s 取这项数据；这条的参数要填带引号的取值列表，白名单 run 传不了，不要 run 它"


def list_params(sql: Optional[str], params: Sequence) -> Tuple[str, ...]:
    """SQL 里单独占满 IN (…) 的参数(不在引号里、类型是取值原样替换的 String / DateTime):取值得是 'a','b' 这样的列表。"""
    types = {p.name: p.type for p in params}
    toks = st.tokenize(sql or "").items
    out: List[str] = []
    for i in range(len(toks) - 3):
        word, opener, slot, closer = toks[i:i + 4]
        if not (word.is_word("in") and opener.kind == st.PUNCT and opener.text == "(" and slot.kind == st.PLACEHOLDER
                and closer.kind == st.PUNCT and closer.text == ")"):
            continue
        out += [n for n in slot.placeholders if types.get(n) in _LIST_PARAM_TYPES and n not in out]
    return tuple(out)


def skill_only(e: WlEntry) -> bool:
    """「先用 <技能>」的对象里,白名单 run 永远传不了参数的(list_params 非空):只叫人用技能取。"""
    return skill_first(e) and bool(list_params(e.sql, e.user_params))


def _how(verdict: str, e: WlEntry, missing: Sequence[str]) -> str:
    if verdict == USE_SKILL and skill_only(e):
        return SKILL_ONLY_HOW % (e.owner_skill, "、".join(list_params(e.sql, e.user_params)))
    if verdict == USE_SKILL:
        return "先用 %s；技能输出里确实没有所需列时可直接执行（run --id %s）" % (e.owner_skill, e.id)
    if verdict == NOT_RUNNABLE:
        return "不予执行：%s" % e.reason
    if verdict == DIRECT:
        return "填参数后直接执行：run --id %s%s" % (e.id, _param_hint(e))
    if verdict == SUPERSET:
        return "run --id %s%s 取回后用本地 SQL（表名 t）再筛选 / 汇总：--local-sql \"…\"" % (e.id, _param_hint(e))
    if e.runnable and missing and all(m.startswith("列 ") for m in missing):
        return ("覆盖不全（缺 %s）；其余列能取到：要用这些列就先执行（run --id %s%s），缺的没有更合适的候选时再走申请（propose）"
                % ("、".join(missing[:4]), e.id, _param_hint(e)))
    return "覆盖不全（缺 %s）；没有更合适的候选时改走申请（propose）" % "、".join(missing[:4])


def _measure(e: WlEntry, draft: Optional[sqlparse.Parsed], draft_fp: str, kw: float
             ) -> Tuple[bool, bool, Optional[Coverage], float, str]:
    """(指纹一致, 草稿可比, 覆盖, 得分, 按函数配上时的说明)。"""
    # 条目正文未知、不完整或认不出结构时,草稿没法比:与「没给草稿」一样按关键词打分(不可执行的照样列出、标明原因)。
    # 正文认得出、只是没有数据来源的(只调函数的条目)照常比,比不上就不列,免得拿关键词凑数
    known = e.reason_code not in (NO_BODY, TRUNCATED) and (e.parsed.ok or bool(e.parsed.sources))
    usable = draft is not None and draft.ok and bool(draft.sources) and known
    if draft_fp and e.sql and sqlparse.fingerprint(e.sql) == draft_fp:
        return True, usable, Coverage(1.0, 1.0, True, (), False), 1.0, ""
    if usable:
        cov = coverage(e, draft)
        return False, True, cov, min(0.99, 0.45 * cov.src_cov + 0.35 * cov.col_cov * (cov.src_cov > 0)
                                     + 0.1 * cov.filter_ok * (cov.src_cov > 0) + 0.1 * kw
                                     - 0.05 * len(cov.restricted) - 0.05 * cov.needs_local), ""   # 同样覆盖时,不用再加工的排前面
    ratio, matched, lacking = matchfuncs.cover(e.parsed, draft) if known else (0.0, (), ())
    if ratio > 0:                                              # 草稿只调函数:条目调用了同样的取数函数(结果要本地再筛)
        cov = Coverage(ratio, 1.0, True, tuple("函数 " + f for f in lacking), True)
        return False, False, cov, matchfuncs.score(ratio, kw), FUNCTION_REASON % "、".join(matched)
    return False, False, None, 0.8 * kw, ""


def judge_entry(e: WlEntry, need: str, draft: Optional[sqlparse.Parsed], draft_fp: str) -> Candidate:
    exact, usable, cov, score, by_function = _measure(e, draft, draft_fp, keyword_score(need, e))
    if skill_first(e):
        verdict = USE_SKILL
    elif not e.runnable:
        verdict = NOT_RUNNABLE
    elif exact:
        verdict = DIRECT
    elif cov is None:
        verdict = SUPERSET
    elif cov.missing:
        verdict = PARTIAL
    else:
        verdict = SUPERSET if cov.needs_local else DIRECT
    missing = cov.missing if cov is not None else ()
    renamed = cov.renamed if cov is not None else ()
    reason = e.reason if verdict == NOT_RUNNABLE else by_function or (
        "草稿没给或解析不了，按关键词匹配：输出列是否满足要先用 show 核对" if cov is None else
        "；".join(((matchorigins.renamed_note(renamed),) if renamed else ()) + cov.restricted))
    hint = local_hint(draft, e, renamed) if (verdict == SUPERSET and usable) else (
        "SELECT * FROM t" if verdict == SUPERSET else "")
    covered = exact or (cov is not None and not cov.missing and cov.src_cov >= 1.0)
    return Candidate(e, verdict, max(0.0, min(score, 1.0)), _how(verdict, e, missing), hint, tuple(missing), reason,
                     covered, col_cov=cov.col_cov if cov is not None else 0.0)


@dataclasses.dataclass(frozen=True)
class SearchResult:
    draft: Optional[sqlparse.Parsed]
    candidates: Tuple[Candidate, ...]
    notes: Tuple[str, ...] = ()           # 列字典给的提示(列 X 属于视图 Y 等)
    related: Tuple[symptoms.RelatedView, ...] = ()   # 没给可用草稿时:与现象相关的系统视图(按词根匹配)
    by_symptom: bool = False              # 是否拿这些视图去配了条目(「要什么」里没点名表、列时)


def _best(e: WlEntry, need: str, drafts: Sequence[Optional[sqlparse.Parsed]], fp: str,
          weights: Sequence[float] = ()) -> Candidate:
    """几份草稿(原样的 + 按列字典纠正 / 反查的 + 按现象找到的视图)各配一次,得分乘各自的权重,取高的;同分取前面的。
    取的是按「要什么」点名的列加配的那份时,只算覆盖点名的这几列(见 _named_only)。"""
    ws = list(weights) or [matchcols.weight_of(d) for d in drafts]
    judged = [judge_entry(e, need, d, fp) for d in drafts]
    scored = [(c if w == 1.0 else dataclasses.replace(c, score=c.score * w), d) for c, d, w in zip(judged, drafts, ws)]
    best, used = max(scored, key=lambda cd: (round(cd[0].score, 4), cd[0].covered))
    if used is not None and used.note == matchcols.NEED_NOTE:
        return _named_only(best, used, scored[0][0])
    return best


def _named_only(best: Candidate, draft: sqlparse.Parsed, base: Candidate) -> Candidate:
    """按「要什么」点名的列加配的草稿配上的条目:只覆盖点名的这几列,不等于覆盖了草稿。原样的草稿本来就覆盖时用原样的结论;
    否则直接可用 / 超集可用的改记部分覆盖(缺的按原样草稿算),说明里写明能取到哪几列;一律不标覆盖
    (不据它叫人直接执行、先用技能或说「有条目能取到」)。"""
    if base.covered:
        return base
    if best.verdict not in (DIRECT, SUPERSET):
        return dataclasses.replace(best, covered=False)
    cols, view = "、".join(draft.columns), draft.sources[0]
    how = ("只覆盖「要什么」里点名的列 %s（%s）：要这几列就先执行（run --id %s%s；记证据用 record 的写法），"
           "草稿里其余的数据看别的候选，都取不到再 propose" % (cols, view, best.entry.id, _param_hint(best.entry)))
    return dataclasses.replace(best, verdict=PARTIAL, covered=False, missing=base.missing or ("草稿里其余的数据",),
                               how=how, local_sql_hint="", reason="按「要什么」里点名的列 %s 配上（属于 %s）" % (cols, view))


def need_column_drafts(draft: sqlparse.Parsed, need: str) -> Tuple[List[sqlparse.Parsed], List[str]]:
    """草稿解析正常、但「要什么」点名的列不在草稿任何来源里(按列字典)时:按列反查所属视图(够专门的列才反查,
    每列取最常用的两个视图,最多 MAX_ALTS 个),每个视图一份只读它、只要这几列的草稿(标 NEED_NOTE),外加一句列提示。
    草稿的来源有不在字典里的不判:列在不在它里面不知道。不改入参。"""
    dic = syscols.load()
    have = dic.columns_of_all(draft.sources) if draft.sources and not dic.load_error else None
    if have is None:
        return [], []
    have = have | syscols.SYSTEM_COLUMNS                     # 「要什么」里的 oid 这类隐藏列不拿来反查视图
    named = {c.lower() for c in tuple(draft.refs) + tuple(draft.columns) + tuple(draft.filters)}
    cols = [w for w in lookup_columns(need_terms(need)[1]) if w not in have and w not in named and dic.distinct(w)]
    by_view: Dict[str, Tuple[str, ...]] = {}
    for col in cols:
        for view in matchcols.common_views([col])[:2]:
            by_view = {**by_view, view: by_view.get(view, ()) + (col,)}
    views = sorted(by_view, key=lambda v: -len(by_view[v]))[:matchcols.MAX_ALTS]
    drafts = [sqlparse.Parsed(ok=True, kind="select", sources=(v,), columns=by_view[v], refs=by_view[v],
                              note=matchcols.NEED_NOTE) for v in views]
    notes = ["「要什么」里的列 %s 属于 %s，已按 %s 加配" % ("、".join(by_view[v]), v, v) for v in views]
    return drafts, notes


SYMPTOM_WEIGHT = 0.75         # 按现象猜的视图配上的:排在点名的表 / 列配上的、以及名称与现象高度吻合的条目后面


def _symptom_drafts(related: Sequence[symptoms.RelatedView]
                    ) -> Tuple[List[Optional[sqlparse.Parsed]], List[float]]:
    """按现象找到的前几个视图各当一份「只要这个数据来源」的草稿(排名越后权重越低),另外照旧按关键词配(None)。"""
    top = list(related[:symptoms.MATCH_TOP])
    drafts: List[Optional[sqlparse.Parsed]] = [sqlparse.Parsed(ok=True, kind="select", sources=(v.view,)) for v in top]
    return drafts + [None], [SYMPTOM_WEIGHT - 0.05 * i for i in range(len(top))] + [1.0]


def search_full(entries: Sequence[WlEntry], need: str, draft_sql: str = "", top: int = DEFAULT_TOP) -> SearchResult:
    """草稿解析 → (没有或解析不了时)用「要什么」拼草稿 → 列字典补充配法 → 每个条目取最好的一次配法。不改入参。"""
    draft = sqlparse.parse(draft_sql) if (draft_sql or "").strip() else None
    fp = sqlparse.fingerprint(draft_sql) if draft is not None else ""
    from_need = draft is None or not draft.ok
    if from_need:
        draft = need_draft(need, entries) or draft           # 「要什么」里点名的表名、列名也拿来配
    base, drafts, notes = matchcols.alternatives(draft, from_need and draft is not None and draft.ok)
    if not from_need and draft is not None and draft.ok and draft.sources:
        extra, extra_notes = need_column_drafts(draft, need)        # 「要什么」点名、草稿里没有的列
        drafts, notes = list(drafts) + extra, list(notes) + extra_notes
    related = symptoms.related_views(need) if from_need else ()
    by_symptom = bool(related) and not (draft is not None and draft.ok and draft.sources)   # 没点名表:按现象配
    weights: List[float] = []
    if by_symptom:
        extra, extra_w = _symptom_drafts(related)
        kept = [d for d in drafts if d is not None]                  # 按列名反查出的视图照样配
        drafts, weights = kept + extra, [matchcols.weight_of(d) for d in kept] + extra_w
    cands = [_best(e, need, drafts, fp, weights) for e in entries]
    keep = [c for c in cands if c.score >= MIN_SCORE]
    keep.sort(key=lambda c: (-round(c.score, 4), not c.entry.from_proposal, _RANK[c.verdict], c.entry.id))
    shown = keep[:max(1, min(int(top or DEFAULT_TOP), MAX_TOP))]
    covering = _top_view_readable(shown, related) if by_symptom else _runnable(shown, True)
    pinned = pinned_proposed(cands, shown, draft)
    return SearchResult(base, tuple(mark_possible(shown, covering)) + pinned, tuple(notes), tuple(related), by_symptom)


# 排不进前几名、能执行、与草稿共用数据来源的按申请登记条目,追加在候选后面(v1.7.3 rc9):曾因它没进前 5,
# 执行次数用在了别的条目上,申请时才被指向它,已经执行不了
PINNED_NOTE = "此前按申请登记，先执行看够不够（与草稿共用数据来源 %s）"
MAX_PINNED = 2
# 太常见、几乎每条目录查询都带的数据来源不算同源(propose_ext 判相关登记条目用的也是它)
GENERIC_SOURCES = frozenset({"pg_class", "pg_namespace", "pg_attribute", "pg_type", "pg_roles", "pg_authid", "pg_user",
                             "pg_database", "pg_tables", "pg_views"})


def pinned_proposed(cands: Sequence["Candidate"], shown: Sequence["Candidate"], draft: Optional[sqlparse.Parsed]
                    ) -> Tuple["Candidate", ...]:
    """不在 shown 里、能执行、与草稿共用(不常见的)数据来源的登记条目,附上 PINNED_NOTE;草稿解析不了时为空。"""
    if draft is None or not draft.ok or not draft.sources:
        return ()
    mine = {canon(s) for s in draft.sources} - GENERIC_SOURCES
    listed = {c.entry.id for c in shown}
    out = []
    for c in cands:
        e = c.entry
        if e.id in listed or not (e.from_proposal and e.runnable and e.parsed is not None and e.parsed.sources):
            continue
        shared = sorted(mine & {canon(s) for s in e.parsed.sources})
        if shared:
            note = PINNED_NOTE % "、".join(shared)
            out.append(dataclasses.replace(c, reason="；".join(x for x in (note, c.reason) if x)))
    return tuple(out[:MAX_PINNED])


MAYBE_SCORE = 0.5             # 不予执行、正文未知的条目得分不低于这个(或排第一)时算「可能覆盖」
MAYBE_REASONS = (NO_BODY, TRUNCATED)    # 只认这两种不予执行原因(正文未知 / 正文不完整);其余禁止类别照旧排除
ACTION_WORDS = ("终止", "杀", "取消", "删除", "清理", "清空", "重置", "修改", "更新", "写入", "授权", "回收", "重建",
                "切换", "重启", "重载", "停止", "kill", "terminate", "cancel", "drop", "delete", "truncate", "reset",
                "update", "insert", "grant", "revoke", "vacuum", "reindex", "rebuild", "switch", "restart", "reload",
                "stop")
READ_LEADS = ("查看", "查询", "获取", "统计")   # 以这些开头的名称是取数条目(「查看可终止的会话」仍算)
_ACTION_NAME = re.compile("|".join(re.escape(w) for w in ACTION_WORDS), re.I)


def action_name(name: str) -> bool:
    """名称是终止、删除、重置这类动作(不以 READ_LEADS 开头、含 ACTION_WORDS 里的词):属于禁止的类别,不当作取数条目。"""
    text = (name or "").strip()
    return not text.startswith(READ_LEADS) and bool(_ACTION_NAME.search(text))


def _possible(c: Candidate, rank: int) -> bool:
    e = c.entry
    return (c.verdict == NOT_RUNNABLE and e.reason_code in MAYBE_REASONS and not action_name(e.name)
            and (rank == 0 or c.score >= MAYBE_SCORE))


def mark_possible(cands: Sequence[Candidate], covering: bool) -> List[Candidate]:
    """「可能覆盖」:不予执行、正文未知(数据来源、输出列都不知道,永远配不上真覆盖)、按名称或关键词排第一或得分
    不低于 MAYBE_SCORE 的条目,名称是动作的不算。已有能取到这项数据的可执行候选(covering)、或已有真覆盖的不予执行
    条目时不标。返回新列表。"""
    if covering or any(c.verdict == NOT_RUNNABLE and c.covered for c in cands):
        return list(cands)
    return [dataclasses.replace(c, may_cover=True) if _possible(c, i) else c for i, c in enumerate(cands)]


def _top_view_readable(cands: Sequence[Candidate], related: Sequence[symptoms.RelatedView]) -> bool:
    """按现象检索:与现象最相关的视图有可执行的候选能读(这时那一条就是取数入口)。"""
    if not related:
        return False
    want = canon(related[0].view)
    return any(c.verdict in (DIRECT, SUPERSET) and c.entry.runnable and not skill_first(c.entry)
               and any(canon(s) == want for s in c.entry.parsed.sources) for c in cands)


def search(entries: Sequence[WlEntry], need: str, draft_sql: str = "", top: int = DEFAULT_TOP
           ) -> Tuple[Optional[sqlparse.Parsed], List[Candidate]]:
    """返回 (草稿解析结果, 候选)。不改入参。"""
    res = search_full(entries, need, draft_sql, top)
    return res.draft, list(res.candidates)


def unreadable_column_views(entries: Sequence[WlEntry], draft: Optional[sqlparse.Parsed]) -> List[str]:
    """草稿读的系统视图里,有可执行条目能读、但草稿要的某些列(按列字典属于这个视图)没有一条能读它的条目取得到的:
    [(视图) …]。系统隐藏列不算;字典里没有的视图不判。v1.7.3 rc7:render 时「还差什么」点名这几列也要先申请(missing_hold)。"""
    if draft is None or not draft.ok:
        return []
    dic = syscols.load()
    wanted = [c.lower() for c in tuple(draft.columns) + tuple(draft.refs)]
    out: List[str] = []
    for src in draft.sources:
        own = dic.columns_of(src)
        readers_of = [e for e in entries if e.runnable and any(canon(s) == canon(src) for s in e.parsed.sources)]
        if not own or not readers_of:
            continue
        cols = [c for c in dict.fromkeys(wanted) if c in own and c not in syscols.SYSTEM_COLUMNS]
        if any(all(matchcols.lacks_column(e, draft)(c) for e in readers_of) for c in cols):
            out.append(src)
    return out


def uncovered_sources(entries: Sequence[WlEntry], draft: Optional[sqlparse.Parsed]) -> List[str]:
    """草稿用到、但白名单里没有任何可执行条目读它的数据来源(按同义视图归一后比)。"""
    if draft is None or not draft.ok:
        return []
    covered = {canon(src) for e in entries if e.runnable for src in e.parsed.sources}
    return [src for src in draft.sources if canon(src) not in covered]


_EXECUTE = "用首选的直接可用 / 超集可用候选执行（记证据用 record 的写法）；不必再换说法检索"


def _runnable(cands: Sequence[Candidate], need_cover: bool) -> bool:
    return any(c.verdict in (DIRECT, SUPERSET) and c.entry.runnable and not skill_first(c.entry)
               and (c.covered or not need_cover) for c in cands)


def partial_with_named(cands: Sequence[Candidate], need: str) -> Optional[Tuple[Candidate, Tuple[str, ...]]]:
    """部分覆盖、但输出里有「要什么」里点名的列的可执行条目(取第一个)与这几列。"""
    named = need_terms(need)[1]
    if not named:
        return None
    for c in cands:
        if c.verdict != PARTIAL or not c.entry.runnable or skill_first(c.entry):
            continue
        cols, _sure = matchcols.entry_columns(c.entry)
        got = tuple(n for n in named if n in cols)
        if got:
            return c, got
    return None


def blocked_cover(cands: Sequence[Candidate]) -> Optional[Candidate]:
    """覆盖所需数据(真覆盖的优先,其次是按名称看可能覆盖的)、但不予执行的条目(回答里要说明它在、为什么不执行)。"""
    blocked = [c for c in cands if c.verdict == NOT_RUNNABLE]
    return next((c for c in blocked if c.covered), None) or next((c for c in blocked if c.may_cover), None)


def _reason(e: WlEntry) -> str:
    return (e.reason or "原因未写明").rstrip("。；; ")


BY_NAME_TEXT = "按名称看可能取得到这项数据（正文未知、未核实）"     # may_cover:只按名称猜的,不说成能取到
VERIFIED_GAP = "白名单条目 #%s（%s）不予执行：%s。"
BY_NAME_GAP = "白名单条目 #%s（%s）" + BY_NAME_TEXT + "，不予执行：%s。"


PROPOSED_NOTE = ("#%s 是此前按申请登记的条目（为同类缺口拟的 SQL，已由人工加进白名单）：先执行它，"
                 "把输出记进台账，再按申请时写的判读方法下结论。")
PROPOSED_DERIVED_NOTE = ("#%s 是此前按申请登记的条目（为同类缺口拟的 SQL，已由人工加进白名单）：草稿要的 %s 它没有直接输出，"
                         "正文里用它们关联或算出了判读列；先执行它，把输出记进台账，按申请时写的判读方法看能不能下结论，"
                         "确实不够再申请。")
PROPOSED_PARTIAL_NOTE = ("#%s 是此前按申请登记的条目（为同类缺口拟的 SQL，已由人工加进白名单）：数据来源与草稿相同，草稿的列大半能取到"
                         "（缺 %s；登记的 SQL 可能用别的列回答同一个问题）；先执行它，把输出记进台账，按申请时写的判读方法"
                         "看能不能下结论，确实不够再申请。")
PARTIAL_COL_COV = 0.5         # 按申请登记的条目部分覆盖时,草稿的列能取到的比例要超过它才叫人先执行
_MISSING_COLUMN = "列 "


def derived_columns(c: Candidate) -> Tuple[str, ...]:
    """部分覆盖、缺的只是列,而且这些列条目正文里都用到了(关联条件、算出判读列):返回这几列;否则为空。"""
    if c.verdict != PARTIAL or not c.missing or not all(m.startswith(_MISSING_COLUMN) for m in c.missing):
        return ()
    cols = tuple(m[len(_MISSING_COLUMN):] for m in c.missing)
    refs = {r.lower() for r in c.entry.parsed.refs}
    return cols if all(x.lower() in refs for x in cols) else ()


def proposed_note(cands: Sequence[Candidate]) -> str:
    """排在最前、能执行的候选是按申请登记的条目时,下一步前面先说一句(v1.7.3 rc5):覆盖的叫先执行它;
    部分覆盖、缺的列它正文里都用到了的,叫先执行、看判读列够不够;v1.7.3 rc6:部分覆盖、只缺输出列且草稿的列一大半
    能取到的(登记的 SQL 常用别的列回答同一个问题),也叫先执行、不够再申请。否则为空。"""
    top = next((c for c in cands if c.entry.runnable), None)
    if top is None or not top.entry.from_proposal:
        return ""
    if top.verdict in (DIRECT, SUPERSET):
        return PROPOSED_NOTE % top.entry.id
    derived = derived_columns(top)
    if derived:
        return PROPOSED_DERIVED_NOTE % (top.entry.id, "、".join(derived))
    return PROPOSED_PARTIAL_NOTE % (top.entry.id, "、".join(m[len(_MISSING_COLUMN):] for m in top.missing[:4])) \
        if _mostly_covered(top) else ""


def _mostly_covered(c: Candidate) -> bool:
    """部分覆盖、缺的只是输出列(数据来源、过滤列都在),且草稿的列一大半能取到(v1.7.3 rc6)。"""
    return (c.verdict == PARTIAL and bool(c.missing) and all(m.startswith(_MISSING_COLUMN) for m in c.missing)
            and c.col_cov > PARTIAL_COL_COV)


def proposal_gap(blocked: Optional[Candidate]) -> str:
    """申请写法里「现在缺什么」开头预填的一句(不带 --ledger 时也能随申请区块进回答);没有不予执行的现成条目时为空串。
    按名称看可能覆盖的(may_cover)写明正文未知、未核实,不写成能取到。"""
    if blocked is None:
        return ""
    form = VERIFIED_GAP if blocked.covered else BY_NAME_GAP
    return form % (blocked.entry.id, blocked.entry.name, _reason(blocked.entry))


def _blocked_step(blocked: Candidate) -> str:
    e = blocked.entry
    can = "可取这项数据" if blocked.covered else BY_NAME_TEXT
    return ("回答里要写明：白名单里有条目 #%s（%s）%s，但因「%s」不予执行。这项数据会改变结论就 propose 提交申请"
            "（下面有申请写法，「现在缺什么」开头已写好这一句）；否则基于现有证据作答" % (e.id, e.name, can, _reason(e)))


def readers(entries: Sequence[WlEntry], view: str) -> List[str]:
    """能读这个视图(按同义归一)的可执行条目编号。"""
    want = canon(view)
    return [e.id for e in entries if e.runnable and any(canon(s) == want for s in e.parsed.sources)]


def uncovered_related(entries: Sequence[WlEntry], related: Sequence[symptoms.RelatedView]) -> List[str]:
    """按现象找到的前几个视图里,每一个没有可执行条目能读的(v1.7.2 rc7:不再因为别的视图有条目能读就不报)。"""
    return [v.view for v in related[:symptoms.MATCH_TOP] if not readers(entries, v.view)]


PRIMARY_RATIO = 0.95          # 按现象检索:得分不低于第一名这个比例的相关视图与第一名几乎并列,算主视图
BROADER_RATIO = 0.75          # 与第一名说同一件事、覆盖得更全的视图,得分不低于第一名这个比例也算主视图

# ((视图, 能读它的可执行条目编号, 是不是主视图), …)
RelatedReaders = Tuple[Tuple[str, Tuple[str, ...], bool], ...]


def primary_views(related: Sequence[symptoms.RelatedView], need: str = "") -> Tuple[str, ...]:
    """与现象最相关的视图(主视图),含第一名:
    「要什么」里点名的;得分与第一名几乎并列的(PRIMARY_RATIO);与第一名的视图名命中同一个概念、这个概念上命中的
    词根比第一名多的(symptoms.covers_more,得分不低于第一名 BROADER_RATIO 倍)—— 得分低只因为词根常见、区分度低,
    说的却是同一件事、覆盖更全。只有主视图读不到时才给申请写法;其余的读不到只作交代(v1.7.2 rc7)。"""
    if not related:
        return ()
    named = {canon(s) for s in need_terms(need)[0]}
    top = related[0]

    def primary(v: symptoms.RelatedView) -> bool:
        if canon(v.view) in named or v.score >= PRIMARY_RATIO * top.score:
            return True
        return v.score >= BROADER_RATIO * top.score and symptoms.covers_more(v.view, top.view, need)

    return tuple(v.view for v in related if primary(v))


def related_readers(entries: Sequence[WlEntry], related: Sequence[symptoms.RelatedView],
                    need: str = "") -> RelatedReaders:
    """按现象找到的前几个视图、能读它的可执行条目(不是「先用技能」对象的排前面)、是不是主视图(primary_views)。"""
    by_id = {e.id: e for e in entries}
    primary = set(primary_views(related, need))
    out = []
    for v in related[:symptoms.MATCH_TOP]:
        ids = readers(entries, v.view)
        out.append((v.view, tuple(sorted(ids, key=lambda i: skill_first(by_id[i]))), v.view in primary))
    return tuple(out)


def proposal_views(related: RelatedReaders) -> List[str]:
    """按现象检索时要给申请写法(按它拟草稿)的视图:主视图里没有条目能读的。"""
    return [view for view, ids, primary in related if primary and not ids]


def _pick_reader(cands: Sequence[Candidate], ids: Sequence[str]) -> Optional[Candidate]:
    """候选里能读这个视图、可以直接执行的第一个(直接可用 / 超集可用,不是「先用技能」的对象)。"""
    return next((c for c in cands if c.entry.id in ids and c.verdict in (DIRECT, SUPERSET) and c.entry.runnable
                 and not skill_first(c.entry)), None)


def _view_line(rank: int, view: str, ids: Sequence[str], cands: Sequence[Candidate], drafted: bool,
               primary: bool = True) -> str:
    if not ids and not primary:
        return "视图 %s：白名单里没有能读它的条目；它和现象的关联比前面的视图弱，前面的数据够下结论就不用为它申请" % view
    if not ids:
        return "视图 %s：白名单里没有能读它的条目，这项数据会改变结论就 propose%s" % (
            view, "（下面有按它拟的草稿）" if drafted else "（照下面的申请写法把草稿改成读它）")
    pick = _pick_reader(cands, ids) if rank == 0 else None
    if pick is not None:
        return "视图 %s：条目 #%s 可读，用它执行（run --id %s%s；记证据用 record 的写法）" % (
            view, pick.entry.id, pick.entry.id, _param_hint(pick.entry))
    return "视图 %s：条目 #%s 可读，先 show 核对输出列，确实是要的数据再执行" % (view, "、#".join(ids[:3]))


def symptom_step(cands: Sequence[Candidate], related: RelatedReaders) -> str:
    """按现象检索的「下一步」:按相关视图逐个交代;与现象最相关的视图有可执行条目时第一句就是执行它。
    只靠现象配上的候选不叫人「先用技能」。有不予执行的现成条目(真覆盖或可能覆盖)时先写明它。
    读不到的视图里只有主视图叫人申请(第一个按它拟草稿),其余的只交代读不到。"""
    gaps = proposal_views(related)
    first_gap = gaps[0] if gaps else ""
    lines = [_view_line(i, view, ids, cands, view == first_gap, primary)
             for i, (view, ids, primary) in enumerate(related)]
    top_runs = bool(related) and _pick_reader(cands, related[0][1]) is not None
    head = "与现象最相关的视图有可执行条目，先执行它；" if top_runs else ""
    text = ("%s按与现象相关的视图逐个看（下面的候选只是按现象猜的视图或关键词配上的，执行过才算取到了这项数据）：%s"
            "；不必再换说法检索" % (head, "；".join(lines)))
    blocked = None if top_runs else blocked_cover(cands)
    return _blocked_step(blocked) + "。" + text if blocked is not None else text


def next_step(cands: Sequence[Candidate], uncovered: Sequence[str], has_draft: bool, need: str = "",
              related: RelatedReaders = ()) -> str:
    """检索之后该做什么(一句话)。只有真覆盖了所需来源与列的候选才叫人执行或先用技能;前几名都只部分覆盖时指向申请。
    related:按现象检索时与现象相关的视图与能读它的条目(related_readers),给了就按视图逐个交代(symptom_step)。"""
    if related:
        return symptom_step(cands, related)
    if _runnable(cands, True):
        return _EXECUTE
    skill = next((c for c in cands if c.verdict == USE_SKILL and c.covered), None)
    if skill is not None and skill_only(skill.entry):
        return SKILL_ONLY_STEP % skill.entry.owner_skill
    if skill is not None:
        return "首选是我方技能在用、且覆盖所需数据的条目：先用 %s；技能输出里确实没有所需列再直接执行它" % skill.entry.owner_skill
    named = partial_with_named(cands, need)
    if named is not None:
        c, cols = named
        return ("#%s（%s）只部分覆盖（缺 %s），但有「要什么」里点名的列 %s：先执行它取这几列（run --id %s%s；"
                "记证据用 record 的写法），缺的再 propose 申请（下面有申请写法）；不必再换说法检索"
                % (c.entry.id, c.entry.name, "、".join(c.missing[:4]), "、".join(cols), c.entry.id, _param_hint(c.entry)))
    blocked = blocked_cover(cands)
    if blocked is not None:
        return _blocked_step(blocked)
    if not has_draft and uncovered and cands:
        return ("白名单里没有能读 %s 的可执行条目（下面的候选只是关键词相近，不能当作取到了这项数据）。"
                "这项数据会改变结论就 propose 提交申请（下面有申请写法）；否则基于现有证据作答" % "、".join(uncovered))
    if not has_draft and _runnable(cands, False):
        return _EXECUTE
    if uncovered and not cands:
        return ("白名单里没有能读 %s 的条目。这项数据会改变结论就直接 propose 提交申请（下面有填好草稿的写法），"
                "不必换说法再检索" % "、".join(uncovered))
    if has_draft and cands:
        gaps = [m for c in cands[:3] for m in c.missing][:4]
        return ("前几名候选都只部分覆盖%s，没有能完整取到的条目。这项数据会改变结论就 propose 提交申请（下面有填好草稿的写法）；"
                "否则基于现有证据作答" % ("（缺 %s）" % "、".join(gaps) if gaps else ""))
    if uncovered or has_draft:
        return "没有能覆盖草稿的可执行条目。这项数据会改变结论就 propose 提交申请（下面有填好草稿的写法）；否则基于现有证据作答"
    # 没给草稿、也配不上可执行条目时(v1.7.8):原先还让「补上草稿再检索一次」,模型照做把检索次数又用在同一缺口上
    return "按关键词配上的候选只是关键词相近：先用 show 核对候选的输出列，对得上就执行；对不上就基于现有证据作答，写明还缺这项数据"


def wants_proposal(cands: Sequence[Candidate], uncovered: Sequence[str], has_draft: bool, need: str = "",
                   related: RelatedReaders = ()) -> bool:
    """「下一步」指向申请时给填好草稿的申请写法。按现象检索时:主视图(「要什么」里点名的、与第一名几乎并列的)
    有没有条目能读的,或有不予执行的现成条目,才给;排在后面的视图读不到不给(v1.7.2 rc7)。"""
    if related:
        return bool(proposal_views(related)) or "回答里要写明" in symptom_step(cands, related)
    step = next_step(cands, uncovered, has_draft, need)
    return "propose" in step and (has_draft or bool(uncovered) or step.startswith("回答里要写明"))


def search_action(cands, need, wants, policy, left):
    """本轮只能按已授权动作给一个下一步，名称相似不算覆盖。"""
    usable = [c for c in cands if c.entry.runnable and not skill_first(c.entry)]
    chosen = next((c for c in usable if c.covered and c.verdict in (DIRECT, SUPERSET)), None)
    if chosen is None and usable and proposed_note(cands) and next(c for c in cands if c.entry.runnable) == usable[0]:
        chosen = usable[0]
    named = partial_with_named(cands, need)
    if chosen is None and named:
        chosen = named[0]
    if chosen and policy.allowed("run") and left.get("run_left"):
        eid = chosen.entry.id
        if policy.inspect and not left.get("search_left"):
            return "已无查看次数，未核对的条目不执行，列入未查项。"
        return ("不要重复检索。先 show --id %s 核对执行库、输出列和参数；匹配后通过 %s record 转交"
                " gaussdb-whitelist run --id %s%s 一次。只引用实际返回的列。"
                % (eid, "inspect.py" if policy.inspect else "diagnose.py", eid, _param_hint(chosen.entry)))
    if not chosen and wants and policy.allowed("propose") and left.get("propose_left"):
        return ("已有检索结果，不要为相同缺口重新 search。若缺口会改变结论，下一步只提交一次 propose --json-stdin，"
                "保留编号与待登记状态。还没有读数，不能断言故障。否则直接提交判断。")
    if not policy.allowed("run") or not left.get("run_left"):
        return "本轮不再执行白名单查询。说明缺失的读数，按已有证据收尾。"
    return ""
