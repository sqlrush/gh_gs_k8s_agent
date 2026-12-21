"""白名单索引:接口一的全量清单 → WlEntry(来源、所属技能、执行库、可执行判定与原因、结构化摘要)。

条目来源(origin):我方登记目录(scripts/registry/,除 api/、adhoc/)里的名字是 ours,adhoc/ 里的是 adhoc,其余是 site。
正文:清单回了完整正文就用它(它就是中间件会执行的那份);没回、或回的是我方正文被截断的一段时,我方 / 宽口径条目
用本地登记的正文;别的条目正文未知,不执行。不可执行的条目照样列出来,带原因。
"""
from __future__ import annotations

import dataclasses
import json
import pathlib
import re
import time
from collections import Counter
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..config import state_dir
from ..grmp import ops_cache, routing
from . import readonly, sqlparse
from . import sqltoken as st
from .localdefs import LocalDef, local_defs, owners_of
from .params import ParamSpec
from .settings import WlSettings

OURS, ADHOC, SITE = "ours", "adhoc", "site"
# 按三级申请登记的条目(v1.7.3 rc5):登记语句里的名字是「ext.<来源>_<指纹前 6 位>」(propose 生成,见 proposed_script_name)。
# 再次诊断同类问题时,这类条目就是上次为这个缺口拟的 SQL:检索里同分时排前面、标明出处,下一步先执行它。
PROPOSED_PREFIX = "ext."
_PROPOSED_NAME = re.compile(r"^ext\.[a-z0-9_]+_[0-9a-f]{6}$")


def proposed_script_name(slug: str, fingerprint: str) -> str:
    return "%s%s_%s" % (PROPOSED_PREFIX, slug, fingerprint[:6])


def from_proposal(name: str) -> bool:
    return bool(_PROPOSED_NAME.match(str(name or "").strip()))
POSTGRES_DB, BUSINESS_DB = "postgres", "business"
NON_SQL, NO_BODY, TRUNCATED, WRITE, DOUBTFUL, EXPLAIN = (
    "非 SQL 条目", "正文未知", "正文不完整", "非只读", "有疑问", "执行计划条目")
# 正文停在这些词上说明后面还有内容(被截断);逐个写成常量,别拼成一句话(参数建议扫描会把它当成句子读)
_CONTINUATION = frozenset((
    "select", "from", "where", "and", "or", "join", "on", "by", "as", "in", "not", "like", "ilike", "between",
    "case", "when", "then", "else", "union", "group", "order", "having", "limit", "distinct", "with", "set",
    "into", "values", "over", "partition"))


@dataclasses.dataclass(frozen=True)
class WlEntry:
    id: str
    name: str
    type: str
    origin: str
    params: Tuple[ParamSpec, ...] = ()
    sql: Optional[str] = None
    body_from: str = ""
    owner_skill: Optional[str] = None
    exec_db: str = POSTGRES_DB
    description: str = ""
    runnable: bool = False
    reason_code: str = ""
    reason: str = ""
    verdict: str = ""
    parsed: sqlparse.Parsed = sqlparse.Parsed()

    @property
    def user_params(self) -> Tuple[ParamSpec, ...]:
        """要模型填的参数(dbName 由技能自动填,不在其列)。"""
        return tuple(p for p in self.params if p.name != routing.PARAM)

    @property
    def from_proposal(self) -> bool:
        return from_proposal(self.name)

    @property
    def is_explain(self) -> bool:
        return self.reason_code == EXPLAIN

    def summary(self) -> Dict[str, object]:
        p = self.parsed
        return {"sources": list(p.sources), "columns": (["*"] if p.star else []) + list(p.columns),
                "filters": list(p.filters),
                "params": [{"name": s.name, "type": s.type, "required": s.required, "description": s.description}
                           for s in self.user_params],
                "limited": p.limited, "aggregated": p.aggregated, "exec_db": self.exec_db}


@dataclasses.dataclass(frozen=True)
class Catalog:
    entries: Tuple[WlEntry, ...] = ()
    with_body: bool = False
    refreshed_at: str = ""
    data_ip: str = ""

    @property
    def runnable(self) -> Tuple[WlEntry, ...]:
        return tuple(e for e in self.entries if e.runnable)

    def find(self, entry_id: str) -> Optional[WlEntry]:
        key = str(entry_id or "").strip()
        return next((e for e in self.entries if e.id == key), None)

    def meta(self) -> Dict[str, object]:
        return {"total": len(self.entries), "runnable": len(self.runnable), "with_body": self.with_body,
                "refreshed_at": self.refreshed_at}


