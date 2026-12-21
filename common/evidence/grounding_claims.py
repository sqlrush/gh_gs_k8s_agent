"""核对判断里的数字与对象(从 grounding.py 拆出,v1.7.0):数字要在所引实测里找到同口径的读数,锁等待时长要有计时依据。

grounding.py 用模块级 __getattr__ 转发这里的名字,原来的 `grounding.ungrounded_number` 等写法照旧可用。
"""
from __future__ import annotations

import dataclasses
import re
from decimal import Decimal
from typing import Mapping, Tuple

from ..kb.text import normalize
from ..triage.lock_chain import estimated_lock_seconds
from ..wl import sqlparse, syscols
from . import paramchange
from .grounding import (_AMOUNT, _DURATION, _KB_CODE, _NUMBER, _REFERENCE, _amount, _missing_mechanism, _named_facts,
                        entries, item_text, mentions, root_ids, strings)


# 计数类的列名(v1.7.2 rc7):白名单取数按列名记 metric(cnt = 91),「91 个会话」要认得出;按「_」分隔的整词配,不用短子串
COUNT_COLUMNS = ("cnt", "count", "conns", "connections", "numbackends")
_KD_CODE = re.compile(r"KD-\d{4}")
FLOAT_NOISE = Decimal("1e-6")      # 浮点表示误差的相对上限(_rounded)
_COUNT_COLUMN = re.compile(r"(?:^|_)(?:%s)(?:_|$)" % "|".join(COUNT_COLUMNS))


def _metric_amounts(it):
    metric = it.metric.lower()
    if metric.endswith("_ms_per_s"):
        unit = "毫秒/秒"
    elif "pct" in metric or "ratio" in metric:
        unit = "%"
    elif metric.endswith(("_ms", "_sec", "_s", "_seconds", "_bytes")):
        unit = {"ms": "ms", "sec": "s", "s": "s", "seconds": "s", "bytes": "b"}[metric.rsplit("_", 1)[1]]
    elif re.search(r"rows|tup", metric):
        unit = "行"
    elif "pages" in metric:
        unit = "页"
    elif "calls" in metric:
        unit = "次"
    elif re.search(r"waiter|count|sessions|locks", metric) or _COUNT_COLUMN.search(metric):
        unit = "个"
    else:
        return set()
    return {_amount(n, unit) for n in (it.value, it.baseline) if isinstance(n, (int, float))}


def _query_cap_in_context(before, number, rows):
    """只认所引原语句的行数上限，不能用 LIMIT 证明实际行数。"""
    clause = re.split(r"[，,。；;]", before)[-1]
    if re.search(r"实际|实测|返回|回滚|影响|扫描了|命中了", clause):
        return False
    if not re.search(r"(?:取前|再取|最多取|至多取|取\s*[a-z_][\w.]*\s*(?:最大|最小)的)\s*$", clause):
        return False
    for item in rows:
        if item.source != "sqltune.plan":
            continue
        statement, separator, _ = item.summary.partition("。")
        if not separator or not statement.startswith("本次语句 ") or re.search(r"--|/\*|\$[\w]*\$", statement):
            continue
        limit = re.search(r"\blimit\s+(\d+)\s*;?\s*$", statement, re.I)
        if limit and Decimal(limit[1]) == number:
            return True
    return False


