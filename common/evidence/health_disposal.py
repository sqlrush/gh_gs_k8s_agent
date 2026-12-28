"""健康问题(issues_found)的处置写法(v1.7.0)。

原来巡检异常的处置只收「复查 / 确认」类步骤,健康检查自己给出的处置(「由运维恢复备库」)、确认之后由 DBA 删除复制槽
这类做法都被写作投影摘掉,模型在复制槽、同步备、归档这几类问题上反复被退回。现在下面几种写法可以采用:
  · 健康检查原文的处置步骤:所引发现的摘要里「处置…:」后面的原话(如「由运维恢复备库」);
  · 点名了所引发现里的对象的处置(恢复、拉起、修复、扩容、补做……):对象名(槽名、备库名、归档节点)要出现在所引实测里;
  · 高风险动作(删除、清理、强制、重建、降为 local):除了点名对象,还必须同时写明人工确认的前置条件
    (「确认……后」)和需人工执行(「需人工执行」「由 DBA / 运维」),缺一样就不采用,由证据门明确退回并说缺什么。
每个分句都要是这几种之一(或纯复查 / 确认、或只写「需人工执行」),有一句对不上就不按这条采用,退回原来的规则。
数字要在所引实测里找得到。只用于 issues_found,其余结论状态不经过这里。纯函数,不读写文件。

v1.7.8 放宽(高风险动作的要求不变):
  · 复查类动词补上核查、复核、复验、验证、跟踪、关注、分析、定位、深调、下钻、评估(都是只读动作);
  · 与健康检查处置原话一致的分句(至少 MIN_VERBATIM 个字)先认,不再要求带变更动词(「还需要就保留」);
  · 指代承接:没点名对象的恢复、扩容这类分句,上一分句点名了所引实测里的对象时算同一对象;删除、清理、结束会话这类
    高风险动作仍要本句点名;
  · 前置条件「确认后……」不再要求中间至少两个字,也可以跨一个分号(「先确认……；之后由 DBA ……」);
  · 结束 / 断开 / 终止会话只差「由 DBA」(前置条件齐、没有别的高风险动作)时补上 DBA_CLAUSE(只加限制),记进修正说明;
  · 逐分句取舍(trimmed):只去掉对不上的分句,合格部分照用;对不上的分句里有没被否定的高风险动作时不取舍,照旧整条判。
"""
from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

from ..kb.text import normalize

RULE = "gate3.high_risk_disposal"
_SEGMENT = re.compile(r"处置(?:\[[^\]]*\])?\s*[:：]\s*")
_NEGATED = re.compile(r"(?:不要|不得|禁止|切勿|勿|别|不能|不可|不应|之前不|前不)[^，。；;]{0,6}$")
# 结束会话也是高风险动作(v1.7.0):会话号要是所引实测点名的会话,且只能由 DBA 人工执行
_SESSION_END = (r"结束会话|结束(?:该|此|这个)?(?:会话|进程|后端)|断开(?:该|此|这个)?(?:会话|连接)|"
                r"终止(?:该|此|这个)?(?:会话|进程|后端)|强杀|\bkill\b")
SESSION_END = re.compile(_SESSION_END, re.I)
HIGH_RISK = re.compile(r"删除|删掉|\bdrop\b|清理|清掉|强制|重建|降为\s*local|降成\s*local|" + _SESSION_END, re.I)
_BY_DBA = re.compile(r"由\s*DBA|DBA\s*(?:人工)?执行", re.I)
_ID = re.compile(r"(?<![\d.])\d{4,}(?![\d.])")
_CHANGE = re.compile(r"恢复|拉起|启动|修复|扩容|补做|重做|切换|处理|" + HIGH_RISK.pattern, re.I)
# 「确认……后」:可以紧挨着(「确认后由 DBA ……」),也可以跨一个分号(「先确认……；之后由 DBA ……」)
_PRECONDITION = re.compile(r"(?:确认|核实|核对|查明|确定)(?:[^。；;]{0,80}?[；;])?[^。；;]{0,80}?(?:后|之后|以后|再)")
_MANUAL = re.compile(r"需人工执行|人工执行|人工确认|由\s*(?:DBA|运维)", re.I)
_READ = re.compile(r"确认|核对|核实|复查|查看|观察|检查|查清|排查|查明|核查|复核|复验|验证|跟踪|关注|分析|定位|深调|下钻|评估|"
                   r"查(?=[^，。；]{0,24}(?:为什么|原因|报错|日志|空间|网络))")
