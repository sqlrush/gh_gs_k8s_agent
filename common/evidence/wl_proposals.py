"""白名单申请(三级取数)记进诊断台账的「待补证据」一节(v1.7.1)。

**为什么要有。** 白名单里没有能用的条目时,模型用 gaussdb-whitelist propose 提交一条只读 SQL 申请。申请本身不是实测,
不进证据条目(E1..En),但它说明了「这一问还缺哪项数据、拿到后怎么判断」—— 与潜在根因的 missing 是同一类信息,
所以记在台账的待补证据节(`wl_proposals`,类型 whitelist_proposal),用于三件事:

1. 证据门核对:判断里出现申请编号(P-YYYYMMDD-xxxxxx)时,编号必须在本问题台账里(防止绕过 propose 的检查直接编);
2. 写作素材:申请区块(propose 生成的 answer_block)原样附在素材末尾,最终回答照抄 —— 写作请求只带素材,
   不带本轮工具输出,不放进素材的话申请到不了用户那里;
3. 截止兜底:到截止线仍缺证时,降级文本里也带上申请编号与 SQL(区块按部署开关生成,开关为只进台账时只有编号与用途)。

attach 由 wl-core 的 propose 在给了 --ledger 时调用;写不进去抛错,由调用方如实报,不吞。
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
FALLBACK_NOTE = "以下数据目前取不到，已按规定提交白名单申请；导入白名单后再问同一问题即可补上这项证据。"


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


def fallback_lines(ledger: Any) -> List[str]:
    """截止兜底(降级文本)末尾追加的几行;没有申请时为空列表。"""
    blocks = answer_blocks(ledger)
    if not blocks:
        return []
    out: List[str] = ["", FALLBACK_NOTE]
    for block in blocks:
        out.extend(["", block])
    return out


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