def ungrounded_number(text, rows, context=""):
    """先核单位，再核其余数字。台账编号、时间戳不能冒充等待者数或贡献率。"""
    facts = normalize(" ".join([*(item_text(it) for it in rows), context]))
    text = normalize(_KB_CODE.sub("", _REFERENCE.sub("", text)))
    amounts = {_amount(*m.groups()) for m in _AMOUNT.finditer(facts)}
    for it in rows:
        amounts.update(_metric_amounts(it))
        amounts.update(paramchange.amounts(it))      # 参数变更记录:65536 kB 与 64MB 同一个量
    for m in _AMOUNT.finditer(text):
        kind, value = _amount(*m.groups())
        if (kind, value) in amounts or _rounded(value, (n for k, n in amounts if k == kind)):
            continue
        if kind == "时间" and any(hit.start(1) == m.start(1) and _supported_wait(hit, text, rows)
                                for hit in _WAIT_DURATION.finditer(text)):
            continue
        if kind in ("行", "条") and _query_cap_in_context(text[:m.start()], value, rows):
            continue
        if kind == "%" and re.search(r"(?:约|大致|大概)\s*$", text[:m.start()]):
            half_unit = Decimal(5).scaleb(value.as_tuple().exponent - 1)
            if any(k == kind and abs(n - value) <= half_unit for k, n in amounts):
                continue
        return m.group()
    rest = _AMOUNT.sub("", text)
    numbers = {Decimal(x.replace(",", "")) for x in _NUMBER.findall(facts)}
    return next((n for n in _NUMBER.findall(rest) if Decimal(n.replace(",", "")) not in numbers
                 and not _rounded(Decimal(n.replace(",", "")), numbers)), "")


def _rounded(value, measured):
    """value 与某个实测读数只差浮点表示误差(v1.7.3):中间件返回的 2.419999992948824 写成 2.42。
    只认相对误差在 FLOAT_NOISE 以内的;真正的四舍五入(62.5 写成 63)不算,照旧要带「约」(见上面百分比那条)。"""
    bound = abs(value) * FLOAT_NOISE if value else FLOAT_NOISE
    return any(abs(n - value) <= bound for n in measured if n != value)


def _kb_context(ids, ledger, catalog):
    """只取条目正文，检索得分、案例编号及日期不能充当阈值。"""
    records = [record for group in ledger.kb_hits.values() for record in group
               if isinstance(record, Mapping) and record.get("id") in ids]
    if catalog:
        for rid in filter(None, ids):
            entry = catalog.find(rid)
            if entry:
                records.append({**entry.meta, "title": entry.title, "summary": entry.summary})
    fields = ("title", "summary", "rule", "sections", "distinguishing_evidence", "action_conditions", "action", "anti_patterns",
              "fixed_in", "affected_versions", "verdict", "criteria", "workarounds", "conclusion")
    return " ".join(s for row in records for k in fields for _, s in strings(row.get(k)))


_WAIT_DURATION = re.compile(
    r"(?:等锁|锁等待|等(?:待)?(?:这把|该|同一把)?(?:行锁|表锁|锁)|(?:已被|被)(?:阻塞|挡住|挡)|排队|已等待)"
    r"(?:已持续|已达|长达|了|耗时|时间为|时长为?|持续)?"
    r"\s*(?:大约|约)?\s*(\d+(?:\.\d+)?)\s*(毫秒|分钟|小时|秒|ms|s)(?![A-Za-z])", re.I)


def _wait_times(items):
    amounts = set()
    for item in items:
        metric = re.fullmatch(r"(?:lock_)?wait_(ms|s|seconds)", item.metric, re.I)
        if metric and isinstance(item.value, (int, float)):
            amounts.add(_amount(item.value, "ms" if metric[1].lower() == "ms" else "s"))
        # SQL 内的字面文字不能当作数据库计时。
        for hit in _WAIT_DURATION.finditer(item.summary.partition("，持锁方语句")[0]):
            amounts.add(_amount(*hit.groups()))
    return amounts


def _supported_wait(hit, text, rows):
    measured = _wait_times(rows)
    number, unit = hit.groups()
    wanted = _amount(number, unit)
    candidates = measured
    if not measured:
        if re.search(r"实际|实测|精确|整整|准确", text[:hit.end()]):
            return False
        samples = [(r, s) for r in rows if r.source == "triage.lock_chain" and r.metric == "root_waiters"
                   for s in r.waiter_statements]
        if len(samples) != 1:
            samples = [(r, s) for r, s in samples if any(mentions(text, value) for value in
                       (s.get("app"), s.get("sessionid")) if value)]
        if len(samples) != 1:
            return False
        age = estimated_lock_seconds(*samples[0])
        candidates = {_amount(age, "s")} if age is not None else set()
    if wanted in candidates:
        return True
    if "约" not in hit.group():
        return False
    half_unit = Decimal(5).scaleb(Decimal(number).as_tuple().exponent - 1) * _DURATION[unit.lower()]
    return any(wanted[1] - half_unit <= value < wanted[1] + half_unit for _, value in candidates)