_MANUAL_ONLY = re.compile(r"[（(]?\s*(?:该步)?(?:需|由)?\s*(?:人工(?:执行|确认|操作)|DBA\s*人工执行|运维\s*人工执行)\s*[)）]?")
# 句首的「需人工执行：」单独算一段(逐句取舍时不随后面那句一起去掉)
_LEAD = re.compile(r"\s*(?:该步)?(?:需|由)?\s*(?:人工(?:执行|确认|操作)|DBA\s*人工执行|运维\s*人工执行)\s*[:：]\s*")
_CLAUSE = re.compile(r"[，,；;。]")
MIN_VERBATIM = 4                     # 照抄原话至少几个字(「保留」这类两三个字的片段不算)
# 只差「由 DBA」时补的那一句只给这几种结束会话的说法;强杀 / kill 不补
_SESSION_CLOSE = re.compile(r"结束会话|结束(?:该|此|这个)?(?:会话|进程|后端)|断开(?:该|此|这个)?(?:会话|连接)|"
                            r"终止(?:该|此|这个)?(?:会话|进程|后端)")
# 结束会话的动词前紧挨着写了别的执行人(「由运维结束会话」):那是模型明写的分工,不替它改成 DBA,照旧退回
_OTHER_ACTOR = re.compile(r"由\s*(?:运维|应用|业务|开发|研发|用户|客户)[^，。；;]{0,10}$")
DBA_CLAUSE = "（由 DBA 经审批后人工执行）"
DBA_REASON = "结束会话只能由 DBA 人工执行：补上「由 DBA 经审批后人工执行」"
TRIMMED_REASON = "这一分句对不上所引实测，未采用（同一条处置的其余分句照用）"
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_$.-]{2,}", re.ASCII)
_STOP = {"dba", "drop", "local", "sql", "slot", "standby", "active", "false", "true"}
_OBJECT_NOUN = re.compile(r"同步备|备库|备机|复制槽|归档目标端|归档(?:目录|命令|节点)|订阅方|备份软件")


def disposal_steps(rows) -> List[str]:
    """所引发现摘要里健康检查给的处置原话,按分句拆开(记录截断留下的半句不算)。"""
    steps: List[str] = []
    for row in rows:
        text = str(row.summary or "")
        for hit in _SEGMENT.finditer(text):
            for step in re.split(r"[；;。]", text[hit.end():]):
                step = step.strip().rstrip("）)").strip()
                if step and "…" not in step:
                    steps.append(normalize(step))
    return steps


def risky(text: str) -> str:
    """没被否定的高风险动词(「不要手工清理」不算);没有返回空。"""
    for hit in HIGH_RISK.finditer(text or ""):
        if not _NEGATED.search(text[max(0, hit.start() - 8):hit.start()]):
            return hit[0]
    return ""


def _facts(rows) -> str:
    return " ".join([str(row.summary or "") + " " + " ".join(map(str, row.objects)) for row in rows])


def _grounded_object(clause: str, rows) -> bool:
    """分句点名的对象出现在所引实测里:英文名(槽名、备库名、归档节点)整词匹配,或下列中文对象名。"""
    from .grounding import mentions
    facts = _facts(rows)
    words = [w.strip(".-") for w in _WORD.findall(clause) if w.lower() not in _STOP]
    ids = [n for n in _ID.findall(clause) if re.search(r"(?<![\d.])%s(?![\d.])" % n, facts)]   # 会话号、pid
    return bool(ids) or any(mentions(facts, w) for w in words) or any(n in facts for n in _OBJECT_NOUN.findall(clause))


def _verbatim(clause: str, steps: Sequence[str]) -> bool:
    text = normalize(clause).strip(" （）()")
    return bool(text) and any(text in step for step in steps)


def _kind(clause: str, rows, steps, *, wording_first: bool = True) -> str:
    """分句的类别:disposal / read / manual / ""(对不上)。wording_first:与健康检查原话一致的分句先认(v1.7.8)。"""
    bare = clause.strip().rstrip(":：").strip()
    if not bare or _MANUAL_ONLY.fullmatch(bare):
        return "manual"
    if wording_first and len(normalize(bare).strip(" （）()")) >= MIN_VERBATIM and _verbatim(bare, steps):
        return "disposal"
    hits = list(_CHANGE.finditer(clause))
    if hits and all(_NEGATED.search(clause[max(0, h.start() - 8):h.start()]) for h in hits):
        return "read"                    # 「追上之前不要手工清理」这类禁止说明,不是处置
    if hits:
        return "disposal" if _verbatim(clause, steps) or _grounded_object(clause, rows) else ""
    if _READ.search(clause) or _PRECONDITION.search(clause):
        return "read"
    return ""


