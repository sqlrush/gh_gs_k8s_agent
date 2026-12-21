"""回答出口检查(v1.7.1):白名单条目的正文不得复述;「建议加入白名单的 SQL」区块的编号必须是登记过的。

**为什么在出口再查一遍。** 白名单条目的 SQL 正文属于内置 SQL(红线),search / show 都不回显正文;但模型可能从
别处(上下文、技能目录里的定义)拼出来写进回答。申请区块里的 SQL 是新拟写的语句,可以出现 —— 前提是它确实经过
propose 的检查(编号在本问题台账里;没有台账的问答按申请台账目录核对)。

规则:
- 比哪些正文:**本实例清单里看得见的条目**(命令清单的磁盘缓存里带的正文 + 我方登记里、本实例清单确实列出名字的那些);
  本实例没有的我方登记不比(例如没导入的宽口径条目:申请一条差不多的 SQL 正是要现场补登记)。
- 回答与正文按同一口径归一化:去 SQL 注释、字符串常量 / 数字 / {{占位}} 都换成 ?、小写、折叠空白,另做 NFKC、去反引号
  (行内代码包起来也认得出);之后有连续 ECHO_MIN(40)个字符以上重合即算复述:落在代码块里的整块换成一句说明,
  其余只换重合的那一段;
- 标题写着申请编号、编号却不在登记里的申请区块整块删去,换成一句说明;
- 登记过的申请区块(经 propose 生成、编号在台账 / 申请清单里)**整体豁免**,并按申请记录还原(v1.7.1 实测:模型转抄
  登记语句时会漏列、多出字,导入就失败):记录里有申请输出的区块(answer_block,诊断台账里有)整块照它,只有 SQL /
  登记语句时只还原这两个代码块(区块里多出来的代码块照常查复述)。

用法(运行时插件 docker/opencode-plugins/wl-exit.js 调用;回答正文从标准输入给):
    python3 -I common/evidence/wl_answer.py [--ledger <本轮台账> ...] [--append-missing]
一题几个实例合并写作时 --ledger 给本问题全部台账(每份一次),申请编号按这几份台账一起核对。
输出一行 JSON:{"ok": bool, "problems": [...], "text": "<清理后的正文>"}。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import unicodedata
from typing import Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

ECHO_MIN = 40
ECHO_NOTE = "（此处是内置查询语句，按规定不展示）"
BLOCK_NOTE = "（这段白名单申请没有经过申请流程的检查，已删去；确需这项数据时请重新提交申请。）"
STORE_DIR = "sql-proposals"
STORE_RECENT_DAYS = 3
_FENCE = re.compile(r"^(```|~~~)[^\n]*\n.*?^\1[ \t]*$", re.M | re.S)
# 申请区块在哪里结束:下一个标题,或独占一行的加粗小标题(区块自己的「为什么需要」「SQL」「登记语句」除外)
_BLOCK_END = re.compile(r"^(?:#{1,6}\s|\*\*(?!为什么需要|SQL|登记语句)[^*\n]{1,20}\*\*[ \t]*$)", re.M)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# 归一化时整段换成 ? 的常量:字符串字面量、{{占位}}、独立的数字(只认 ASCII 边界,「412 次」里的数字也算)
_CONSTANT = re.compile(r"'(?:[^'\n]|'')*'|\{\{\s*\w+\s*\}\}|(?<![\w.])\d+(?:\.\d+)?(?![\w.])", re.ASCII)
_DML_MARK = "insert into grmp.script_config"


class Outcome(NamedTuple):
    ok: bool
    problems: Tuple[str, ...]
    text: str

    def to_dict(self) -> Dict[str, object]:
        return {"ok": self.ok, "problems": list(self.problems), "text": self.text}


# ---------------------------------------------------------------- 归一化(带回原文位置)

def _masks(text: str) -> Tuple[Set[int], Dict[int, int]]:
    """(当空白处理的位置:SQL 注释, 换成 ? 的常量:{起点: 终点})。注释里的常量不另算。"""
    blank = {i for m in _SQL_COMMENT.finditer(text) for i in range(m.start(), m.end())}
    constants = {m.start(): m.end() for m in _CONSTANT.finditer(text) if m.start() not in blank}
    return blank, constants


def _norm_chars(text: str) -> Tuple[str, List[int]]:
    """归一化后的串,以及每个字符对应原文的位置。注释当空白、常量换成 ?、空白折叠成一个空格、反引号去掉。"""
    out: List[str] = []
    where: List[int] = []
    space = False
    blank, constants = _masks(text)
    i = 0
    while i < len(text):
        ch = text[i]
        if i in constants:
            out.append("?")
            where.append(i)
            space, i = False, constants[i]
            continue
        i += 1
        if ch == "`":
            continue
        if ch.isspace() or (i - 1) in blank:
            if out and not space:
                out.append(" ")
                where.append(i - 1)
            space = True
            continue
        space = False
        for piece in unicodedata.normalize("NFKC", ch).lower():
            out.append(piece)
            where.append(i - 1)
    return "".join(out), where


def normalize(text: str) -> str:
    return _norm_chars(str(text or ""))[0].strip()


def normalize_body(sql: str) -> str:
    """白名单正文的归一化:与回答同一口径。"""
    return normalize(sql)


def shingles(bodies: Iterable[str], size: int = ECHO_MIN) -> Set[int]:
    """全部正文的定长片段(取哈希,省内存)。短于 size 的正文不可能构成复述,跳过。"""
    out: Set[int] = set()
    for body in bodies:
        norm = normalize_body(body)
        out.update(hash(norm[i:i + size]) for i in range(0, len(norm) - size + 1))
    return out


def echo_spans(text: str, grams: Set[int], size: int = ECHO_MIN,
               skip: Sequence[Tuple[int, int]] = ()) -> List[Tuple[int, int]]:
    """回答里与正文重合的原文区间(已合并)。skip 里的原文区间(经核对的申请代码块)不参与。"""
    if not grams:
        return []
    norm, where = _norm_chars(text)
    spans: List[Tuple[int, int]] = []
    for i in range(0, len(norm) - size + 1):
        if hash(norm[i:i + size]) not in grams:
            continue
        start, end = where[i], where[i + size - 1] + 1
        if any(a <= start and end <= b for a, b in skip):
            continue
        if spans and start <= spans[-1][1]:
            spans[-1] = (spans[-1][0], max(spans[-1][1], end))
        else:
            spans.append((start, end))
    return spans


# ---------------------------------------------------------------- 申请区块

def _blocks(text: str) -> List[Tuple[str, int, int]]:
    """申请区块:(编号, 起, 止)。区块从标题行开始,到下一个标题(或独占一行的加粗小标题)或文末为止。"""
    from .wl_proposals import HEADING_RE
    out = []
    for m in HEADING_RE.finditer(text):
        start = text.rfind("\n", 0, m.start()) + 1
        nxt = _BLOCK_END.search(text, m.end())
        out.append((m.group(1), start, nxt.start() if nxt else len(text)))
    return out


def _fence_parts(fence: str) -> Tuple[str, str, str]:
    """代码块 → (开头一行, 正文, 结尾一行)。"""
    opening, _, rest = fence.partition("\n")
    inner, _, closing = rest.rpartition("\n")
    return opening, inner, closing


def _wanted(inner: str, record: Mapping[str, object]) -> str:
    """这个代码块按申请记录应当是什么:登记语句块对 dml,其余对 sql;记录里没有就返回空串(不动)。"""
    if _DML_MARK in normalize(inner):
        return str(record.get("dml") or "").strip("\n")
    return str(record.get("sql") or "").strip("\n")


def _restore_fences(block: str, record: Mapping[str, object]) -> str:
    """区块里第一个 SQL 代码块与第一个登记语句代码块按申请记录还原(模型转抄时会漏列、多字、改引号);其余文字不动,
    多出来的代码块照常参与复述检查。"""
    seen: Set[bool] = set()

    def fix(m):
        opening, inner, closing = _fence_parts(m.group(0))
        kind = _DML_MARK in normalize(inner)
        want = _wanted(inner, record)
        if kind in seen or not want:
            return m.group(0)
        seen.add(kind)
        return m.group(0) if normalize_body(inner) == normalize_body(want) else "%s\n%s\n%s" % (opening, want, closing)
    return _FENCE.sub(fix, block)


def _canonical(block: str, record: Mapping[str, object]) -> Tuple[str, bool]:
    """登记过的申请区块 → (按申请记录还原后的区块, 是否整块用的是申请输出)。有申请输出的区块(answer_block)整块照它;
    只有 SQL / 登记语句时只还原两个代码块。"""
    from .wl_proposals import heading_ids
    answer = str(record.get("answer_block") or "").strip("\n")
    if answer and heading_ids(answer) == [record.get("proposal_id")]:
        return answer + block[len(block.rstrip("\n")):], True
    return _restore_fences(block, record), False


def _matching_fences(block: str, record: Mapping[str, object], offset: int) -> List[Tuple[int, int]]:
    """区块里与申请记录相符的第一个 SQL 块与第一个登记语句块(多出来的代码块不豁免)。"""
    out, seen = [], set()
    for m in _FENCE.finditer(block):
        inner = _fence_parts(m.group(0))[1]
        kind, want = _DML_MARK in normalize(inner), _wanted(inner, record)
        if kind not in seen and want and normalize_body(inner) == normalize_body(want):
            out.append((offset + m.start(), offset + m.end()))
        seen.add(kind)
    return out


def _replace(text: str, cuts: Sequence[Tuple[int, int, str]]) -> str:
    """按区间替换(区间不重叠,从后往前换)。"""
    out = text
    for start, end, note in sorted(cuts, key=lambda c: c[0], reverse=True):
        out = out[:start] + note + out[end:]
    return out


def _echo_cuts(text: str, spans: Sequence[Tuple[int, int]]) -> List[Tuple[int, int, str]]:
    """复述区间 → 替换:落在代码块里的整块换掉,其余只换那一段。"""
    fences = [(m.start(), m.end()) for m in _FENCE.finditer(text)]
    cuts: Dict[Tuple[int, int], str] = {}
    for start, end in spans:
        fence = next(((a, b) for a, b in fences if a <= start < b or a < end <= b), None)
        cuts[fence or (start, end)] = ECHO_NOTE
    merged: List[Tuple[int, int, str]] = []
    for (start, end), note in sorted(cuts.items()):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]), note)
        else:
            merged.append((start, end, note))
    return merged


def _settle_block(pid: str, old: str, record: Optional[Mapping[str, object]],
                  offset: int) -> Tuple[str, List[Tuple[int, int]], List[str]]:
    """一个申请区块 → (替换后的文字, 不参与复述检查的区间, 问题)。"""
    if record is None:
        note = BLOCK_NOTE + "\n\n"
        return note, [(offset, offset + len(note))], ["申请编号 %s 不在登记里，申请区块已删去" % pid]
    new, whole = _canonical(old, record)
    problems = ["申请区块 %s 与申请记录不一致，已按记录还原" % pid] if new != old else []
    vetted = [(offset, offset + len(new))] if whole else _matching_fences(new, record, offset)
    return new, vetted, problems


def check(text: str, known: Mapping[str, Mapping[str, object]], grams: Set[int]) -> Outcome:
    """核对一段回答。known:登记过的申请 {编号: 申请记录};grams:本实例看得见的白名单正文片段(shingles)。"""
    text = str(text or "")
    problems: List[str] = []
    pieces: List[str] = []
    vetted: List[Tuple[int, int]] = []
    pos = 0
    for pid, start, end in _blocks(text):
        pieces.append(text[pos:start])
        new, safe, found = _settle_block(pid, text[start:end], known.get(pid), sum(map(len, pieces)))
        pieces.append(new)
        vetted.extend(safe)
        problems.extend(found)
        pos = end
    body = "".join(pieces) + text[pos:]
    cuts = _echo_cuts(body, echo_spans(body, grams, skip=vetted))
    if cuts:
        problems.append("回答里有 %d 处与白名单条目正文重合，已换成说明" % len(cuts))
    if not problems:
        return Outcome(True, (), text)
    return Outcome(False, tuple(problems), _replace(body, cuts))


# ---------------------------------------------------------------- 数据来源(只读磁盘,不发请求)

def cached_lists() -> List[Dict[str, object]]:
    """命令清单的磁盘缓存(common/grmp/ops_cache,本机登录过的实例各一份)里的全部条目。只读磁盘,不看是否过期。"""
    try:
        from ..config import state_dir
        from ..grmp.ops_cache import OPS_CACHE_DIR
        files = sorted((state_dir() / OPS_CACHE_DIR).glob("*.json"))
    except Exception:  # noqa: BLE001 —— 出口检查不因为读不到缓存而挡住回答
        return []
    out: List[Dict[str, object]] = []
    for path in files:
        try:
            items = json.loads(path.read_text(encoding="utf-8")).get("list") or []
        except (OSError, ValueError, AttributeError, UnicodeDecodeError):
            continue
        out.extend(dict(d) for d in items if isinstance(d, dict))
    return out


def _is_sql(item: Mapping[str, object]) -> bool:
    return str(item.get("cmd_type") or "").upper() != "API" and not str(item.get("cmd_name") or "").startswith("api.")


def registry_bodies(names: Iterable[str]) -> List[str]:
    """我方登记里这些名字的正文(本包 scripts/registry)。读不到返回空列表。"""
    try:
        from ..grmp.registry import Registry
        reg = Registry()
        mine = set(reg.names())
        return [reg.find(n).script_content for n in sorted(set(names) & mine)]
    except Exception:  # noqa: BLE001
        return []


def visible_bodies(items: Optional[Sequence[Mapping[str, object]]] = None) -> List[str]:
    """本实例清单里看得见的条目正文:缓存里带的 cmd + 我方登记里、清单确实列出名字的那些(清单不带正文时靠它)。
    本实例清单里没有的我方登记(例如没导入的宽口径条目)不算。"""
    items = [d for d in (cached_lists() if items is None else items) if _is_sql(d)]
    site = [str(d["cmd"]) for d in items if isinstance(d.get("cmd"), str) and str(d["cmd"]).strip()]
    return site + registry_bodies(str(d.get("cmd_name") or "") for d in items)


def ledger_proposals(ledger_file: str) -> Dict[str, Dict[str, object]]:
    from .ledger import load_ledger
    ledger = load_ledger(ledger_file)
    return {str(p.get("proposal_id")): dict(p) for p in ledger.wl_proposals if p.get("proposal_id")}


def ledgers_proposals(ledger_files: Sequence[str]) -> Dict[str, Dict[str, object]]:
    """一题几个实例合并写作时按本问题全部台账核对:各台账的申请并在一起(同一编号以先给的台账为准)。"""
    known: Dict[str, Dict[str, object]] = {}
    for path in ledger_files:
        for pid, record in ledger_proposals(path).items():
            known.setdefault(pid, record)
    return known


def _store_roots() -> List[pathlib.Path]:
    import os
    from ..config import state_dir
    reports = os.environ.get("GSDB_REPORTS_DIR", "").strip()
    roots = [pathlib.Path(reports) / STORE_DIR] if reports else []
    return roots + [state_dir() / STORE_DIR]


def store_proposals(roots: Optional[Sequence[pathlib.Path]] = None) -> Dict[str, Dict[str, object]]:
    """申请台账目录里最近几天的申请(没有诊断台账的问答按它核对编号)。"""
    from .wl_proposals import store_entries
    paths: List[pathlib.Path] = []
    for root in roots if roots is not None else _store_roots():
        days = sorted(d for d in root.glob("[0-9]" * 8) if d.is_dir())[-STORE_RECENT_DAYS:] if root.is_dir() else []
        paths.extend(p for d in days for p in sorted(d.glob("P-*.json")))
    return store_entries(paths)


APPEND_NOTE = "补上了写作时漏掉的申请区块 %s"


def append_missing(text: str, known: Mapping[str, Mapping[str, object]]) -> Tuple[str, List[str]]:
    """诊断轮的最终回答:台账里登记了、回答里却没有标题的申请,把申请输出的区块(answer_block)原样补在末尾。"""
    from .wl_proposals import heading_ids
    present = set(heading_ids(text))
    blocks = [(pid, str(r.get("answer_block") or "").strip("\n")) for pid, r in known.items() if pid not in present]
    blocks = [(pid, b) for pid, b in blocks if heading_ids(b) == [pid]]
    if not blocks:
        return text, []
    added = text.rstrip("\n") + "".join("\n\n" + b for _, b in blocks) + "\n"
    return added, [APPEND_NOTE % pid for pid, _ in blocks]


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="回答出口检查:白名单正文不得复述、申请编号须已登记")
    ap.add_argument("--ledger", action="append", default=[],
                    help="本轮诊断台账(有时按台账核对申请编号,没有时按申请台账目录);一题几个实例时可给多次")
    ap.add_argument("--append-missing", action="store_true",
                    help="这是诊断轮写好的最终回答:台账里有、回答里漏掉的申请区块补在末尾(只和 --ledger 一起用)")
    args = ap.parse_args(argv)
    text = sys.stdin.read()
    from_ledger = bool(args.ledger)
    try:
        known = ledgers_proposals(args.ledger) if from_ledger else store_proposals()
    except (OSError, ValueError) as exc:
        print("error: 台账读不到(%s)" % exc, file=sys.stderr)
        known, from_ledger = store_proposals(), False
    added, notes = append_missing(text, known) if args.append_missing and from_ledger else (text, [])
    outcome = check(added, known, shingles(visible_bodies()))
    if notes:
        outcome = Outcome(False, tuple(notes) + outcome.problems, outcome.text)
    print(json.dumps(outcome.to_dict(), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from common.evidence.wl_answer import main as _main
    sys.exit(_main())