def sampled_wait_clause(text, rows):
    """允许将实测锁等待边口语化；句内其他主张仍逐项按原有证据校验。"""
    hit = _WAIT_DURATION.search(text)
    if not hit or hit.end() != len(text):
        return False
    subject = text[:hit.start()]
    return (bool(re.fullmatch(r"(?:该|这条|该条|同一个)?(?:等待方(?:的)?(?:语句|更新|会话)?|更新|语句)?(?:已经|已|正在)?", subject))
            and _supported_wait(hit, text, rows))


# 潜在根因的待取证对象(v1.7.2 rc8):本问题白名单申请要读的对象。潜在根因本来就在等这份数据,说法里点名它们不算
# 「所引实测没有涉及的对象」。只用于对象核对:不算实测、不进数字核对,也不顶「至少引一条实测」(门 1)。
# 「要读的对象」按 SQL 结构取,不按原文里出现过就算:
#   · 数据来源(FROM / JOIN 的表和视图);
#   · 和名称列用 = 或 IN 比较的字符串常量(WHERE / ON 里的 relname = 'x' 这类)。名称列不写死清单:列名以 name 结尾
#     (模式名列另认 _schema 结尾),来源都在本地列字典(wl/syscols)里时还要是这些来源的列;
#   · 转成 reg* 类型的字符串常量(c.oid = 'sch.tbl'::regclass 这类),按点拆出模式名;
#   · {{占位}} 先按申请参数的示例值代入再认。
# 在输出列、LIKE 模式、注释里出现的名字不算。
NAME_SUFFIX = "name"
SCHEMA_SUFFIXES = ("nspname", "schemaname", "_schema")
SCHEMA_REG_TYPE = "regnamespace"
_QUOTED = r"'(?:[^']|'')*'"
_NAME_LITERAL = re.compile(r"(?<![\w$])(?:[a-z_][\w$]*\.)?(?P<col>[a-z_][\w$]*)\s*(?:=\s*(?P<one>%s)|in\s*\((?P<many>\s*%s(?:\s*,\s*%s)*)\s*\))"
                           % (_QUOTED, _QUOTED, _QUOTED), re.I)
_REG_LITERAL = re.compile(r"(?P<value>%s)\s*::\s*(?P<kind>reg[a-z]+)\b" % _QUOTED, re.I)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
POTENTIAL_OBJECT_NOTE = "潜在根因照这条改写或补引实测即可，不用换状态："


@dataclasses.dataclass(frozen=True)
class PendingRead:
    """一条申请要读的对象(都已小写):数据来源(可能带模式名)、带模式名的对象常量、名称列常量、模式名常量。"""
    sources: Tuple[str, ...] = ()
    names: Tuple[str, ...] = ()
    schemas: Tuple[str, ...] = ()
    qualified: Tuple[str, ...] = ()

    def reads(self, obj: str) -> bool:
        """申请读到这个对象:来源或带模式名的常量全名相同;或表名是不带模式的来源、名称列常量,且(带模式名时)模式对得上。"""
        low = obj.strip().lower()
        if low in self.sources or low in self.qualified:
            return True
        schema, _, table = low.rpartition(".")
        bare = {s for s in self.sources if "." not in s}
        if table not in self.names and table not in bare:
            return False
        return not schema or not self.schemas or schema in self.schemas


def _unquote(literal: str) -> str:
    return literal[1:-1].replace("''", "'").strip()


def _with_examples(sql: str, params) -> str:
    """{{占位}} 换成申请参数的示例值(字符串里的单引号按 SQL 写法双写);没有示例的占位原样留着。"""
    for param in params or ():
        name = str(param.get("name") or "").strip() if isinstance(param, Mapping) else ""
        example = param.get("example") if name else None
        if example is not None and str(example).strip():
            sql = sql.replace("{{%s}}" % name, str(example).strip().replace("'", "''"))
    return sql