def _kinds(parts: Sequence[str], rows, steps) -> List[str]:
    """逐句归类,带指代承接(v1.7.8):没点名对象的变更分句(非高风险),上一分句点名了所引实测里的对象、或本身承接着
    这样的对象时,算同一对象。"""
    kinds: List[str] = []
    named = False
    for part in parts:
        kind = _kind(part, rows, steps)
        if kind == "" and named and _CHANGE.search(part) and not risky(part):
            kind = "disposal"
        named = _grounded_object(part, rows) or (named and kind != "")
        kinds.append(kind)
    return kinds


def _mask(text: str) -> str:
    """括号里的逗号换成空格(长度不变),拆分句时不拆括注。"""
    return re.sub(r"[（(][^（）()]*[)）]", lambda m: m[0].replace("，", " ").replace(",", " "), text or "")


def _pieces(text: str) -> List[Tuple[str, str]]:
    """(分句, 紧跟的标点);句首的「需人工执行：」单独一段。"""
    text = text or ""
    raw, start = [], 0
    for hit in _CLAUSE.finditer(_mask(text)):
        raw.append((text[start:hit.start()], hit[0]))
        start = hit.end()
    raw.append((text[start:], ""))
    out: List[Tuple[str, str]] = []
    for clause, mark in raw:
        lead = _LEAD.match(clause)
        if lead and clause[lead.end():].strip():
            out.append((clause[:lead.end()], ""))
            clause = clause[lead.end():]
        if clause.strip():
            out.append((clause, mark))
    return out


def _parts(text: str) -> List[str]:
    return [clause for clause, _mark in _pieces(text)]


def problem(text: str, rows) -> str:
    """不能采用的原因(高风险动作缺前置条件或缺需人工执行);能采用、或不是处置写法时返回空。"""
    verb = risky(text)
    if not verb or not _applies(text, rows):
        return ""
    manual = (("由 DBA 执行（结束会话只能由 DBA 人工执行）", _BY_DBA) if SESSION_END.search(text)
              else ("需人工执行（如「需人工执行」「由 DBA 执行」）", _MANUAL))
    missing = [label for label, pattern in (("人工确认的前置条件（写成「确认……后，再由 DBA / 运维……」）", _PRECONDITION),
                                            manual) if not pattern.search(text)]
    if not missing:
        return ""
    return "「%s」是高风险动作：还要写明%s" % (verb, "，以及".join(missing))


def _applies(text: str, rows) -> bool:
    """处置写法(有处置动词的分句点名了所引实测里的对象,或照抄健康检查原话)。不带指代承接、原话也要带处置动词:
    哪些处置要核对高风险动作的要求,与 v1.7.8 放宽之前一样。"""
    steps = disposal_steps(rows)
    return any(_kind(p, rows, steps, wording_first=False) == "disposal" for p in _parts(text))


def with_dba(text: str, rows) -> str:
    """结束 / 断开 / 终止会话只差「由 DBA」时,在那一分句后补上 DBA_CLAUSE(只加限制,不放松);别的高风险动作、
    缺前置条件、明写了别的执行人、不是处置写法时原样返回。"""
    if not text or _BY_DBA.search(text) or not _PRECONDITION.search(text) or not _applies(text, rows):
        return text
    verbs = [h for h in HIGH_RISK.finditer(text) if not _NEGATED.search(text[max(0, h.start() - 8):h.start()])]
    if not verbs or not all(_SESSION_CLOSE.fullmatch(h[0]) for h in verbs):
        return text
    if any(_OTHER_ACTOR.search(re.split(r"[，,；;。]", _mask(text)[:h.start()])[-1]) for h in verbs):
        return text
    end = next((m.start() for m in _CLAUSE.finditer(_mask(text), verbs[0].end())), len(text.rstrip()))
    return text[:end] + DBA_CLAUSE + text[end:]


def accepted(text: str, rows) -> bool:
    """整段处置能按健康问题的处置写法采用:每个分句都对得上,至少一句是处置或照抄了健康检查的处置原话,
    高风险动作带前置条件与需人工执行,数字出自所引实测。"""
    from .grounding import _SPECULATION, ungrounded_number
    if not text or not rows or _SPECULATION.search(text):
        return False
    from .grounding import _named_facts
    steps, parts = disposal_steps(rows), _parts(text)
    kinds = _kinds(parts, rows, steps)
    original = any(_verbatim(p, steps) for p in parts)          # 照抄了健康检查给的处置原话
    # 只做复查 / 确认、点名了所引发现的指标或对象(「复查LWLOCK_EVENT 耗时占 DB_TIME」):指标名里的「耗时」这类字
    # 原来会被写作投影当成未证实的说法,整条删空(v1.7.0)
    # 「需人工执行」单独一句不算对不上(v1.7.8):原来「复查……。需人工执行」因为多了这一句就不算纯复查
    reviewed = "read" in kinds and all(k in ("read", "manual") for k in kinds) and _names_cited(text, rows)
    if not kinds or "" in kinds or not ("disposal" in kinds or original or reviewed) or problem(text, rows):
        return False
    if _named_facts(text, rows):                                 # 点到所引实测里没有的表 / 会话
        return False
    return not ungrounded_number(text, rows, " ".join(steps))


