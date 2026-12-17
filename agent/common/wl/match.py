"""候选匹配:「要什么」一句话 + SQL 草稿 → 白名单里能覆盖它的条目,按得分排序,每条一个结论。

信号:指纹一致(直接置顶)、数据来源覆盖、输出列覆盖、过滤可满足(条目里是参数,或被过滤的列在输出里能本地筛)、
关键词(「要什么」与条目名称、说明、数据来源、列名的词重合;草稿给不出或解析不了时只看它)。
结论:direct 直接可用 / superset 超集可用(给本地 SQL 建议)/ partial 部分覆盖(缺什么)/
use_skill 我方技能在用的条目(先用技能)/ not_runnable 不予执行(带原因)。
"""
from __future__ import annotations

import dataclasses
import re
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import matchcols, sqlparse, syscols
from .catalog import NO_BODY, TRUNCATED, WlEntry
from .localsql_hint import local_hint

DIRECT, SUPERSET, PARTIAL, USE_SKILL, NOT_RUNNABLE = "direct", "superset", "partial", "use_skill", "not_runnable"
_RANK = {DIRECT: 0, SUPERSET: 1, USE_SKILL: 2, PARTIAL: 3, NOT_RUNNABLE: 4}
MIN_SCORE = 0.2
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

    def to_dict(self) -> Dict[str, object]:
        e = self.entry
        return {"id": e.id, "name": e.name, "origin": e.origin, "owner_skill": e.owner_skill,
                "verdict": self.verdict, "score": round(self.score, 2), "summary": e.summary(), "how": self.how,
                "local_sql_hint": self.local_sql_hint, "missing": list(self.missing), "reason": self.reason,
                "covered": self.covered}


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


def coverage(entry: WlEntry, draft: sqlparse.Parsed) -> Coverage:
    ep = entry.parsed
    esrc = {canon(s) for s in ep.sources}
    dsrc = [canon(s) for s in draft.sources]
    src_missing = [s for s in dsrc if s not in esrc]
    src_cov = 1.0 - len(src_missing) / float(len(dsrc)) if dsrc else 0.0
    lacks = matchcols.lacks_column(entry)                # 带 * 的按列字典展开;展开不了的照旧不判缺列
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
    return Coverage(src_cov, col_cov, not bad_filters, missing, needs_local, notes)


def _param_hint(e: WlEntry) -> str:
    return "".join(" --param %s=<%s>" % (p.name, p.type) for p in e.user_params if p.required)


def _how(verdict: str, e: WlEntry, missing: Sequence[str]) -> str:
    if verdict == USE_SKILL:
        return "先用 %s；技能输出里确实没有所需列时可直接执行（run --id %s）" % (e.owner_skill, e.id)
    if verdict == NOT_RUNNABLE:
        return "不予执行：%s" % e.reason
    if verdict == DIRECT:
        return "填参数后直接执行：run --id %s%s" % (e.id, _param_hint(e))
    if verdict == SUPERSET:
        return "run --id %s%s 取回后用本地 SQL（表名 t）再筛选 / 汇总：--local-sql \"…\"" % (e.id, _param_hint(e))
    return "覆盖不全（缺 %s）；没有更合适的候选时改走申请（propose）" % "、".join(missing[:4])


def judge_entry(e: WlEntry, need: str, draft: Optional[sqlparse.Parsed], draft_fp: str) -> Candidate:
    kw = keyword_score(need, e)
    # 条目正文未知、不完整或认不出结构时,草稿没法比:与「没给草稿」一样按关键词打分(不可执行的照样列出、标明原因)。
    # 正文认得出、只是没有数据来源的(只调函数的条目)照常比,比不上就不列,免得拿关键词凑数
    known = e.reason_code not in (NO_BODY, TRUNCATED) and (e.parsed.ok or bool(e.parsed.sources))
    usable = draft is not None and draft.ok and bool(draft.sources) and known
    exact = bool(draft_fp and e.sql and sqlparse.fingerprint(e.sql) == draft_fp)
    if exact:
        cov, score = Coverage(1.0, 1.0, True, (), False), 1.0
    elif usable:
        cov = coverage(e, draft)
        score = min(0.99, 0.45 * cov.src_cov + 0.35 * cov.col_cov * (cov.src_cov > 0)
                    + 0.1 * cov.filter_ok * (cov.src_cov > 0) + 0.1 * kw - 0.05 * len(cov.restricted)
                    - 0.05 * cov.needs_local)                     # 同样覆盖时,不用再加工的排前面
    else:
        cov, score = None, 0.8 * kw
    if e.owner_skill and e.runnable:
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
    reason = e.reason if verdict == NOT_RUNNABLE else (
        "草稿没给或解析不了，按关键词匹配：输出列是否满足要先用 show 核对" if cov is None else "；".join(cov.restricted))
    hint = local_hint(draft, e) if (verdict == SUPERSET and usable) else (
        "SELECT * FROM t" if verdict == SUPERSET else "")
    covered = exact or (cov is not None and not cov.missing and cov.src_cov >= 1.0)
    return Candidate(e, verdict, max(0.0, min(score, 1.0)), _how(verdict, e, missing), hint, tuple(missing), reason,
                     covered)