def _is_schema_column(col: str) -> bool:
    return col.endswith(SCHEMA_SUFFIXES)


def _name_column_test(sources: Tuple[str, ...]):
    """名称列的判断:列名以 name 结尾或是模式名列;来源都在本地列字典里时还要是这些来源的列,有查不到的来源时只按列名认。"""
    known = syscols.load().columns_of_all(sources) if sources else None
    return lambda col: (col.endswith(NAME_SUFFIX) or _is_schema_column(col)) and (known is None or col in known)


def _name_literals(sql: str, sources: Tuple[str, ...]) -> Tuple[Tuple[str, str], ...]:
    """和名称列用 = 或 IN 比较的字符串常量:((列名, 常量), ...),都小写。"""
    is_name = _name_column_test(sources)
    pairs = []
    for hit in _NAME_LITERAL.finditer(sql):
        col = hit.group("col").lower()
        if is_name(col):
            values = re.findall(_QUOTED, hit.group("one") or hit.group("many") or "")
            pairs.extend((col, _unquote(v).lower()) for v in values)
    return tuple(pair for pair in pairs if pair[1])


def _reg_literals(sql: str) -> Tuple[Tuple[str, str], ...]:
    """转成 reg* 类型的字符串常量:((模式名, 对象名), ...);函数签名的参数表去掉,带引号的标识符去掉引号。"""
    out = []
    for hit in _REG_LITERAL.finditer(sql):
        name = re.sub(r"\(.*\)$", "", _unquote(hit.group("value"))).replace('"', "").strip().lower()
        if hit.group("kind").lower() == SCHEMA_REG_TYPE:
            out.append((name, ""))
        elif name:
            schema, _, obj = name.rpartition(".")
            out.append((schema, obj))
    return tuple(out)


def pending_read(sql: str, params=()) -> PendingRead:
    """一条申请 SQL 要读的对象;解析不出数据来源时只按常量认。"""
    text = _SQL_COMMENT.sub(" ", _with_examples(sql or "", params))
    sources = tuple(sqlparse.parse(text).sources)
    literals = _name_literals(text, sources)
    regs = _reg_literals(text)
    return PendingRead(sources=sources,
                       names=tuple(v for col, v in literals if not _is_schema_column(col)) + tuple(o for s, o in regs if o and not s),
                       schemas=tuple(v for col, v in literals if _is_schema_column(col)) + tuple(s for s, o in regs if s and not o),
                       qualified=tuple("%s.%s" % (s, o) for s, o in regs if s and o))


def pending_reads(ledger) -> Tuple[PendingRead, ...]:
    """本问题每条白名单申请要读的对象;没有申请时为空。"""
    proposals = [p for p in getattr(ledger, "wl_proposals", ()) or () if isinstance(p, Mapping)]
    return tuple(pending_read(str(p.get("sql") or ""), p.get("params") or ()) for p in proposals
                 if str(p.get("sql") or "").strip())


def _pending_names(obj, pending):
    """待取证对象:某一条申请按结构读到这个对象。"""
    return any(read.reads(obj) for read in pending)


def _foreign_object(value, rows, common, pending):
    """说法里第一个所引实测没有涉及、也不是待取证对象的对象名;都涉及到时为空串。"""
    checked = set()
    foreign = _named_facts(value, rows, common)
    while foreign and foreign not in checked and _pending_names(foreign, pending):
        checked.add(foreign)
        value = re.sub(re.escape(foreign), " ", value, flags=re.I)
        foreign = _named_facts(value, rows, common)
    return foreign


def _root_claim_errors(root, ledger, common, pending=(), potential=False):
    """pending:潜在根因的待取证对象(pending_reads);potential 时退回说明写明照改即可、不用换状态(前缀不改动末尾的对象名)。"""
    ids = root_ids(root)
    values = (root.title, root.impact, root.app_view, root.db_mechanism, root.mechanism, *root.evidence_points)
    direct = entries(ids, ledger)
    for value in values:
        for hit in _WAIT_DURATION.finditer(value):
            if not _supported_wait(hit, value, direct):
                yield "root_causes", "gate2.unsupported_number", "所引记录没有测得该锁等待时长"
        foreign = _foreign_object(value, direct, common, pending)
        if foreign:
            note = POTENTIAL_OBJECT_NOTE if potential else ""
            yield "root_causes", "gate2.unsupported_object", f"{note}所引实测记录没有涉及对象 {foreign}"
    yield from _check_numbers(values, "root_causes", direct, common)