def _unsupported(clause: str, rows, steps: Sequence[str]) -> bool:
    """分句里有所引实测里没有的数字、表 / 会话,或带推测。"""
    from .grounding import _SPECULATION, _named_facts, ungrounded_number
    return bool(_SPECULATION.search(clause) or _named_facts(clause, rows) or ungrounded_number(clause, rows, " ".join(steps)))


def trimmed(text: str, rows) -> Tuple[str, Tuple[str, ...]]:
    """逐分句取舍(v1.7.8):(去掉对不上的分句后的处置, 去掉的分句)。都对得上原样返回;对不上的分句里有没被否定的
    高风险动作时不取舍(不把它悄悄删掉,照旧整条判);剩下的只有「需人工执行」时返回空。"""
    pieces = _pieces(text)
    steps = disposal_steps(rows)
    kinds = _kinds([clause for clause, _mark in pieces], rows, steps)
    bad = {i for i, (clause, _mark) in enumerate(pieces) if kinds[i] == "" or _unsupported(clause, rows, steps)}
    if not bad or any(risky(pieces[i][0]) for i in bad):
        return text, ()
    dropped = tuple(pieces[i][0].strip() for i in sorted(bad))
    kept = [(clause, mark) for i, (clause, mark) in enumerate(pieces) if i not in bad]
    if all(kinds[i] == "manual" for i in range(len(pieces)) if i not in bad):
        return "", dropped
    body = "".join(clause + mark for clause, mark in kept[:-1]) + kept[-1][0]
    end = pieces[-1][1] if pieces[-1][1] in "。" else ""
    return body.rstrip("，,；; ") + end, dropped


def _names_cited(text: str, rows) -> bool:
    """点名了所引发现的对象(槽名、会话号、等待类……)或指标名。"""
    return _grounded_object(text, rows) or any(str(r.metric or "").strip() and str(r.metric).strip() in text for r in rows)


def first_problem(texts: Sequence[str], rows) -> Optional[str]:
    return next((p for p in (problem(t, rows) for t in texts) if p), None)


def names_evidence(text: str, rows) -> bool:
    """处置点名了所引实测里的对象(槽名、备库名、归档节点……),或照抄了健康检查给的处置原话。"""
    if not text or not rows:
        return False
    steps = disposal_steps(rows)
    return _grounded_object(text, rows) or any(_verbatim(p, steps) for p in _parts(text))


def gate_errors(ledger, judgment):
    """(字段, 规则, 原因):巡检异常的处置里,高风险动作缺人工确认的前置条件或缺需人工执行。只看 issues_found。"""
    from .grounding import entries
    if getattr(judgment, "status", "") != "issues_found":
        return
    for i, issue in enumerate(judgment.health_issues):
        rows = entries(issue.evidence_ids, ledger)
        reason = problem(with_dba(issue.action, rows), rows)     # 只差「由 DBA」的由写作投影补上,不退回
        if reason:
            yield "health_issues[%d].action" % i, RULE, reason
    for i, act in enumerate(judgment.actions):
        reason = problem(act.text, entries(act.evidence_ids, ledger))
        if reason:
            yield "actions[%d].text" % i, RULE, reason


UNADOPTED = "巡检异常的处置没能采用：%s。改写后重交；只做复查就写「复查……」"


def explain(text: str, rows) -> str:
    """巡检异常的处置在写作投影里整条采用不了时,说清缺什么(交给证据门明确退回,不悄悄删成空串)。"""
    text = with_dba(text, rows)
    reason = problem(text, rows)
    if reason:
        return UNADOPTED % reason
    steps, parts = disposal_steps(rows), _parts(text)
    bad = next((p.strip() for p, kind in zip(parts, _kinds(parts, rows, steps)) if kind == ""), "")
    if bad:
        return UNADOPTED % ("「%s」既不是复查 / 确认，也没有点名所引实测里的对象（会话号、槽名、备库名、归档节点等），"
                            "也不是健康检查给的处置原话" % bad[:40])
    return UNADOPTED % "处置里的数字或对象在所引实测里找不到"