@dataclasses.dataclass(frozen=True)
class SearchResult:
    draft: Optional[sqlparse.Parsed]
    candidates: Tuple[Candidate, ...]
    notes: Tuple[str, ...] = ()           # 列字典给的提示(列 X 属于视图 Y 等)


def _best(e: WlEntry, need: str, drafts: Sequence[Optional[sqlparse.Parsed]], fp: str) -> Candidate:
    """几份草稿(原样的 + 按列字典纠正 / 反查的)各配一次,取得分高的;同分取原样的。"""
    cands = [judge_entry(e, need, d, fp) for d in drafts]
    return max(cands, key=lambda c: (round(c.score, 4), c.covered))


def search_full(entries: Sequence[WlEntry], need: str, draft_sql: str = "", top: int = DEFAULT_TOP) -> SearchResult:
    """草稿解析 → (没有或解析不了时)用「要什么」拼草稿 → 列字典补充配法 → 每个条目取最好的一次配法。不改入参。"""
    draft = sqlparse.parse(draft_sql) if (draft_sql or "").strip() else None
    fp = sqlparse.fingerprint(draft_sql) if draft is not None else ""
    from_need = draft is None or not draft.ok
    if from_need:
        draft = need_draft(need, entries) or draft           # 「要什么」里点名的表名、列名也拿来配
    base, drafts, notes = matchcols.alternatives(draft, from_need and draft is not None and draft.ok)
    cands = [_best(e, need, drafts, fp) for e in entries]
    keep = [c for c in cands if c.score >= MIN_SCORE]
    keep.sort(key=lambda c: (-round(c.score, 4), _RANK[c.verdict], c.entry.id))
    return SearchResult(base, tuple(keep[:max(1, min(int(top or DEFAULT_TOP), MAX_TOP))]), tuple(notes))


def search(entries: Sequence[WlEntry], need: str, draft_sql: str = "", top: int = DEFAULT_TOP
           ) -> Tuple[Optional[sqlparse.Parsed], List[Candidate]]:
    """返回 (草稿解析结果, 候选)。不改入参。"""
    res = search_full(entries, need, draft_sql, top)
    return res.draft, list(res.candidates)


def uncovered_sources(entries: Sequence[WlEntry], draft: Optional[sqlparse.Parsed]) -> List[str]:
    """草稿用到、但白名单里没有任何可执行条目读它的数据来源(按同义视图归一后比)。"""
    if draft is None or not draft.ok:
        return []
    covered = {canon(src) for e in entries if e.runnable for src in e.parsed.sources}
    return [src for src in draft.sources if canon(src) not in covered]


_EXECUTE = "用首选的直接可用 / 超集可用候选执行（记证据用 record 的写法）；不必再换说法检索"


def _runnable(cands: Sequence[Candidate], need_cover: bool) -> bool:
    return any(c.verdict in (DIRECT, SUPERSET) and c.entry.runnable and not c.entry.owner_skill
               and (c.covered or not need_cover) for c in cands)


def blocked_cover(cands: Sequence[Candidate]) -> Optional[Candidate]:
    """覆盖所需数据、但不予执行的条目(回答里要说明它在、为什么不执行)。"""
    return next((c for c in cands if c.verdict == NOT_RUNNABLE and c.covered), None)


def next_step(cands: Sequence[Candidate], uncovered: Sequence[str], has_draft: bool) -> str:
    """检索之后该做什么(一句话)。只有真覆盖了所需来源与列的候选才叫人执行或先用技能;前几名都只部分覆盖时指向申请。"""
    if _runnable(cands, True):
        return _EXECUTE
    skill = next((c for c in cands if c.verdict == USE_SKILL and c.covered), None)
    if skill is not None:
        return "首选是我方技能在用、且覆盖所需数据的条目：先用 %s；技能输出里确实没有所需列再直接执行它" % skill.entry.owner_skill
    blocked = blocked_cover(cands)
    if blocked is not None:
        e = blocked.entry
        return ("回答里要写明：白名单里有条目 #%s（%s）可取这项数据，但因「%s」不予执行。这项数据会改变结论就 propose "
                "提交申请（下面有申请写法）；否则基于现有证据作答" % (e.id, e.name, e.reason.rstrip("。；; ")))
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
    return "没给草稿时只能按关键词找：先用 show 核对候选的输出列，或补上草稿再检索一次"


def wants_proposal(cands: Sequence[Candidate], uncovered: Sequence[str], has_draft: bool) -> bool:
    """「下一步」指向申请时给填好草稿的申请写法。"""
    step = next_step(cands, uncovered, has_draft)
    return "propose" in step and (has_draft or step.startswith("回答里要写明"))