# ---------------------------------------------------------------- 正文

def _cut_length(bodies: Iterable[str]) -> Optional[int]:
    """清单正文被统一截到同一长度的迹象:最长的那个长度有 3 条以上正文恰好一样长。"""
    lengths = Counter(len(b) for b in bodies if b)
    if not lengths:
        return None
    longest = max(lengths)
    return longest if lengths[longest] >= 3 else None


def looks_truncated(body: str, declared: Sequence[str], cut: Optional[int] = None) -> bool:
    """正文像是被截断的:引号 / 注释 / 括号没收尾、登记的参数在正文里找不到、停在一个要接下文的词上、带省略号。"""
    text = body.rstrip()
    if cut is not None and len(body) == cut:
        return True
    if text.endswith("...") or text.endswith("…"):
        return True
    toks = st.tokenize(text)
    if toks.unterminated or not st.balanced(toks.items) or not toks.items:
        return True
    if set(declared) - set(sqlparse.placeholders(text)):
        return True
    last = toks.items[-1]
    if last.kind == st.OP or (last.kind == st.PUNCT and last.text in "(,."):
        return True
    return last.kind == st.WORD and last.text.lower() in _CONTINUATION


def _same(a: str, b: str) -> bool:
    return sqlparse.normalize(a) == sqlparse.normalize(b)


def _prefix_of(listed: str, full: str) -> bool:
    """清单正文是我方登记正文的前一截(被截断,截在看不出破绽的地方)。"""
    head = listed.strip()
    return len(head) < len(full.strip()) and (full.strip().startswith(head) or
                                              sqlparse.normalize(full).startswith(sqlparse.normalize(head)))


def pick_body(cmd: Optional[str], local: Optional[LocalDef], declared: Sequence[str],
              cut: Optional[int]) -> Tuple[Optional[str], str, str]:
    """(正文, 来自 list / local / "", 问题代码)。"""
    listed = cmd if (cmd and cmd.strip()) else None
    if local is not None:
        if listed is not None and _same(listed, local.sql):
            return listed, "list", ""
        if listed is None or looks_truncated(listed, declared, cut) or _prefix_of(listed, local.sql):
            return local.sql, "local", ""            # 清单没给或给了半截:按我方登记的正文
        return listed, "list", ""                    # 中间件上是另一个版本:以它为准(执行的是它)
    if listed is None:
        return None, "", NO_BODY
    return listed, "list", (TRUNCATED if looks_truncated(listed, declared, cut) else "")


# ---------------------------------------------------------------- 可执行判定

def judge(entry_type: str, body: Optional[str], problem: str, settings: WlSettings) -> Tuple[bool, str, str, str]:
    """(可执行, 原因代码, 原因, 只读级别)。"""
    if entry_type != "SQL":
        return False, NON_SQL, "%s 类条目不走白名单取数（只执行 SQL 条目）" % (entry_type or "未标类型"), ""
    if problem == NO_BODY:
        return False, NO_BODY, "清单不返回这条的正文，也不是我方登记的条目，内容未知，不执行", ""
    if problem == TRUNCATED:
        return False, TRUNCATED, "清单里这条的正文不完整（疑似被截断），判不了是否只读，不执行", ""
    verdict = readonly.judge(body or "")
    if verdict.level == readonly.WRITE:
        return False, WRITE, "非只读：" + "；".join(verdict.reasons), verdict.level
    if verdict.explain:
        return False, EXPLAIN, "执行计划条目，只供申请预检，不用于取数", verdict.level
    if verdict.level == readonly.DOUBTFUL and not settings.allow_doubtful:
        return False, DOUBTFUL, "有疑问：%s；默认不执行" % "；".join(verdict.reasons), verdict.level
    return True, "", "", verdict.level


def _origin(name: str, local: Mapping[str, LocalDef]) -> str:
    d = local.get(name)
    if d is None:
        return SITE
    return ADHOC if d.group == "adhoc" else OURS


def _params(op, local: Optional[LocalDef]) -> Tuple[ParamSpec, ...]:
    notes = {p.name: p.description for p in local.params} if local is not None else {}
    return tuple(ParamSpec(p.name, p.data_type or "String", bool(p.required),
                           (p.description if p.description and p.description != op.name else notes.get(p.name, "")))
                 for p in op.params)


