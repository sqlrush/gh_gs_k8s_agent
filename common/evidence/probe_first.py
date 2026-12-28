"""能查先查(v1.7.7 P2):交判断时「还差什么」里点到的数据,本问题检索已命中可执行的只读条目或技能、额度还有、
剩余时间够再取一轮时,先退回补查,给出照抄就能执行的命令。

**为什么。** 1.7.6 常有「可查未查」:检索已命中能查索引定义的条目却写「索引定义无法确认」,
有 proctune 入口却没用,缺口写「GUC 参数变化未核实」而 gaussdb-changes 一条命令就能取。
**认什么。** 只认这几类,都只读:
  · 本问题检索(search 带 --ledger 时 attach_found 记进台账 wl_found)命中的可执行条目 / 技能入口:缺口里写了条目号;
    或缺口与这次检索的「要什么」原文里都写着同一个英文标识(表名、列名这类,_identifiers);或条目名的词与缺口的
    词根相交(symptoms.roots_of,与检索同一套词根)。同一次检索的命中共用一句「要什么」,只共有「事务 / 应用 / 连接」
    这类译出来的泛词根时不算(v1.7.7:原先会带出不相干的 vacuum、lockwait);
    部分覆盖的条目缺的列正是缺口点名的,不提;
  · 缺口点到参数变化 / 变更,而台账里还没有 gaussdb-changes 的读数;
  · 缺口点到多个时点 / 再采 / 净增长,而本轮已执行过白名单条目:同一条目带 --fresh 重采一次。
已执行过的条目、已记过的技能不再提;白名单执行额度用完时不提白名单条目。
**不认什么(v1.7.7)。** 应用侧材料(代码位置、调用链、应用 / 异常日志)库里没有,这类缺口不提条目与技能;
缺口写明已提交白名单申请(或点了本台账里的申请编号)的,在等申请,整句不提。同一缺口的几条命令列在一处。
**怎么用。** hold:剩余时间不少于 HOLD_MIN_S(一个回合的 P75)、本台账还没拦过时拦一次(退出码 3,不出素材、
不计修正次数);annotate:时间不够或已拦过时,缺口文字里写「可用 … 补查」,「无法确认」改成「还没确认」。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

HOLD_MIN_S = 36.0            # 一个回合的 P75(1.7.6 两轮实测)
FOUND_MAX = 12               # 台账里最多记这么多条检索命中
MAX_PROBES = 3
RUNNABLE = ("direct", "superset", "partial", "use_skill")
DIAG = 'python3 "$GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py" record --session %s --ledger %s -- '
CHANGES = re.compile(r"参数(?:的)?(?:变化|变更|修改)|GUC|DDL|变更(?:记录|历史)|改过参数")
RESAMPLE = re.compile(r"多个时点|多时刻|再采|复采|重采|连续采样|净增|增长趋势|变化趋势|随时间")
_ENTRY_REF = re.compile(r"#(\d{1,6})")
APP_SIDE = re.compile(r"应用(?:侧|端|程序|代码|日志|层)|(?:业务|源)代码|代码(?:位置|路径|逻辑|片段)|源码|调用链|调用栈|堆栈|"
                      r"(?:业务|应用|异常|事务边界)日志")
PROPOSED = re.compile(r"已(?:经)?(?:提交|提出|发起|递交)[^，。；;]{0,12}申请|已(?:经)?申请|申请[^，。；;]{0,24}已(?:经)?(?:提交|发起|递交)")
_PROPOSAL_ID = re.compile(r"P-\d{8}-[0-9a-f]{6}")
_MISSING_COLS = re.compile(r"缺 列 ([^）)；;]+)")
_PARAMS = re.compile(r"参数 ([^；;，]+)")
HOLD_TITLE = "【能查先查】判断里「还差什么」点到的数据，本问题已有可执行的只读取数入口，剩余时间还够再取一轮："
HOLD_RULE = ("先照抄执行上面的命令把读数记进台账（都是只读取数，不执行任何写操作），再按新读数重交判断；"
             "确实不需要，就原样重交一次 render，不会再拦。这一步不出写作素材，也不占证据门的修正次数。")
ANNOTATE = "（可用 %s 补查）"
# 缺口点名执行计划或索引定义时,技能补查只推荐取得到这两样的技能(v1.7.7:
# 体检 gaussdb-health 取不到 index_def 和执行计划,却被写成「可用 gaussdb-health 补查」)。白名单条目按条目自己的「要什么」匹配
PLAN_GAP = re.compile(r"index_?def|索引(?:的)?(?:完整)?定义|(?:执行|查询)计划|(?<![a-z])(?:explain|plan)(?![a-z])", re.I)
PLAN_SKILLS = frozenset({"gaussdb-sqltune", "gaussdb-explain", "gaussdb-proctune"})


@dataclass(frozen=True)
class Probe:
    label: str          # 写进缺口的称呼:「#110」「gaussdb-changes」
    command: str        # 照抄就能执行的命令
    gap: str            # 点到它的缺口原文(一句)


def found_rows(candidates: Sequence[Any], need: str) -> List[dict]:
    """检索候选 → 台账要记的命中(只记能执行的)。candidates 是 Candidate.to_dict() 的结果。"""
    rows = []
    for c in candidates or ():
        if not isinstance(c, dict) or c.get("verdict") not in RUNNABLE or not str(c.get("id") or "").strip():
            continue
        rows.append({"id": str(c["id"]), "name": str(c.get("name") or ""), "verdict": str(c["verdict"]),
                     "owner_skill": str(c.get("owner_skill") or ""), "how": str(c.get("how") or "")[:300],
                     "need": str(need or "")[:200]})
    return rows


def merged(existing: Iterable[dict], found: Iterable[dict]) -> Tuple[dict, ...]:
    seen, out = set(), []
    for row in [*existing, *found]:
        key = str(row.get("id") or "")
        if key and key not in seen:
            seen.add(key)
            out.append(dict(row))
    return tuple(out[:FOUND_MAX])


def attach_found(ledger_path: str, candidates: Sequence[Any], need: str) -> int:
    """search 带 --ledger 时调用:命中的可执行条目记进台账。台账读写失败抛错(调用方记日志,检索照常返回)。"""
    rows = found_rows(candidates, need)
    if not rows:
        return 0
    from .ledger import load_ledger, update_ledger
    original = load_ledger(ledger_path)
    update_ledger(ledger_path, original, lambda cur: replace(cur, wl_found=merged(cur.wl_found, rows)))
    return len(rows)


def gap_texts(judgment: Any) -> List[str]:
    """判断里写缺口的句子:潜在根因的 missing、缺证的 missing_evidence 与 next_step。"""
    texts = [str(rc.missing or "") for rc in judgment.confirmed_root_causes()] if judgment.status == "potential" else []
    inc = judgment.inconclusive
    if judgment.status == "inconclusive" and inc is not None:
        texts += [inc.missing_evidence, inc.next_step]
    return [s.strip() for t in texts for s in re.split(r"[。；;\n]", t or "") if s.strip()]


def _executed(ledger: Any) -> Tuple[set, set]:
    """(执行过的白名单条目号, 记过读数的技能)。"""
    entries, skills = set(), set()
    for it in ledger.items:
        m = re.search(r"白名单条目 #(\d+)", "%s %s" % (it.category, it.summary))
        if m:
            entries.add(m[1])
        if it.source.startswith("record:"):
            skills.add(it.source[len("record:"):].split(" ", 1)[0])
    return entries, skills


def _roots(text: str) -> set:
    from ..wl import symptoms
    return set(symptoms.roots_of(text))


def _identifiers(text: str) -> set:
    """原文里写着的英文标识(表名、列名、对象名)与按下划线拆开的部分,去掉词尾后比。术语表译出的词根、
    常见英文词(EN_TERMS 里的 connection、transaction 这类)、SQL 关键字不算。"""
    from ..wl import symptoms
    from ..wl.sqlwords import KEYWORDS
    from ..wl.terms import EN_TERMS, STOP
    out = set()
    for word in symptoms._EN_WORD.findall((text or "").lower()):
        if "_" not in word and (word in STOP or word in EN_TERMS or word in KEYWORDS):
            continue
        parts = [word] + (word.split("_") if "_" in word else [])
        out |= {symptoms._stem(p) for p in parts if len(p) >= 3 and p not in STOP}
    return out


def _lacks_named_column(row: dict, gap: str) -> bool:
    """部分覆盖的条目缺的列(how 里「缺 列 …」)正是缺口点名的。"""
    got = _MISSING_COLS.search(row.get("how") or "") if row.get("verdict") == "partial" else None
    cols = [c.strip().lower() for c in re.split(r"[、,，\s]+", got[1])] if got else []
    low = gap.lower()
    return any(len(c) >= 3 and re.search(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(c), low) for c in cols)


def awaits_proposal(gap: str, ledger: Any) -> bool:
    """缺口写明已提交白名单申请,或点了本台账里的申请编号。"""
    ids = {str(p.get("proposal_id") or "") for p in getattr(ledger, "wl_proposals", ()) or ()}
    return bool(PROPOSED.search(gap)) or any(pid in ids for pid in _PROPOSAL_ID.findall(gap))


def _matches(row: dict, gap: str) -> bool:
    if row["id"] in _ENTRY_REF.findall(gap):
        return True
    if APP_SIDE.search(gap) or _lacks_named_column(row, gap):
        return False
    from ..wl import symptoms
    words = symptoms._words(row["name"].split(".")[-1].lower())
    return bool(_identifiers(gap) & _identifiers(row["need"])) or any(
        symptoms._hit_word(words, r) for r in _roots(gap) if "_" not in r)


def _recordable(skill: str) -> bool:
    from .. import skillrecord
    return skill in skillrecord.supported()


def _entry_probe(row: dict, prefix: str, gap: str) -> Optional[Probe]:
    """命中条目 → 补查命令:先用技能的条目,技能能记进台账时用技能;否则条目本身能 run 时执行条目;都不行不提。"""
    skill = row.get("owner_skill") or ""
    if row["verdict"] == "use_skill" and skill and _recordable(skill):
        return Probe(skill, prefix + "%s <参数…>" % skill, gap)
    if row["verdict"] == "use_skill" and "run --id %s" % row["id"] not in row["how"]:
        return None
    params = "".join(re.findall(r" --param \S+", row["how"]))
    return Probe("#" + row["id"], prefix + "gaussdb-whitelist run --id %s%s" % (row["id"], params.rstrip("）)")), gap)


def _cannot_cover(probe: Probe, gap: str) -> bool:
    """技能补查取不到缺口点名的执行计划 / 索引定义(白名单条目不在此列)。"""
    return not probe.label.startswith("#") and probe.label not in PLAN_SKILLS and bool(PLAN_GAP.search(gap))


def _resample(ledger: Any, prefix: str, gap: str) -> Optional[Probe]:
    for it in reversed(ledger.items):
        m = re.search(r"白名单条目 #(\d+)", "%s %s" % (it.category, it.summary))
        if m and it.metric == "取数概况":
            got = _PARAMS.search(it.summary)
            params = "".join(" --param " + p.strip() for p in got[1].split("，") if "=" in p) if got else ""
            return Probe("#%s --fresh" % m[1], prefix + "gaussdb-whitelist run --id %s%s --fresh" % (m[1], params), gap)
    return None


def probes(ledger: Any, judgment: Any, *, runs_left: int, handle: str = "<句柄>", ledger_ref: str = "<台账>") -> List[Probe]:
    """缺口点到、还能执行的只读取数入口(最多 MAX_PROBES 条,按缺口先后)。"""
    prefix = DIAG % (handle or "<句柄>", ledger_ref or "<台账>")
    entries, skills = _executed(ledger)
    out: List[Probe] = []
    for gap in gap_texts(judgment):
        if awaits_proposal(gap, ledger):
            continue
        for row in ledger.wl_found:
            if row["id"] in entries or row.get("owner_skill") in skills or not _matches(row, gap):
                continue
            probe = _entry_probe(row, prefix, gap)
            if probe is None or (probe.label.startswith("#") and runs_left <= 0) or _cannot_cover(probe, gap):
                continue
            out.append(probe)
        if CHANGES.search(gap) and "gaussdb-changes" not in skills:
            out.append(Probe("gaussdb-changes", prefix + "gaussdb-changes", gap))
        if RESAMPLE.search(gap) and entries and runs_left > 0:
            out += [p for p in [_resample(ledger, prefix, gap)] if p]
    unique = {p.label: p for p in reversed(out)}
    return [p for p in out if unique.get(p.label) is p][:MAX_PROBES]


def _runs_left(ledger_ref: str, handle: str) -> int:
    from ..wl import budget
    from ..wl import settings as wl_settings
    try:
        return budget.load(handle, ledger_ref, wl_settings.load().budget).remaining("run") if handle else 1
    except (OSError, ValueError) as exc:
        logger.warning("读白名单执行次数失败,按还有额度算: %s", exc)
        return 1


def _handle() -> str:
    from .. import session as sess
    from ..config import ConfigError
    try:
        return sess.selected() or ""
    except ConfigError:
        return ""


def hold(ledger_ref: str, ledger: Any, judgment: Any, seconds_left: float, handle: Optional[str] = None) -> str:
    """要拦时记下「已提醒」并返回说明;不拦返回空串。记不进台账时不拦(否则每次重交都会被拦)。"""
    if ledger.probe_held or seconds_left < HOLD_MIN_S or judgment.status not in ("potential", "inconclusive"):
        return ""
    who = _handle() if handle is None else handle
    found = probes(ledger, judgment, runs_left=_runs_left(ledger_ref, who), handle=who, ledger_ref=ledger_ref)
    if not found:
        return ""
    from .ledger import update_ledger
    try:
        update_ledger(ledger_ref, ledger, lambda cur: replace(cur, probe_held=True))
    except (OSError, ValueError) as exc:
        logger.warning("记「已提醒补查」失败,本次不拦: %s", exc)
        return ""
    lines = [HOLD_TITLE]
    for gap, group in _by_gap(found):
        lines.append("- 缺口「%s」：" % gap[:60])
        for p in group:
            lines += ["  ```bash", "  " + p.command, "  ```"]
    return "\n".join([*lines, HOLD_RULE]) + "\n"


def _by_gap(found: Sequence[Probe]) -> List[Tuple[str, List[Probe]]]:
    """按缺口归组(保持先后):同一缺口的几条命令列在一处。"""
    groups: dict = {}
    for p in found:
        groups.setdefault(p.gap, []).append(p)
    return list(groups.items())


def _annotated_text(text: str, found: Sequence[Probe]) -> str:
    out = text
    for gap, group in _by_gap(found):
        note = ANNOTATE % "、".join(p.label for p in group)
        if gap in out and note not in out:
            out = out.replace(gap, gap.replace("无法确认", "还没确认") + note, 1)
    return out


def annotate(judgment: Any, ledger: Any, ledger_ref: str = "", handle: Optional[str] = None) -> Any:
    """缺口里写「可用 … 补查」(时间不够补查、或已拦过一次仍没查时)。没有可补的原样返回(同一对象)。"""
    if judgment.status not in ("potential", "inconclusive") or not ledger.wl_found and not gap_texts(judgment):
        return judgment
    who = _handle() if handle is None else handle
    found = probes(ledger, judgment, runs_left=_runs_left(ledger_ref, who), handle=who, ledger_ref=ledger_ref)
    if not found:
        return judgment
    roots = tuple(replace(rc, missing=_annotated_text(rc.missing, found)) for rc in judgment.root_causes)
    inc = judgment.inconclusive
    if inc is not None:
        inc = replace(inc, missing_evidence=_annotated_text(inc.missing_evidence, found),
                      next_step=_annotated_text(inc.next_step, found))
    if roots == judgment.root_causes and inc == judgment.inconclusive:
        return judgment
    return replace(judgment, root_causes=roots, inconclusive=inc)
