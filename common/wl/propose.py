"""三级:SQL 申请。检查(只读、结构、说明)→ 去重(白名单已能覆盖就改用二级;同一指纹复用原编号)→ 预检
(白名单里有执行计划条目时 EXPLAIN 一次,不执行语句)→ 登记语句 → 申请台账 → 回答区块。
"""
from __future__ import annotations

import dataclasses
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..grmp import routing, stale
from ..grmp.client import Operation, OperationParam
from . import catalog as cat
from . import match, proposals, regdml, sqlparse
from .answer import answer_block
from .catalog import Catalog, WlEntry
from .localdefs import local_defs
from .propose_check import (ProposedParam, explanation_problems, infer_exec_db, readonly_problems,
                            structure_problems)
from .settings import WlSettings

REDIRECT_SCORE = 0.89          # 来源、列、过滤全覆盖(0.9)以上
PRECHECK_DETAIL_MAX = 300


class ProposalRejected(ValueError):
    """检查不过:problems 逐条;redirect 有值时表示白名单里已有能覆盖的条目。"""

    def __init__(self, error: str, problems: Sequence[str], redirect: Optional[Dict[str, Any]] = None):
        super().__init__(error)
        self.error = error
        self.problems = tuple(problems)
        self.redirect = redirect


@dataclasses.dataclass(frozen=True)
class ProposalInput:
    sql: str
    purpose: str
    gap: str
    decides: str
    impact: str
    params: Tuple[ProposedParam, ...] = ()
    exec_db: str = ""
    ledger: str = ""
    instance: str = ""
    session: str = ""
    question: str = ""
    clock_text: str = ""


def check(inp: ProposalInput, settings: WlSettings) -> Tuple[sqlparse.Parsed, str]:
    """全部检查;不过抛 ProposalRejected。返回 (解析结果, 执行库)。"""
    parsed = sqlparse.parse(inp.sql)
    exec_db = inp.exec_db or (infer_exec_db(parsed) if parsed.ok else "postgres")
    problems = readonly_problems(inp.sql, settings.allow_doubtful)
    problems += structure_problems(inp.sql, parsed, inp.params, exec_db)
    problems += explanation_problems(inp.purpose, inp.gap, inp.decides, inp.impact, parsed)
    if problems:
        raise ProposalRejected("申请检查不过", problems)
    return parsed, exec_db


def redirect_for(catalog: Optional[Catalog], inp: ProposalInput) -> Optional[Dict[str, Any]]:
    """白名单里已有能完整覆盖这条 SQL 的条目时,给出改用哪条。"""
    if catalog is None:
        return None
    _draft, cands = match.search(catalog.entries, inp.purpose, inp.sql, top=3)
    for c in cands:
        full = not c.missing and c.score >= REDIRECT_SCORE
        if full and c.verdict in (match.DIRECT, match.SUPERSET, match.USE_SKILL):
            return {"id": c.entry.id, "name": c.entry.name, "verdict": c.verdict, "how": c.how,
                    "local_sql_hint": c.local_sql_hint}
    return None


def slug_of(parsed: sqlparse.Parsed) -> str:
    base = parsed.sources[0].split(".")[-1] if parsed.sources else "query"
    text = "".join(ch if (ch.isascii() and ch.isalnum()) else "_" for ch in base.lower()).strip("_")[:40] or "query"
    return text if text[0].isalpha() else "q_" + text


_ORIGIN_RANK = {"ours": 0, "adhoc": 1, "site": 2}


def explain_entry(catalog: Optional[Catalog]) -> Optional[WlEntry]:
    """可用来预检的执行计划条目:EXPLAIN(不带 ANALYZE)+ 一个占位,除 dbName 外没有别的必填参数。
    优先我方登记的(explain.* 一类),其次宽口径,最后才是本行自有的;同来源按编号。"""
    if catalog is None:
        return None
    usable = []
    for e in catalog.entries:
        target = e.parsed.explain_target
        others = [p for p in e.user_params if p.name != target and p.required]
        if e.is_explain and target and not others and e.verdict == "readonly":
            usable.append(e)
    usable.sort(key=lambda e: (_ORIGIN_RANK.get(e.origin, 3), e.id))
    return usable[0] if usable else None


def _rendered(sql: str, params: Sequence[ProposedParam]) -> str:
    from .params import ParamSpec, convert
    text = sql.strip().rstrip(";").strip()
    for p in params:
        value, _ = convert(ParamSpec(p.name, p.type), p.example)
        text = text.replace("{{%s}}" % p.name, value if value is not None else p.example)
    return text


def precheck(client: Any, catalog: Optional[Catalog], inp: ProposalInput, exec_db: str,
             target_db: str) -> Dict[str, str]:
    entry = explain_entry(catalog)
    if client is None or entry is None:
        why = "直连环境不经白名单" if client is None else "白名单里没有执行计划条目"
        return {"status": "skipped", "detail": why}
    values = {entry.parsed.explain_target: _rendered(inp.sql, inp.params)}
    if any(p.name == routing.PARAM for p in entry.params):
        values = {routing.PARAM: (target_db or routing.POSTGRES) if exec_db == "business" else routing.POSTGRES,
                  **values}
    try:
        client.invoke_id(entry.id, values)
    except Exception as exc:  # noqa: BLE001 —— 预检失败照实写进申请,不挡申请本身
        return {"status": "failed", "detail": str(exc)[:PRECHECK_DETAIL_MAX]}
    return {"status": "passed", "detail": "条目 #%s 生成了执行计划（只生成计划、不执行语句）" % entry.id}


