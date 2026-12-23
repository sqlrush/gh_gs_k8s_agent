"""按本次实测补查知识库(v1.7.3 rc5,diagnose.py record 记完实测后调)。

首诊检索只有用户原话与首诊特征(主等待类、阻塞链、根会话状态),决定性的读数常常是后面 record 才取到的:
连接按应用归并出一大批 autonomoustransaction、内存上下文是 SPI Proc、执行计划的过滤条件里调了自定义函数……
这些现象词(triage/phenomena)不在原话里,对应的本地先例就排不上来。record 追加的条目里出现了之前台账没有的现象词时,
带上原话与全部现象词再查一次;补查排在前 REQUERY_RANK 名、台账里还没有、本身讲的就是这个现象(标题或区分证据开头)
的先例,最多并入 MAX_NEW_PRECEDENTS 条,标上 via(由哪些现象词补查到),写判断时与首诊命中的先例同样对待
(采用,或逐条说明区别)。同一回调还给出新现象的下一步(phenomena.next_step_lines)。
纯函数 + 一次本地检索;检索出错只记一句说明,台账照旧(不影响 record 本身)。
"""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable, Optional, Sequence

from . import phenomena

REQUERY_RANK = 2
MAX_NEW_PRECEDENTS = 2
VIA_KEY = "via"
VIA_PREFIX = "实测补查:"


def _about(precedent, terms) -> bool:
    """先例本身讲的是这些现象之一:标题或区分证据开头那段(不是「- 与……区分」的对照项)里出现了现象的标志。"""
    dist = str(precedent.get("distinguishing_evidence") or "")
    lead = next((line for line in dist.splitlines() if line.strip() and not line.lstrip().startswith(("-", "*"))), "")
    return phenomena.about("%s\n%s" % (precedent.get("title") or "", lead), terms)


def _env_context(ledger):
    from ..kb import env_weight as kbenv

    env = re.split("[，（]", str(ledger.env_summary or "").rsplit("｜", 1)[-1], maxsplit=1)[0].strip()
    parts = env.split()
    return kbenv.EnvQueryContext(product=parts[0] if parts else "", version=parts[-1] if len(parts) > 1 else "")


def _search(text, ledger, kb_dir):
    from ..kb import query as kbquery
    from . import kb_terms as tkb

    result = kbquery.search_with_env(text, _env_context(ledger), kb_dir=kb_dir, purpose="triage", free_text=True)
    return tkb.hits_from_result(result, kb_dir).get("precedents", [])


def requery(ledger, added: Sequence, *, kb_dir, search: Optional[Callable] = None):
    """record 追加 added 之后补查。返回 (新台账, 并入的先例 dict 元组);没有新现象词、没有新先例时原样返回。"""
    if kb_dir is None or not added:
        return ledger, ()
    fresh = phenomena.fresh_terms(ledger, added)
    if not fresh:
        return ledger, ()
    terms = phenomena.evidence_terms(ledger.items)
    text = " ".join(w for w in (str(ledger.query_text or "").strip(), *terms) if w)
    hits = (search or _search)(text, ledger, kb_dir)
    current = list((ledger.kb_hits or {}).get("precedents") or ())
    known = {str(p.get("id")) for p in current if isinstance(p, dict)}
    new = [dict(p, **{VIA_KEY: VIA_PREFIX + "、".join(fresh)}) for p in hits[:REQUERY_RANK]
           if isinstance(p, dict) and p.get("id") and str(p["id"]) not in known and _about(p, fresh)][:MAX_NEW_PRECEDENTS]
    if not new:
        return ledger, ()
    return replace(ledger, kb_hits={**(ledger.kb_hits or {}), "precedents": current + new}), tuple(new)


REQUERY_NOTE = ("按这次的实测补查了知识库（现象：%s），新增可对照的先例：%s。写判断前用 kb.py show <先例编号> "
                "看它的区分证据，与首诊命中的先例一样：采用，或逐条写明区别并引用实测编号。")


def requery_lines(found: Sequence[dict]) -> list:
    if not found:
        return []
    via = str(found[0].get(VIA_KEY) or "")[len(VIA_PREFIX):]
    names = "；".join("%s（%s）" % (p["id"], p.get("title") or "") for p in found)
    return [REQUERY_NOTE % (via, names)]


# 计划条件里调了自定义函数时,下一步之后另起一行给照抄即可执行的 record 命令取函数(v1.7.3 rc8,写法同首诊的参数补取提示
# nextrec.guc_lines):只有文字说明时模型会去读技能说明、没取就提交了。函数名取自台账条目(计划条件行原文),认不出不给
PROC_SKILL = "gaussdb-procinfo"
PROC_HINT = "照抄执行下面这条，把函数的声明与函数体记进台账："


def proc_command_lines(terms: Sequence[str], items: Sequence, *, entry: str, ledger_path: str,
                       session_handle: str = "", available: Sequence[str] = ()) -> list:
    """新出现「过滤条件调用自定义函数」、函数名认得出、record 能用 procinfo 时:提示一行 + 每个函数一条命令。"""
    if phenomena.UDF_TERM not in terms or PROC_SKILL not in available or not entry:
        return []
    from . import nextrec

    text = "\n".join(str(getattr(it, "summary", "") or "") for it in items)
    names = phenomena.condition_functions(text)
    commands = [nextrec.command(nextrec.Suggestion((PROC_SKILL, name), "函数的声明与函数体"), entry, ledger_path,
                                session_handle) for name in names]
    return [PROC_HINT] + commands if commands else []


def record_hook(kb_dir, *, entry: str = "", ledger_path: str = "", session_handle: str = "",
                available: Optional[Callable[[], Sequence[str]]] = None):
    """diagnose.py record 用的补充回调(skillrec.cli 的 enrich):新现象的下一步总给(给了 entry 时附可照抄的命令);
    参数变化的区间没缩成时给接着缩的命令(nextrec.narrow_lines);知识库目录在时再补查。available:record 能用的技能
    (用到时才取)。"""
    usable = kb_dir is not None and kb_dir.is_dir()

    def enrich(ledger, added):
        from . import nextrec

        fresh = phenomena.fresh_terms(ledger, added)
        steps = phenomena.next_step_lines(fresh, ledger.items)
        if steps and entry:
            steps = steps + proc_command_lines(fresh, ledger.items, entry=entry, ledger_path=ledger_path,
                                               session_handle=session_handle,
                                               available=available() if available else ())
        if entry and available and any(nextrec.record_source(it) == "record:gaussdb-topsql" for it in added):
            steps += nextrec.call_lines(added, ledger.items, entry, session_handle, ledger_path, available())
        if entry and nextrec.narrow_pairs(added):      # 参数变化的区间没缩成(v1.7.3 rc10):给接着缩的命令
            steps = steps + nextrec.narrow_lines(added, entry, session_handle, ledger_path,
                                                 available() if available else ())
        if any(nextrec.record_source(it) == "record:gaussdb-whitelist" for it in added):
            from ..evidence import row_guidance
            steps += list(row_guidance.guidance(added))
        if not usable:
            return ledger, steps
        updated, found = requery(ledger, added, kb_dir=kb_dir)
        return updated, requery_lines(found) + steps
    return enrich