def entry_of(op, local: Mapping[str, LocalDef], owners: Mapping[str, str], settings: WlSettings,
             cut: Optional[int]) -> WlEntry:
    """一条 Operation → WlEntry。"""
    origin = _origin(op.name, local)
    mine = local.get(op.name)
    params = _params(op, mine)
    declared = [p.name for p in params if p.name != routing.PARAM]
    body, source, problem = pick_body(op.cmd, mine, declared, cut) if op.cmd_type == "SQL" else (op.cmd, "list", "")
    ok, code, reason, level = judge(op.cmd_type or "", body, problem, settings)
    parsed = sqlparse.parse(body) if (body and op.cmd_type == "SQL") else sqlparse.Parsed()
    desc = mine.description if mine is not None else (op.description if op.description != op.name else "")
    return WlEntry(
        id=op.id, name=op.name, type=op.cmd_type or "", origin=origin, params=params, sql=body, body_from=source,
        owner_skill=owners.get(op.name) if origin == OURS else None,
        exec_db=BUSINESS_DB if any(p.name == routing.PARAM for p in params) else POSTGRES_DB,
        description=desc, runnable=ok, reason_code=code, reason=reason, verdict=level, parsed=parsed)


def build(ops: Sequence, settings: WlSettings, local: Optional[Mapping[str, LocalDef]] = None,
          owners: Optional[Mapping[str, str]] = None, fetched_at: Optional[float] = None,
          data_ip: str = "") -> Catalog:
    """清单 → Catalog。纯函数(local / owners 不给时读本机登记目录与技能代码)。"""
    local = local_defs() if local is None else local
    owners = owners_of(tuple(sorted(n for n, d in local.items() if d.group != "adhoc"))) if owners is None else owners
    sql_bodies = [op.cmd for op in ops if op.cmd_type == "SQL" and op.cmd]
    cut = _cut_length(sql_bodies)
    entries = tuple(entry_of(op, local, owners, settings, cut) for op in ops)
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(fetched_at if fetched_at else time.time()))
    return Catalog(entries=entries, with_body=bool(sql_bodies), refreshed_at=when, data_ip=data_ip)


def load(client, settings: WlSettings, refresh: bool = False) -> Catalog:
    """按 GRMP 取数通道取清单(进程内 + 磁盘缓存,refresh 时重拉)并建索引。"""
    ops = client.operations(refresh=refresh)
    return build(ops, settings, fetched_at=client.operations_fetched_at(), data_ip=getattr(client, "data_ip", ""))


def cached_bodies(state: Optional[pathlib.Path] = None) -> List[str]:
    """本机已有的白名单正文(只读磁盘,不发请求):各实例清单磁盘缓存里 SQL 条目的 cmd,加我方登记目录的正文。
    回答出口检查用(不得复述白名单正文)。去重,保持先后。"""
    out: List[str] = []
    folder = (state or state_dir()) / ops_cache.OPS_CACHE_DIR
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            items = json.loads(path.read_text(encoding="utf-8")).get("list") or []
        except (OSError, ValueError, UnicodeDecodeError, AttributeError):
            continue
        out += [str(d["cmd"]) for d in items if isinstance(d, dict) and d.get("cmd")
                and str(d.get("cmd_type") or "SQL").upper() == "SQL"]
    out += [d.sql for d in local_defs().values()]
    return list(dict.fromkeys(b for b in out if b.strip()))


def not_runnable_counts(entries: Sequence[WlEntry]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for e in entries:
        if not e.runnable:
            out[e.reason_code] = out.get(e.reason_code, 0) + 1
    return out


def origin_counts(entries: Sequence[WlEntry]) -> Dict[str, int]:
    out = {OURS: 0, ADHOC: 0, SITE: 0}
    for e in entries:
        out[e.origin] = out.get(e.origin, 0) + 1
    return out


def type_counts(entries: Sequence[WlEntry]) -> Dict[str, int]:
    out: Dict[str, int] = {"SQL": 0, "API": 0, "PYTHON": 0}
    for e in entries:
        key = e.type or "未标类型"
        out[key] = out.get(key, 0) + 1
    return out


def by_id(entries: Sequence[WlEntry]) -> Dict[str, WlEntry]:
    return {e.id: e for e in entries}


def named(entries: Sequence[WlEntry], name: str) -> List[WlEntry]:
    return [e for e in entries if e.name == name]