def claim_errors(judgment, ledger, catalog):
    common = " ".join([ledger.env_summary, *map(str, ledger.eval_window.values())])
    adoption = judgment.kb_adoption
    kb_ids = set(adoption.adopted_rule_ids + adoption.matched_ids())
    roots = judgment.confirmed_root_causes()
    potential = judgment.status == "potential"
    pending = pending_reads(ledger) if potential else ()
    used = set()
    for root in roots:
        used.update(root_ids(root))
        yield from _root_claim_errors(root, ledger, common, pending, potential)
    secondary = judgment.secondary_cause
    if secondary and secondary.contribution_pct is not None:
        measured = entries(secondary.evidence_ids + secondary.confirm_check.magnitude_ids, ledger)
        if not any(it.contribution_pct == secondary.contribution_pct for it in measured):
            yield "secondary_cause.contribution_pct", "gate2.unsupported_number", "附加根因的贡献率没有实测依据"
    for act in judgment.actions:
        ids = set(act.evidence_ids)
        for root in roots:
            if root.id == act.root_cause_id:
                ids.update(root_ids(root))
        used.update(ids)
        target = re.sub(r"(?<!已经)(?<!已)(?:应当?|预期|目标是)?(?:降为|降至|回到|归于)\s*0\s*(?:个|条)?",
                        "回到目标", act.verify)
        values = (act.text, act.why, target, act.risk_reason, act.rollback, *act.kb_conditions)
        if act.risk:
            values += tuple(s for key, s in strings(act.risk.to_dict()) if key != "est_duration")
        advice_context = common + " " + _kb_context(kb_ids | {act.kb_ref_id}, ledger, catalog)
        yield from _check_numbers(values, "actions", entries(ids, ledger), advice_context)
    for issue in judgment.health_issues:
        yield from _check_numbers((issue.title, issue.impact, issue.action), "health_issues",
                                  entries(issue.evidence_ids, ledger), common)
    rest = [judgment.data_interpretation, judgment.mechanism_notes,
            re.sub(r"(?:大约|约需|预计|约)\s*\d+(?:\.\d+)?\s*(?:分钟|秒)", "", judgment.followup_prompt)]
    for part in (judgment.db_normal, judgment.inconclusive, *judgment.observations):
        if part:
            rest.extend(text for _, text in strings(part.to_dict()))
    if not roots:
        used.update(ledger.measured_confirmed_ids())
    rows = entries(used, ledger)
    case_ids = kb_ids | {row["id"] for row in ledger.kb_hits.get("precedents", ()) if isinstance(row, Mapping) and row.get("id")}
    case_ids |= set(_KD_CODE.findall(adoption.defect_verdict))       # 归因的已知缺陷(v1.7.3):名称、版本按条目原文核对
    kb_notes = (adoption.precedent_note, adoption.not_adopted_reason, adoption.defect_verdict)
    yield from _check_numbers(kb_notes, "kb_adoption", rows + entries(adoption.rejected_precedent_evidence_ids, ledger),
                              common + " " + _kb_context(case_ids, ledger, catalog))
    if roots:
        for text in rest:
            foreign = _foreign_object(text, rows, "", pending) or _missing_mechanism(text, rows)
            if foreign:
                yield "judgment", "gate2.unsupported_object", f"补充解读超出已确证根因的证据范围：{foreign}"
    yield from _check_numbers(rest, "judgment", rows, common)


def _check_numbers(values, field, rows, context):
    for value in filter(None, values):
        number = ungrounded_number(value, rows, context)
        if number:
            yield field, "gate2.unsupported_number", f"在所引证据中找不到同口径的数字 {number}"
            return