def _now(inp: ProposalInput) -> str:
    return inp.clock_text or time.strftime("%Y-%m-%d %H:%M:%S")


def _use(inp: ProposalInput) -> Dict[str, Any]:
    return {"at": _now(inp), "instance": inp.instance, "session": inp.session,
            "ledger": inp.ledger, "question": inp.question[:500], "purpose": inp.purpose, "gap": inp.gap,
            "decides": inp.decides, "impact": inp.impact}


def _new_record(inp: ProposalInput, fp: str, exec_db: str, parsed: sqlparse.Parsed, pre: Dict[str, str],
                settings: WlSettings) -> Dict[str, Any]:
    pid = proposals.proposal_id(fp)
    name = "ext.%s_%s" % (slug_of(parsed), fp[:6])
    body = regdml.body_text(inp.sql)
    rec = regdml.record_of(name, body, [(p.name, p.type) for p in inp.params], exec_db)
    return {"proposal_id": pid, "fingerprint": fp, "script_name": name, "sql": body.rstrip("\n"), "purpose": inp.purpose,
            "params": [p.to_dict() for p in inp.params], "exec_db": exec_db, "precheck": pre,
            "dml": regdml.insert_statement(rec, settings.create_user),
            "sources": list(parsed.sources), "columns": list(parsed.columns),
            "created_at": _now(inp), "instances": [inp.instance] if inp.instance else [],
            "uses": [_use(inp)]}


def _with_use(old: Dict[str, Any], inp: ProposalInput) -> Dict[str, Any]:
    insts: List[str] = list(old.get("instances") or [])
    if inp.instance and inp.instance not in insts:
        insts = insts + [inp.instance]
    return {**old, "instances": insts, "uses": list(old.get("uses") or []) + [_use(inp)]}


def import_hint(catalog: Optional[Catalog], inp: ProposalInput, settings: WlSettings) -> str:
    """本版登记了、但这个实例的白名单里还没有的条目(我方 / 宽口径)能完整覆盖这条申请时,提示直接导入那一条。"""
    if catalog is None:
        return ""
    local = local_defs()
    present = {e.name for e in catalog.entries}
    ops = [Operation("local:" + d.name, d.name, "SQL", d.sql,
                     params=(((OperationParam(routing.PARAM, "String", False, ""),)
                              if d.database_type == routing.APPBUSINESS else ())
                             + tuple(OperationParam(p.name, p.type or "String", True, p.description) for p in d.params)))
           for name, d in sorted(local.items()) if name not in present]
    if not ops:
        return ""
    entries = cat.build(ops, settings, local=local, owners={}).entries
    _draft, cands = match.search(entries, inp.purpose, inp.sql, top=1)
    top = cands[0] if cands else None
    if top is None or top.missing or top.score < REDIRECT_SCORE or top.verdict not in (match.DIRECT, match.SUPERSET):
        return ""
    delta = stale.delta_of(stale.missing_finding(top.entry.name))
    return "本版登记的 %s 能覆盖这条申请（这个实例的白名单里还没导入它%s）：导入这一条即可，不必另行登记" % (
        top.entry.name, "，在 %s 里" % delta if delta else "")


def submit(inp: ProposalInput, settings: WlSettings, catalog: Optional[Catalog] = None, client: Any = None,
           target_db: str = "") -> Dict[str, Any]:
    """完整流程;检查不过 / 已能覆盖抛 ProposalRejected。返回 propose 的 JSON 输出。"""
    parsed, exec_db = check(inp, settings)
    redirect = redirect_for(catalog, inp)
    if redirect is not None:
        raise ProposalRejected("白名单里已有能覆盖的条目 #%s（%s），请改用 run 取数，不用申请" % (
            redirect["id"], redirect["name"]), [redirect["how"]], redirect)
    fp = sqlparse.fingerprint(inp.sql)
    old = proposals.find_by_fingerprint(fp)
    if old is not None:
        record, status = _with_use({k: v for k, v in old.items() if k != "ledger_file"}, inp), "duplicate"
    else:
        pre = precheck(client, catalog, inp, exec_db, target_db)
        record, status = _new_record(inp, fp, exec_db, parsed, pre, settings), "new"
    out = {"proposal_id": record["proposal_id"], "status": status, "redirect": None,
           "script_name": record["script_name"], "sql": record["sql"], "params": record["params"],
           "purpose": inp.purpose, "gap": inp.gap, "decides": inp.decides, "impact": inp.impact,
           "exec_db": record["exec_db"], "precheck": record["precheck"], "dml": record["dml"],
           "import_hint": import_hint(catalog, inp, settings), "ledger_file": str(proposals.path_for(record["proposal_id"]))}
    block = answer_block(out, settings)
    uses = list(record["uses"])
    # 申请清单里留回答区块原文(最近一次的放顶层,每次申请各留一份):出口检查据此把整块按原文还原
    saved = {**record, "answer_block": block, "uses": uses[:-1] + [{**uses[-1], "answer_block": block}]}
    path = proposals.save(saved)
    return {**out, "ledger_file": str(path), "answer_block": block}
