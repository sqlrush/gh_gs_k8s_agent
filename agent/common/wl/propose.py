"""三级:SQL 申请。检查(只读、结构、说明)→ 去重(白名单已能覆盖就改用二级;同一指纹复用原编号)→ 预检
(白名单里有执行计划条目时 EXPLAIN 一次,不执行语句)→ 列核对(预检报列不存在才退回;预检没做成时,本地列字典里
找不到的列写进预检说明)→ 登记语句 → 申请台账 → 回答区块。
新申请另有两类「退回一次」(v1.7.2 rc8,propose_hold):预检前查按对象种类报错的函数没写进 CASE WHEN;
预检没过、中间件没回原因、SQL 又读了字典里查不到的系统视图样来源。同一条 SQL 每类只退回一次,不占申请次数。
可选的 remedy(v1.7.3 rc8,见 remedy.py):判读确认后由 DBA 人工执行的一条处置语句,不收就退回(不登记、不占次数),
收下就写进区块一行。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..grmp import routing, stale
from ..grmp.client import Operation, OperationParam
from ..kb import version_facts
from . import catalog as cat
from . import match, matchcols, proposals, propose_ext, propose_hold, regdml, remedy, runcache, sqlparse, syscols
from .answer import answer_block
from .catalog import Catalog, WlEntry
from .localdefs import local_defs
from .propose_check import (ProposedParam, column_problems, explanation_problems, infer_exec_db, readonly_problems,
                            structure_problems, unfetched_change_problems)
from .settings import WlSettings

logger = logging.getLogger(__name__)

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
    columns_checked: bool = False      # 提交方已按产品文档核对过字典查不到的列:只改预检说明的写法(v1.7.2 rc7)
    remedy: str = ""                   # 可选:判读确认后由 DBA 经审批人工执行的一条处置语句(v1.7.3 rc8,remedy.py)


def _ledger_of(inp: ProposalInput) -> Any:
    """--ledger 给的本问题台账(只读);没给时为 None。读不了抛错,由调用方决定怎么报。"""
    path = (inp.ledger or "").strip()
    if not path:
        return None
    from ..evidence.ledger import load_ledger
    return load_ledger(path)


def _env_of(inp: ProposalInput) -> str:
    """本问题台账里的环境摘要(版本知识按它判断适用);没给台账或读不了时为空串(按「认不出环境」算)。"""
    try:
        ledger = _ledger_of(inp)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("申请检查读台账失败,版本检查按认不出环境算: %s", exc)
        return ""
    return str(getattr(ledger, "env_summary", "") or "") if ledger is not None else ""


def ledger_problems(inp: ProposalInput) -> List[str]:
    """带 --ledger 时按本问题台账核对四项说明(v1.7.2 rc7):台账里「未取数」的变更类型(corrections.change_coverage)
    不能写成「没有变更」。台账读不了时不在这里退回 —— 申请照常走,登记进台账那一步会如实报台账的问题。"""
    try:
        ledger = _ledger_of(inp)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("申请检查读台账失败,跳过台账核对: %s", exc)
        return []
    if ledger is None:
        return []
    from ..evidence.corrections import _CHANGE_TYPES, change_coverage
    _item, missing = change_coverage(ledger)
    fields = (("--purpose（这条 SQL 能拿到什么）", inp.purpose), ("--gap（现在缺什么）", inp.gap),
              ("--decides（拿到后怎么判断）", inp.decides), ("--impact（对结论的影响）", inp.impact))
    return unfetched_change_problems(fields, missing, _CHANGE_TYPES)


def check(inp: ProposalInput, settings: WlSettings) -> Tuple[sqlparse.Parsed, str]:
    """全部检查;不过抛 ProposalRejected。返回 (解析结果, 执行库)。"""
    parsed = sqlparse.parse(inp.sql)
    exec_db = inp.exec_db or (infer_exec_db(parsed) if parsed.ok else "postgres")
    problems = readonly_problems(inp.sql, settings.allow_doubtful)
    problems += structure_problems(inp.sql, parsed, inp.params, exec_db)
    problems += explanation_problems(inp.purpose, inp.gap, inp.decides, inp.impact, parsed, inp.sql)
    problems += ledger_problems(inp)
    problems += version_facts.sql_problems(inp.sql, (inp.purpose, inp.decides), _env_of(inp))   # v1.7.7 P5
    if problems:
        raise ProposalRejected("申请检查不过", problems)
    return parsed, exec_db


def remedy_problems(inp: ProposalInput) -> List[str]:
    """可选的处置语句不收的原因;没填或收下时为空列表。对象按本次申请的 SQL、参数、四项说明与台账读数核对。"""
    if not remedy.statement_of(inp.remedy):
        return []
    try:
        ledger = _ledger_of(inp)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logger.warning("核对处置语句时读台账失败,只按申请本身核对: %s", exc)
        ledger = None
    texts = [inp.sql, inp.purpose, inp.gap, inp.decides, inp.impact] + [
        " ".join((p.name, p.description, p.example)) for p in inp.params]
    return remedy.problems(inp.remedy, texts, remedy.ledger_readings(ledger))


def redirect_for(catalog: Optional[Catalog], inp: ProposalInput) -> Optional[Dict[str, Any]]:
    """白名单里已有能完整覆盖这条 SQL 的条目时,给出改用哪条。SQL 引用了列字典里查不到的列时,条目要真输出这一列:
    按「去掉这一列再配」那份草稿配上的不算覆盖(v1.7.2 rc7)。"""
    if catalog is None:
        return None
    draft, cands = match.search(catalog.entries, inp.purpose, inp.sql, top=3)
    absent = [col for col, _views in matchcols.absent_columns(draft, inp.sql)]
    for c in cands:
        lacks = matchcols.lacks_column(c.entry, draft)
        full = not c.missing and c.score >= REDIRECT_SCORE and not any(lacks(col) for col in absent)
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
    use = {"at": _now(inp), "instance": inp.instance, "session": inp.session,
           "ledger": inp.ledger, "question": inp.question[:500], "purpose": inp.purpose, "gap": inp.gap,
           "decides": inp.decides, "impact": inp.impact}
    fix = remedy.statement_of(inp.remedy)
    return {**use, "remedy": fix} if fix else use


def _new_record(inp: ProposalInput, fp: str, exec_db: str, parsed: sqlparse.Parsed, pre: Dict[str, str],
                settings: WlSettings) -> Dict[str, Any]:
    pid = proposals.proposal_id(fp)
    name = cat.proposed_script_name(slug_of(parsed), fp)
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


COLUMN_NOTE_KEYS = ("unchecked_columns", "declared_columns", "column_dictionary")


def column_note(pre: Dict[str, Any], inp: ProposalInput, parsed: sqlparse.Parsed) -> Dict[str, Any]:
    """预检之后的列核对,以真实库上的执行计划预检为准(返回新的预检字典):
    预检报「列不存在」→ 退回(ProposalRejected,结合本地列字典提示可能写错,不占申请次数);
    预检通过 → 不另加说明;预检没做成(未预检 / 别的原因没过)而本地列字典里找不到 SQL 引用的列 → 记下这几列
    (unchecked_columns;带 --columns-checked 时记为 declared_columns),申请区块提示登记前核对。"""
    base = {k: v for k, v in dict(pre or {}).items() if k not in COLUMN_NOTE_KEYS}
    if base.get("status") == "failed":
        problems = column_problems(str(base.get("detail") or ""), inp.sql, parsed)
        if problems:
            raise ProposalRejected("执行计划预检报列不存在", problems)
    if base.get("status") == "passed":
        return base
    absent = [col for col, _views in matchcols.absent_columns(parsed, inp.sql)]
    if not absent:
        return base
    key = "declared_columns" if inp.columns_checked else "unchecked_columns"
    return {**base, key: absent, "column_dictionary": syscols.load().label}


def proposed_entry_problems(catalog: Optional[Catalog], inp: ProposalInput, parsed: sqlparse.Parsed) -> List[str]:
    """白名单里有与这条申请相关、本会话还没执行的登记条目,或本会话已执行过登记条目时要退回的几句(见 propose_ext)。"""
    if catalog is None:
        return []
    done = set(runcache.entries_run(inp.session))
    rel = propose_ext.related(catalog.entries, parsed, (inp.purpose, inp.gap, inp.decides, inp.impact))
    ran = [e for e in catalog.entries if e.from_proposal and e.id in done]
    return propose_ext.problems([(e, why) for e, why in rel if e.id not in done], ran)


def unrun_proposed(catalog: Optional[Catalog], inp: ProposalInput, parsed: sqlparse.Parsed) -> List[Tuple[Any, str]]:
    """与这条申请相关、本会话还没执行过的登记条目(执行次数用完时只用来写提示)。"""
    if catalog is None:
        return []
    done = set(runcache.entries_run(inp.session))
    rel = propose_ext.related(catalog.entries, parsed, (inp.purpose, inp.gap, inp.decides, inp.impact))
    return [(e, why) for e, why in rel if e.id not in done]


def same_object_problems(catalog: Optional[Catalog], inp: ProposalInput, parsed: sqlparse.Parsed) -> List[str]:
    """本会话成功执行过、与这条申请覆盖同一对象的登记条目要退回的几句(每次都退回,见 propose_ext.executed_same)。"""
    if catalog is None:
        return []
    found = propose_ext.executed_same(catalog.entries, runcache.runs(inp.session), parsed, inp.sql)
    return propose_ext.same_problems(found)


def _hold_once(fp: str, kind: str, error: str, problems: Sequence[str]) -> None:
    """这条 SQL 这一类还没退回过、又有问题时退回(ProposalRejected,不占申请次数);退回过或没问题时放行。"""
    held = propose_hold.once(fp, kind, problems)
    if held:
        raise ProposalRejected(error, held)


def submit(inp: ProposalInput, settings: WlSettings, catalog: Optional[Catalog] = None, client: Any = None,
           target_db: str = "", runs_left: Optional[int] = None) -> Dict[str, Any]:
    """完整流程;检查不过 / 已能覆盖抛 ProposalRejected。返回 propose 的 JSON 输出。
    runs_left:本问题剩余执行次数(v1.7.3 rc9);为 0 时相关登记条目不再退回(已经执行不了),改在输出里给 ext_note。"""
    parsed, exec_db = check(inp, settings)
    redirect = redirect_for(catalog, inp)
    if redirect is not None:
        raise ProposalRejected("白名单里已有能覆盖的条目 #%s（%s），请改用 run 取数，不用申请" % (
            redirect["id"], redirect["name"]), [redirect["how"]], redirect)
    held = remedy_problems(inp)
    if held:
        raise ProposalRejected(remedy.ERROR, held + [remedy.RETRY])
    same = same_object_problems(catalog, inp, parsed)
    if same:
        raise ProposalRejected(propose_ext.SAME_ERROR, same)
    # 申请登记的是可复用模板，示例值和具体实例不参与去重。旧台账必须核对路由与参数后才能沿用。
    sql_fp, ext_note = sqlparse.fingerprint(inp.sql), ""
    contract = sorted((p.name, p.type) for p in inp.params)
    fp = hashlib.sha256(json.dumps([sql_fp, exec_db, contract]).encode()).hexdigest()
    old = proposals.find_by_fingerprint(fp)
    if old is None:
        legacy = proposals.find_by_fingerprint(sql_fp)
        params = legacy.get("params") if legacy else None
        if legacy and legacy.get("exec_db") == exec_db and isinstance(params, list):
            if (all(isinstance(p, dict) for p in params)
                    and sorted((str(p.get("name")), str(p.get("type"))) for p in params) == contract):
                old = legacy
    if old is not None:
        record, status = _with_use({k: v for k, v in old.items() if k != "ledger_file"}, inp), "duplicate"
    else:
        if runs_left == 0:
            ext_note = propose_ext.exhausted_note(unrun_proposed(catalog, inp, parsed))
        else:
            _hold_once(propose_ext.hold_key(inp.session, fp), propose_ext.KIND, propose_ext.ERROR,
                       proposed_entry_problems(catalog, inp, parsed))
        _hold_once(fp, propose_hold.KIND, propose_hold.KIND_ERROR, propose_hold.kind_problems(inp.sql))
        pre = precheck(client, catalog, inp, exec_db, target_db)
        _hold_once(fp, propose_hold.OPAQUE, propose_hold.OPAQUE_ERROR,
                   propose_hold.opaque_problems(pre, parsed, inp.columns_checked))
        record, status = _new_record(inp, fp, exec_db, parsed, pre, settings), "new"
    record = {**record, "precheck": column_note(dict(record.get("precheck") or {}), inp, parsed)}
    out = {"proposal_id": record["proposal_id"], "status": status, "redirect": None,
           "script_name": record["script_name"], "sql": record["sql"], "params": record["params"],
           "purpose": inp.purpose, "gap": inp.gap, "decides": inp.decides, "impact": inp.impact,
           "exec_db": record["exec_db"], "precheck": record["precheck"], "dml": record["dml"],
           "import_hint": import_hint(catalog, inp, settings), "ledger_file": str(proposals.path_for(record["proposal_id"]))}
    fix = remedy.statement_of(inp.remedy)
    out = {**out, "remedy": fix} if fix else out          # 没填时输出与以前逐键一致
    out = {**out, "ext_note": ext_note} if ext_note else out
    block = answer_block(out, settings)
    uses = list(record["uses"])
    # 申请清单里留回答区块原文(最近一次的放顶层,每次申请各留一份):出口检查据此把整块按原文还原
    saved = {**record, "answer_block": block, "uses": uses[:-1] + [{**uses[-1], "answer_block": block}]}
    path = proposals.save(saved)
    return {**out, "ledger_file": str(path), "answer_block": block}
