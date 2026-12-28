"""白名单申请(三级取数)记进诊断台账的「待补证据」一节(v1.7.1)。

**为什么要有。** 白名单里没有能用的条目时,模型用 gaussdb-whitelist propose 提交一条只读 SQL 申请。申请本身不是实测,
不进证据条目(E1..En),但它说明了「这一问还缺哪项数据、拿到后怎么判断」—— 与潜在根因的 missing 是同一类信息,
所以记在台账的待补证据节(`wl_proposals`,类型 whitelist_proposal),用于三件事:

1. 证据门核对:判断里出现申请编号(P-YYYYMMDD-xxxxxx)时,编号必须在本问题台账里(防止绕过 propose 的检查直接编);
2. 写作素材:申请区块(propose 生成的 answer_block)原样附在素材末尾,最终回答照抄 —— 写作请求只带素材,
   不带本轮工具输出,不放进素材的话申请到不了用户那里;
3. 截止兜底:到截止线仍缺证时,降级文本里也带上申请编号与 SQL(区块按部署开关生成,开关为只进台账时只有编号与用途)。

attach 由 wl-core 的 propose 在给了 --ledger 时调用;写不进去抛错,由调用方如实报,不吞。

**不予执行的现成条目(v1.7.2)。** 检索结果里有覆盖所需数据、但不予执行的条目时(正文未知、属于禁止的类别等),
回答要如实写明「有这条条目、为什么不能执行」—— 光写「取不到」会让用户以为白名单里没有。检索输出到不了写作,
所以 search 带 --ledger 时由 wl-core 调 attach_blocked 记进台账(`wl_blocked`),写作素材单列一节、降级兜底也带上。
只按名称看可能覆盖的(正文未知、未核实,basis=by_name)与已核实能取到的分开写,不说成能取到(v1.7.2 rc7)。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Set, Tuple

KIND = "whitelist_proposal"
ID_PATTERN = r"P-\d{8}-[0-9a-f]{6}"
ID_RE = re.compile(r"(?<![A-Za-z0-9_-])" + ID_PATTERN + r"(?![A-Za-z0-9_-])")
BLOCK_TITLE = "建议加入白名单的 SQL"
HEADING_RE = re.compile(r"建议加入白名单的\s*SQL\s*[（(]\s*申请编号\s*(" + ID_PATTERN + r")\s*[）)]")
MAX_PER_LEDGER = 8            # 预算默认每问 2 条;留余量给开关调大,超出不再追加
MAX_TEXT = 20000              # 单个字段上限(SQL 上限 4000,登记语句与区块更长)
_TEXT_FIELDS = ("status", "script_name", "sql", "purpose", "gap", "decides", "impact", "exec_db", "dml",
                "answer_block", "ledger_file")
MATERIAL_TITLE = "### 本轮提交的白名单申请（在正文末尾原样附上，不改编号、SQL 与登记语句）"
MATERIAL_RULE = "正文末尾原样附上素材里的「建议加入白名单的 SQL」区块；正文里说明哪一点因为缺这项数据还不能确定。"
# 申请 SQL 里的时间范围、判读规则里的时刻是申请时估的,正文另行复述容易和实测时刻对不上(v1.7.2 rc7 复盘)
CITE_RULE = "正文里提到申请时只写申请编号和要取什么，不复述申请 SQL 的时间范围和判读规则里的时刻，这些以区块原文为准。"
FALLBACK_NOTE = "以下数据目前取不到，已提交白名单申请，导入后再问同一问题即可补上。"     # v1.7.8:不写「按规定」
NOT_RUNNABLE = "not_runnable"         # 检索候选的结论:不予执行(common/wl/match.py)
MAX_BLOCKED = 6
BLOCKED_TITLE = "### 白名单里能取到所需数据、但不予执行的现成条目（正文如实说明）"
BY_NAME = "by_name"                   # 台账条目的 basis:按名称看可能覆盖(正文未知、未核实);缺省为已核实能取到
BY_NAME_TITLE = "### 白名单里按名称看可能取得到所需数据（正文未知、未核实）、不予执行的现成条目（正文如实说明，不写成能取到）"
BLOCKED_RULE = ("正文如实写明白名单里有素材所列的现成条目（编号、名称）、因为什么不予执行：列在「能取到所需数据」一节的，"
                "写明它能取到这项数据；列在「按名称看可能取得到」一节的，只写按名称看可能取得到、正文未知未核实，不写成能取到。"
                "本轮已提交申请的，接着说明已提交申请。不要只写「取不到」或「白名单里没有」。")
BLOCKED_FALLBACK = "白名单里有能取到这项数据的现成条目，但不予执行："
BY_NAME_FALLBACK = "白名单里有按名称看可能取得到这项数据的现成条目（正文未知、未核实），不予执行："
# 预检没通过的申请(v1.7.2 rc7):区块照原样附上,正文要如实交代,不能写成「导入后就能判断」
PRECHECK_FAILED = "failed"
PRECHECK_FAILED_RULE = ("申请 %s 的预检没通过（%s）：正文如实说明这条 SQL 预检没过、要按报错改好后重新申请，"
                        "不要写成导入后就能判断。")
PRECHECK_DETAIL_MAX = 120
COLUMN_NOTE_KEYS = ("unchecked_columns", "declared_columns")    # 与 common/wl/propose.column_note 记下的列一致


def _clip(value: Any) -> str:
    text = "" if value is None else str(value)
    return text[:MAX_TEXT]


def entry_of(proposal: Mapping[str, Any], now: float = 0.0) -> Dict[str, Any]:
    """propose 的 JSON 输出 → 台账待补证据节的一条(新字典)。编号或 SQL 不合格时抛 ValueError。"""
    if not isinstance(proposal, Mapping):
        raise ValueError("申请必须是 propose 输出的 JSON 对象")
    pid = str(proposal.get("proposal_id") or "").strip()
    if not re.fullmatch(ID_PATTERN, pid):
        raise ValueError("申请编号格式不对(应为 P-YYYYMMDD-六位十六进制):%r" % pid[:40])
    if not str(proposal.get("sql") or "").strip():
        raise ValueError("申请 %s 没有 SQL" % pid)
    entry: Dict[str, Any] = {"type": KIND, "proposal_id": pid}
    entry.update({k: _clip(proposal.get(k)) for k in _TEXT_FIELDS})
    entry["missing"] = entry["gap"]                 # 与潜在根因的 missing 同义:还差哪项数据
    entry["params"] = [dict(p) for p in proposal.get("params") or () if isinstance(p, Mapping)]
    pre = proposal.get("precheck")
    entry["precheck"] = dict(pre) if isinstance(pre, Mapping) else {}
    for key in COLUMN_NOTE_KEYS:                    # v1.7.2 rc7:预检没做成时字典里找不到的列 / 提交方声明的列
        names = [_clip(c)[:64] for c in entry["precheck"].get(key) or () if _clip(c)]
        if names:
            entry[key] = names
    entry["attached_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now or time.time()))
    return entry


def merged(existing: Sequence[Mapping[str, Any]], entry: Mapping[str, Any]) -> Tuple[Dict[str, Any], ...]:
    """按编号去重追加(同一编号再申请一次以新的为准),超过上限时不再追加新编号。"""
    kept = [dict(p) for p in existing if p.get("proposal_id") != entry["proposal_id"]]
    if len(kept) >= MAX_PER_LEDGER:
        raise ValueError("本问题台账里的白名单申请已达 %d 条上限,不再追加" % MAX_PER_LEDGER)
    return tuple(kept + [dict(entry)])


def attach(ledger_path: str, proposal: Mapping[str, Any]) -> None:
    """把一条申请写进台账的待补证据节(串行读改写,与 record / render 同一把锁)。失败抛错,不吞。"""
    from .ledger import load_ledger, update_ledger
    entry = entry_of(proposal)
    path = str(ledger_path or "").strip()
    if not path:
        raise ValueError("没有给台账路径")
    original = load_ledger(path)
    update_ledger(path, original, lambda cur: replace(cur, wl_proposals=merged(cur.wl_proposals, entry)))


def ids_in(ledger_path: str) -> Set[str]:
    """台账里已登记的申请编号。台账读不到抛错(调用方据此判断「编号不在台账」还是「台账坏了」)。"""
    from .ledger import load_ledger
    return ids_of(load_ledger(str(ledger_path)))


def ids_of(ledger: Any) -> Set[str]:
    return {str(p.get("proposal_id")) for p in getattr(ledger, "wl_proposals", ()) or () if p.get("proposal_id")}


def pending_ids(ledger: Any) -> Tuple[str, ...]:
    """只认本轮台账中已校验的新申请或复用编号，不接受正文里自报的编号。"""
    pending = []
    for row in getattr(ledger, "wl_proposals", ()) or ():
        if not isinstance(row, Mapping) or row.get("status") not in ("new", "duplicate"):
            continue
        pid = str(row.get("proposal_id") or "")
        if ID_RE.fullmatch(pid):
            pending.append(pid)
    return tuple(dict.fromkeys(pending))


def mentioned_ids(text: str) -> List[str]:
    """文字里出现的申请编号(去重、保持顺序)。"""
    return list(dict.fromkeys(ID_RE.findall(str(text or ""))))


def heading_ids(text: str) -> List[str]:
    """「建议加入白名单的 SQL（申请编号 P-…）」标题里的编号(去重、保持顺序)。"""
    return list(dict.fromkeys(HEADING_RE.findall(str(text or ""))))


def gate_errors(ledger: Any, judgment: Any) -> List[Tuple[str, str, str]]:
    """证据门:判断里提到的申请编号必须在本问题台账里。返回 (field, rule, message) 列表。"""
    try:
        text = json.dumps(judgment.to_dict(), ensure_ascii=False)
    except (AttributeError, TypeError, ValueError):
        return []
    known = ids_of(ledger)
    unknown = [pid for pid in mentioned_ids(text) if pid not in known]
    return [("judgment", "gate5.fake_wl_proposal",
             "申请编号 %s 不在本问题台账里:白名单申请必须用 gaussdb-whitelist propose 提交(带 --ledger 本轮台账),"
             "不能直接在判断或回答里写" % pid) for pid in unknown]


def _compact_block(entry: Mapping[str, Any]) -> str:
    lines = ["### %s（申请编号 %s）" % (BLOCK_TITLE, entry.get("proposal_id")), ""]
    if entry.get("purpose"):
        lines.append("- 用途：%s" % entry["purpose"])
    if entry.get("gap"):
        lines.append("- 现在缺什么：%s" % entry["gap"])
    return "\n".join(lines)


def answer_blocks(ledger: Any) -> List[str]:
    """台账里每条申请的回答区块:propose 按部署开关生成的 answer_block;缺了就只写编号与用途。"""
    out = []
    for entry in getattr(ledger, "wl_proposals", ()) or ():
        block = str(entry.get("answer_block") or "").strip()
        out.append(block if heading_ids(block) == [entry.get("proposal_id")] else _compact_block(entry))
    return out


def material_section(ledger: Any) -> str:
    """写作素材末尾的申请区块一节;台账里没有申请时为空串(素材与 1.7.0 逐字一致)。"""
    blocks = answer_blocks(ledger)
    return "\n\n".join([MATERIAL_TITLE, *blocks]) if blocks else ""


def precheck_rules(ledger: Any) -> List[str]:
    """写作要求里追加的几句:台账里预检没通过的申请各一句;都通过或没有申请时为空列表(素材与 rc6 逐字一致)。"""
    out = []
    for entry in getattr(ledger, "wl_proposals", ()) or ():
        pre = entry.get("precheck") if isinstance(entry.get("precheck"), Mapping) else {}
        if pre.get("status") == PRECHECK_FAILED:
            detail = " ".join(str(pre.get("detail") or "").split())[:PRECHECK_DETAIL_MAX] or "原因未写明"
            out.append(PRECHECK_FAILED_RULE % (entry.get("proposal_id"), detail))
    return out


def fallback_lines(ledger: Any) -> List[str]:
    """截止兜底(降级文本)末尾追加的几行:不予执行的现成条目(有的话)、申请区块(有的话);都没有时为空列表。"""
    blocked = blocked_sentence(ledger)
    head = ["", blocked] if blocked else []
    blocks = answer_blocks(ledger)
    if not blocks:
        return head
    out: List[str] = head + ["", FALLBACK_NOTE]
    for block in blocks:
        out.extend(["", block])
    return out


def blocked_of(candidates: Iterable[Any]) -> List[Dict[str, str]]:
    """检索候选 → 覆盖所需数据、但不予执行的条目 [{id, name, reason}](按编号去重,保持顺序)。
    v1.7.2 rc7:正文未知、按名称看可能覆盖的(may_cover,见 common/wl/match.mark_possible)同样记,另带 basis=by_name,
    素材、兜底分开写成「按名称看可能取得到(正文未知、未核实)」,不和已核实能取到的混在一起。"""
    out: Dict[str, Dict[str, str]] = {}
    for c in candidates or ():
        if (not isinstance(c, Mapping) or c.get("verdict") != NOT_RUNNABLE
                or not (c.get("covered") or c.get("may_cover"))):
            continue
        eid = str(c.get("id") or "").strip()
        if eid and eid not in out:
            item = {"id": eid, "name": _clip(c.get("name"))[:200], "reason": _clip(c.get("reason"))[:400]}
            out[eid] = item if c.get("covered") else {**item, "basis": BY_NAME}
    return list(out.values())


def merged_blocked(existing: Sequence[Mapping[str, Any]], found: Sequence[Mapping[str, Any]]) -> Tuple[Dict[str, Any], ...]:
    """按编号去重合并(同一编号以新的为准),最多 MAX_BLOCKED 条(先记的优先)。"""
    by_id: Dict[str, Dict[str, Any]] = {str(b.get("id")): dict(b) for b in existing if b.get("id")}
    for b in found:
        by_id[str(b["id"])] = dict(b)
    return tuple(list(by_id.values())[:MAX_BLOCKED])


def attach_blocked(ledger_path: str, candidates: Iterable[Any]) -> int:
    """search 带 --ledger 时调用:把覆盖所需数据、但不予执行的候选记进台账。返回记下的条数;没有时不写台账。
    台账读写失败抛错,不吞(调用方在检索输出里如实说明,检索本身照常返回)。"""
    found = blocked_of(candidates)
    if not found:
        return 0
    from .ledger import load_ledger, update_ledger
    path = str(ledger_path or "").strip()
    if not path:
        raise ValueError("没有给台账路径")
    original = load_ledger(path)
    update_ledger(path, original, lambda cur: replace(cur, wl_blocked=merged_blocked(cur.wl_blocked, found)))
    return len(found)


def by_name(entry: Mapping[str, Any]) -> bool:
    """台账里这条只是按名称看可能覆盖(正文未知、未核实);没有 basis 的旧条目按已核实算。"""
    return entry.get("basis") == BY_NAME


def _blocked_line(entry: Mapping[str, Any]) -> str:
    reason = str(entry.get("reason") or "").strip().rstrip("。；; ") or "原因未写明"
    guess = "按名称看可能取得到，正文未知、未核实；" if by_name(entry) else ""
    return "- 条目 #%s（%s）：%s不予执行，原因「%s」" % (entry.get("id"), entry.get("name") or "未命名", guess, reason)


def _blocked_parts(ledger: Any, verified_head: str, by_name_head: str) -> str:
    entries = getattr(ledger, "wl_blocked", ()) or ()
    groups = ((verified_head, [e for e in entries if not by_name(e)]), (by_name_head, [e for e in entries if by_name(e)]))
    return "\n".join(line for head, group in groups if group for line in [head, *(_blocked_line(e) for e in group)])


def blocked_section(ledger: Any) -> str:
    """写作素材里的「不予执行的现成条目」一节:已核实能取到的、按名称看可能取得到的各列一段;
    台账里没有时为空串(素材与 1.7.1 逐字一致)。"""
    return _blocked_parts(ledger, BLOCKED_TITLE, BY_NAME_TITLE)


def blocked_sentence(ledger: Any) -> str:
    """不经写作的回答(直接成文、截止兜底)里的一段(两类分开写);台账里没有时为空串。"""
    return _blocked_parts(ledger, BLOCKED_FALLBACK, BY_NAME_FALLBACK)


def store_entries(paths: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """申请台账文件(propose 落在 sql-proposals/<日期>/<编号>.json)→ {编号: 内容}。读不了的文件跳过。"""
    out: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        pid = str(data.get("proposal_id") or "") if isinstance(data, Mapping) else ""
        if re.fullmatch(ID_PATTERN, pid):
            out[pid] = dict(data)
    return out
