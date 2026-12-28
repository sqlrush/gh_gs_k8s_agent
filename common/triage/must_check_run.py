"""首诊内置必查的执行(v1.7.7,diagnose.py triage 调用;挑哪几项见 must_check.py)。

每项都走 record 的原路(follow_read.collect → skillrec.cli):子进程执行白名单只读技能、实测记进台账并编号,校验与
加锁写入不变。白名单类先检索一次(whitelist.py search --ledger,计入本问题的检索次数;有草稿时 --sql-stdin 一并给),
取第一条参数填得上的直接可用条目(或此前按申请登记、草稿全覆盖的超集条目)再经 record 执行(计入执行次数)。

时间:本项最多 STEP_S 秒,全部最多 budget.MUST_CHECK_BUDGET_S 秒;截止线(台账的渲染截止线、插件给的本轮收尾时刻
GSDB_TURN_DEADLINE_MS)前要给模型留 budget.MUST_CHECK_RESERVE_S 秒提交和写作,不够就不跑,记进台账的跳过项,
收尾稿里写成未查项。单项失败只记一行说明,已记进台账的实测照旧保留。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..evidence import skillrec
from ..skillrecord.base import HEADLINE_METRIC
from . import budget as tbudget
from . import must_check
from .summary import PLAN_PENDING_TITLE

TURN_DEADLINE_ENV = "GSDB_TURN_DEADLINE_MS"
HEAD = "首诊已按问题类型当场执行的只读检查（读数已记进台账并编号，这几项不用再执行）："
SKIPPED = "首诊必查未执行：%s（%s）"
NO_TIME = "剩余时间不足"
FAILED = "执行失败"
# 跳过原因会随台账的跳过项进到截止收尾稿,写成用户读得懂的说法(v1.7.8:原先「没有参数填得上的直接可用条目」是检索内部的判定口吻)
NO_ENTRY = "白名单里还没有能直接查这一项的只读条目"
MAX_OUTPUT_CHARS = 2400
CUT_NOTE = "…（以下截断，读数都已记进台账，用 diagnose.py detail 查看）"
CUT_KEYS_NOTE = "…（以下截断，读数都已记进台账，用 diagnose.py detail 查看；截掉部分里的结论句与编号摘在下面）"
# 超长时按行优先级保留(v1.7.7):plan-branch 回包里计划本身就占满 2400 字,
# 「估算 2147 行、实际 27512 行,少估 12.8 倍」与「可选根因编号」都在后面被截掉,模型答不出少估的量级。
# 截掉的部分里,给编号的行(可选根因 / 处置编号)整行留下,处置候选 JSON 缩成编号一行,带实际行数、少估倍数的结论句
# 摘出原句;这几样最多占 KEY_MAX_CHARS 字,其余照旧按整行截断,总长不超过 MAX_OUTPUT_CHARS 加一行说明。
KEY_MAX_CHARS = MAX_OUTPUT_CHARS // 3
KEY_CLAUSE_CHARS = 240
_KEY_LINE = re.compile(r"^(?:可选根因编号|可选处置编号)")
_ACTIONS_LINE = '{"action_candidates"'
# 超长时先去掉逐行读数(v1.7.8):体检的连接与事务维度回显里,逐 pid 的事务中空闲明细排在前面,各维度的概况与按语句 /
# 按应用归并的行排在后面,或因回显条数上限只在「其余 N 条」里带过;按整行截断时连接构成整段丢掉,模型说不出是哪个应用的
# 连接在涨。record 回显没列出的维度概况从台账补进来(最多 MAX_OVERVIEWS 条);超长时按 _SHED_ORDER(逐会话明细 → 其余
# 读数 → 按语句 / 按应用归并的行)的先后、每类从后往前去掉,概况、说明、结论句与非读数行不去;去掉的条目并进所属回显
# 「其余 N 条也已记入台账」那一行(查看命令的编号范围随之放宽),仍超长才按整行截断。没有概况与归并行的回包照旧整行截断
MAX_OVERVIEWS = 4
_SHED_ORDER = ("session", "other", "grouped")
SHED_NOTE = "（另有 %d 条逐行读数没有列出：%s；都已记进台账，用 diagnose.py detail 查看）"
_ECHO_ROW = re.compile(r"^- \[(E\d+)\] ")
_EVIDENCE_NUM = re.compile(r"E\d+")
_RECORDED = re.compile(r"^已记入台账 \d+ 条（(E\d+)(?:–(E\d+))?）")
_HEADLINE = re.compile(r" %s：" % HEADLINE_METRIC)
_GROUPED = re.compile(r"\bby (?:Statement|App|Application|User|Database|Client)\b|按语句|按应用|按用户|按库", re.I)
_SESSION_ROW = re.compile(r"\bpid[ =:]?\d{3,}|：\d{6,} 的 |会话 ?\d{3,}", re.I)
_MORE = re.compile("^" + re.escape(skillrec.MORE_ECHO.split("%d")[0]) + r"(\d+)"
                   + re.escape(skillrec.MORE_ECHO.split("%d")[1].split("%s")[0]) + "(.+)"
                   + re.escape(skillrec.MORE_ECHO.split("%s")[1]) + "$")
_VIEW_IDS = re.compile(r"--ids (E\d+)-(E\d+)")
_BLOCK_START = re.compile(r"^(?:\$ |白名单检索「)")
_KEY_CLAUSE = re.compile(r"实际\s*[\d,.]+\s*行|少估[^。；;\n]{0,16}倍|估算的\s*[\d.]+\s*倍")
_CLAUSE_END = re.compile(r"(?<=[。；;])")
_EVIDENCE_ID = re.compile(r"\[(E\d+)\]")
ACTIONS_BRIEF = "可选处置编号：%s（处置全文用 diagnose.py detail --section action_candidates 查看）"
_PARAM_FILL = {
    "schema_name": 0, "schema": 0, "nspname": 0, "schemaname": 0,
    "table_name": 1, "table": 1, "relname": 1, "tablename": 1,
}
DEFAULT_LIMIT = "200"
# 库名参数填本会话登录的业务库(v1.7.7:登记条目必填 db_name,原先只跳过 dbName、判成填不上)
_DB_PARAMS = ("db_name", "datname")
_DB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_$]{0,62}")
# 角色参数填问题里点名的账号(v1.7.7:登记条目必填 role_name,原先判成填不上)
_ROLE_PARAMS = ("role_name", "rolname", "role", "grantee", "usename", "user_name")
# 检索没有可执行条目时(v1.7.7):原先只拼 found["next"],丢了检索给的 action 与 propose_template,
# 回包写「下面有按它拟的草稿」却没有草稿,或者把通用体检当成下一步
DRAFT_HEAD = "申请草稿（句柄与台账已填好；四项说明换成具体内容再执行）："
GENERIC_READ = ("gaussdb-health",)      # 检索给了申请或下一步时,首诊摘要里不再给这条通用补查
_PLACEHOLDERS = (("<句柄>", 0), ("<本轮台账>", 1))


@dataclass(frozen=True)
class Outcome:
    text: str                       # 插在首诊提交块之前的一段
    done: Tuple[str, ...] = ()      # 跑过(成功或失败)的必查类型
    seeds: str = ""                 # record 给的潜在根因提交块(最后一份),没有为空
    executed: Tuple[Tuple[str, ...], ...] = ()   # 已执行的 record 参数(首诊摘要里同样的补查命令要去掉)
    skipped: Tuple[str, ...] = ()
    unmet: Tuple[str, ...] = ()     # 检索没有可执行条目、但给了申请或下一步(action / 草稿)的必查类型


def superseded(outcome: Outcome) -> Tuple[Tuple[str, ...], ...]:
    """首诊摘要与插件提前补跑里要去掉的 record 参数:已执行的;检索给了申请或下一步时再加通用体检(GENERIC_READ)。"""
    return outcome.executed + ((GENERIC_READ,) if outcome.unmet and GENERIC_READ not in outcome.executed else ())


def turn_deadline_ms(env: Mapping[str, str]) -> Optional[int]:
    raw = str(env.get(TURN_DEADLINE_ENV, "") or "").strip()
    return int(raw) if re.fullmatch(r"[1-9][0-9]{9,15}", raw) else None


def total_budget(render_left_s: float, env: Mapping[str, str], now: Optional[float] = None) -> float:
    """本次必查最多能用的秒数:总预算、离渲染截止线与离本轮收尾时刻各留出写作时间后取最小;不够一项的返回 0。"""
    now = time.time() if now is None else now
    limits = [tbudget.MUST_CHECK_BUDGET_S, render_left_s - tbudget.MUST_CHECK_RESERVE_S]
    turn = turn_deadline_ms(env)
    if turn is not None:
        limits.append(turn / 1000.0 - now - tbudget.MUST_CHECK_RESERVE_S)
    left = min(limits)
    return left if left >= tbudget.MUST_CHECK_MIN_STEP_S else 0.0


_RENDER_LINE = re.compile(r"^python3 \S*/gaussdb-diagnose/scripts/diagnose\.py render .*<<'JSON'$")


def split_seeds(text: str) -> Tuple[str, str]:
    """record / plan-branch 输出里的提交块(标题行、render 命令、判断 JSON、结束标记)单独拿出来;没有时原样返回。"""
    lines = text.split("\n")
    at = next((i for i in range(len(lines) - 1, -1, -1) if _RENDER_LINE.match(lines[i])), None)
    if at is None or at == 0 or not lines[at - 1].endswith("："):
        return text, ""
    end = next((i for i in range(at, len(lines)) if lines[i] == "JSON"), None)
    if end is None or end != at + 2:
        return text, ""
    return "\n".join(lines[:at - 1] + lines[end + 1:]), "\n".join(lines[at - 1:end + 1]) + "\n"


def _parse_block(block: str) -> Optional[Tuple[str, str, Dict[str, Any]]]:
    """提交块(标题行、render 命令、判断 JSON、结束标记)→(标题行, 命令行, 判断);不是完整提交块返回 None。"""
    lines = block.rstrip("\n").split("\n")
    if len(lines) != 4 or not _RENDER_LINE.match(lines[1]) or lines[3] != "JSON" or not lines[0].endswith("："):
        return None
    try:
        judgment = json.loads(lines[2])
    except ValueError:
        return None
    return (lines[0], lines[1], judgment) if isinstance(judgment, dict) else None


def _root_key(root: Mapping[str, Any]) -> str:
    return str(root.get("candidate_id") or "") or json.dumps(root, ensure_ascii=False, sort_keys=True)


def _union(base: Mapping[str, Any], seed: Mapping[str, Any]) -> Dict[str, Any]:
    """两份判断的根因与处置取并集:首诊的在前、写法不动;必查新增的根因接在后面,它的处置按新位置改挂 RCn;同编号去重。"""
    roots = list(base.get("root_causes") or ())
    index = {_root_key(r): i for i, r in enumerate(roots, 1)}
    moved: Dict[str, str] = {}
    for i, root in enumerate(seed.get("root_causes") or (), 1):
        if _root_key(root) not in index:
            roots.append(root)
            index[_root_key(root)] = len(roots)
        moved["RC%d" % i] = "RC%d" % index[_root_key(root)]
    actions = list(base.get("actions") or ())
    taken = {str(a.get("candidate_id") or "") for a in actions}
    for act in seed.get("actions") or ():
        cid = str(act.get("candidate_id") or "")
        if cid and cid not in taken and str(act.get("root_cause_id") or "") in moved:
            actions.append({**act, "root_cause_id": moved[act["root_cause_id"]]})
            taken.add(cid)
    return {**base, "root_causes": roots, "actions": actions}


def final_submission(submission: str, seeds: str, *, has_candidates: bool) -> str:
    """首诊末尾最终给的提交块。首诊没有候选:必查给了模板就换成它(原样)。首诊已有候选(v1.7.7:plan-branch
    记下的计划读数与改语句的处置原先整份不用):两份状态相同时取并集(_union),render 命令仍用首诊
    那一行;首诊标题是「先执行调度计划的分支」时换成必查那份的(计划分支已当场跑过),别的标题(先登录备库、此刻安静等)
    照旧。状态不同、解析不了或没有新增时首诊的原样不动。"""
    if not seeds:
        return submission
    if not has_candidates:
        return seeds
    base, seed = _parse_block(submission), _parse_block(seeds)
    if base is None or seed is None or base[2].get("status") != seed[2].get("status"):
        return submission
    merged = _union(base[2], seed[2])
    if merged == base[2]:
        return submission
    title = seed[0] if base[0] == PLAN_PENDING_TITLE + "：" else base[0]
    return "\n".join([title, base[1], json.dumps(merged, ensure_ascii=False, separators=(",", ":")), "JSON"]) + "\n"


def _actions_brief(line: str) -> str:
    """plan-branch 的处置候选 JSON 一行 → 「可选处置编号：A-E9-SQL（E9，改语句）；…」;解析不了返回空。"""
    try:
        rows = json.loads(line).get("action_candidates") or ()
        ids = "；".join("%s（%s，%s）" % (r["candidate_id"], r["cause_candidate_id"], (r.get("action") or {}).get("kind", ""))
                       for r in rows)
    except (ValueError, TypeError, KeyError, AttributeError):
        return ""
    return ACTIONS_BRIEF % ids if ids else ""


def _clauses(line: str, last_id: str) -> List[str]:
    """一行里带实际行数 / 少估倍数的结论句(按 。；; 断句,原句照录),前面标上所属的证据编号(本行或上文最近的一个)。"""
    out = []
    for clause in _CLAUSE_END.split(line):
        last_id = (_EVIDENCE_ID.findall(clause) or [last_id])[-1]
        text = " ".join(clause.split()).rstrip("。；;")
        if _KEY_CLAUSE.search(text):
            text = text if len(text) <= KEY_CLAUSE_CHARS else text[:KEY_CLAUSE_CHARS - 1] + "…"
            out.append("- %s%s" % ("[%s] " % last_id if last_id else "", text))
    return out


def _key_lines(lines: Sequence[str], start: int, prior: str) -> List[str]:
    """第 start 行起(被截掉的部分)要留下的结论:给编号的行、处置候选的编号、结论句;合计不超过 KEY_MAX_CHARS 字。"""
    last_id = (_EVIDENCE_ID.findall(prior) or [""])[-1]
    keys: List[str] = []
    for line in lines[start:]:
        if _KEY_LINE.match(line):
            found = [line]
        elif line.startswith(_ACTIONS_LINE):
            found = [b for b in [_actions_brief(line)] if b]
        else:
            found = _clauses(line, last_id)
        last_id = (_EVIDENCE_ID.findall(line) or [last_id])[-1]
        for key in found:
            if key not in keys and sum(len(k) + 1 for k in keys) + len(key) <= KEY_MAX_CHARS:
                keys.append(key)
    return keys


def clip(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """超过 limit 字时先按优先级去掉逐行读数(_shed_rows),仍超长再按整行截断(_clip_lines)。"""
    if len(text) <= limit:
        return text
    slim = _shed_rows(text, limit)
    return slim if len(slim) <= limit else _clip_lines(slim, limit)


def _num(evidence_id: str) -> int:
    return int(evidence_id[1:])


def _id_list(ids: Sequence[str]) -> str:
    """[E9, E10, E11, E29] → 「E9–E11、E29」。"""
    nums, runs = sorted({_num(i) for i in ids}), []
    for n in nums:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return "、".join("E%d" % a if a == b else "E%d–E%d" % (a, b) for a, b in runs)


def _row_kind(line: str) -> str:
    """回显行的去留类别:keep(概况、说明、结论句与非读数行)、aggregate 之外按 _SHED_ORDER 的先后去掉。"""
    if not _ECHO_ROW.match(line) or skillrec.NOTE_TAG in line or _KEY_CLAUSE.search(line):
        return "keep"
    if _HEADLINE.search(line):
        return "headline"
    if _GROUPED.search(line):
        return "grouped"
    return "session" if _SESSION_ROW.search(line) else "other"


def _homes(lines: Sequence[str]) -> List[Optional[int]]:
    """每一行所属 record 回显里「其余 N 条也已记入台账」那一行的行号(同一块、在它之后的第一行);没有为 None。"""
    homes: List[Optional[int]] = [None] * len(lines)
    pending: List[int] = []
    for i, line in enumerate(lines):
        if _BLOCK_START.match(line):
            pending = []
        elif _MORE.match(line):
            for at in pending:
                homes[at] = i
            pending = []
        else:
            pending.append(i)
    return homes


def _more_line(line: str, extra: Sequence[str]) -> str:
    """「其余 N 条」那一行并进去掉的条目:条数加上,查看命令的编号范围放宽到覆盖它们。"""
    m = _MORE.match(line)
    count, view = int(m.group(1)) + len(extra), m.group(2)
    ids = _VIEW_IDS.search(view)
    if ids:
        nums = [_num(e) for e in (*extra, ids.group(1), ids.group(2))]
        view = view[:ids.start()] + "--ids E%d-E%d" % (min(nums), max(nums)) + view[ids.end():]
    return skillrec.MORE_ECHO % (count, view)


def _rebuild(lines: Sequence[str], dropped: Sequence[int], homes: Sequence[Optional[int]]) -> str:
    gone = set(dropped)
    merged: Dict[int, List[str]] = {}
    orphans: List[str] = []
    for i in sorted(gone):
        eid = _ECHO_ROW.match(lines[i]).group(1)
        (merged.setdefault(homes[i], []) if homes[i] is not None else orphans).append(eid)
    first_orphan = min((i for i in gone if homes[i] is None), default=None)
    out = []
    for i, line in enumerate(lines):
        if i == first_orphan:
            out.append(SHED_NOTE % (len(orphans), _id_list(orphans)))
        if i not in gone:
            out.append(_more_line(line, merged[i]) if i in merged else line)
    return "\n".join(out)


def _shed_rows(text: str, limit: int) -> str:
    """有概况或归并行时,按 _SHED_ORDER 的先后、每类从后往前去掉逐行读数,直到不超过 limit 字;去掉的条目并进
    所属回显的「其余 N 条」一行(没有这一行时在原位置留一行 SHED_NOTE)。没有概况与归并行时原样返回。"""
    lines = text.split("\n")
    kinds = [_row_kind(line) for line in lines]
    if not any(k in ("headline", "grouped") for k in kinds):
        return text
    homes, dropped, out = _homes(lines), [], text
    for i in [i for kind in _SHED_ORDER for i in range(len(lines) - 1, -1, -1) if kinds[i] == kind]:
        if len(out) <= limit:
            break
        dropped.append(i)
        out = _rebuild(lines, dropped, homes)
    return out


def with_overviews(text: str, items: Sequence[Any]) -> str:
    """record 回显没列出的维度概况(这次记下、指标为概况的台账条目,最多 MAX_OVERVIEWS 条)补在「其余 N 条」那一行
    之前,条数随之扣掉(扣完就不要这一行);没有这一行时接在最后一条回显之后。"""
    lines = text.split("\n")
    span = next((m for m in map(_RECORDED.match, lines) if m), None)
    if span is None:
        return text
    first, last = _num(span.group(1)), _num(span.group(2) or span.group(1))
    shown = {m.group(1) for m in map(_ECHO_ROW.match, lines) if m}
    extra = [it for it in items if _EVIDENCE_NUM.fullmatch(str(getattr(it, "id", "")))
             and first <= _num(it.id) <= last and it.metric == HEADLINE_METRIC and it.id not in shown][:MAX_OVERVIEWS]
    if not extra:
        return text
    rows = ["- [%s] %s" % (it.id, _echo_text(it.summary)) for it in extra]
    at = next((i for i, line in enumerate(lines) if _MORE.match(line)), None)
    if at is None:
        at = max(i for i, line in enumerate(lines) if _ECHO_ROW.match(line) or _RECORDED.match(line)) + 1
        return "\n".join([*lines[:at], *rows, *lines[at:]])
    m = _MORE.match(lines[at])
    left = int(m.group(1)) - len(extra)
    more = [skillrec.MORE_ECHO % (left, m.group(2))] if left > 0 else []
    return "\n".join([*lines[:at], *rows, *more, *lines[at + 1:]])


def _echo_text(summary: str) -> str:
    text = " ".join(str(summary).split())
    return text if len(text) <= skillrec.ECHO_CHARS else text[:skillrec.ECHO_CHARS] + "…"


def _clip_lines(text: str, limit: int) -> str:
    """超过 limit 字时按整行截断;截掉的部分里的结论(_key_lines)摘在说明之后,先给它们留出位置。"""
    lines = text.split("\n")
    keys = _key_lines(lines, 0, "")
    head = text[:max(limit - sum(len(k) + 1 for k in keys), limit - KEY_MAX_CHARS)].rsplit("\n", 1)[0]
    kept = head.count("\n") + 1
    keys = _key_lines(lines, kept, head)
    return "\n".join([head, CUT_KEYS_NOTE if keys else CUT_NOTE, *keys])


def _capture(fn: Callable[[], int]) -> Tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn()
    return code, buf.getvalue()


def _fill(params: Sequence[Mapping[str, Any]], name: str, database: str = "", role: str = "") -> Optional[List[str]]:
    """条目的必填参数按问题里的「模式.表」、本会话的业务库(db_name / datname)、问题里点名的账号(角色参数)
    与默认行数填;有填不上的返回 None。"""
    parts = name.split(".") if name else []
    database = database if _DB_NAME.fullmatch(database or "") else ""
    role = role if _DB_NAME.fullmatch(role or "") else ""
    out = []
    for p in params or ():
        key = str(p.get("name") or "")
        if not p.get("required") or key == "dbName":
            continue
        if key in _PARAM_FILL and len(parts) == 2:
            out += ["--param", "%s=%s" % (key, parts[_PARAM_FILL[key]])]
        elif key in _DB_PARAMS and database:
            out += ["--param", "%s=%s" % (key, database)]
        elif key in _ROLE_PARAMS and role:
            out += ["--param", "%s=%s" % (key, role)]
        elif key == "limit":
            out += ["--param", "limit=" + DEFAULT_LIMIT]
        else:
            return None
    return out


def _runnable(cand: Mapping[str, Any]) -> bool:
    """必查能直接执行的候选:直接可用;或此前按申请登记、草稿全覆盖的超集条目(v1.7.7:为同一缺口
    登记的条目,超集可用)。宽口径的超集条目(只按关键词配上、得分 0.40 的 adhoc.*)不算。"""
    verdict = cand.get("verdict")
    return verdict == "direct" or (verdict == "superset" and bool(cand.get("from_proposal")) and bool(cand.get("covered")))


def pick_entry(found: Mapping[str, Any], name: str, database: str = "", role: str = "") -> Optional[Tuple[str, ...]]:
    """检索结果里第一条能直接执行(_runnable)、参数填得上的条目 → record 之后的参数;没有返回 None。
    database:本会话的业务库;role:问题里点名的账号。"""
    for cand in found.get("candidates") or ():
        if not _runnable(cand) or not re.fullmatch(r"[0-9A-Za-z_.-]{1,40}", str(cand.get("id") or "")):
            continue
        params = _fill((cand.get("summary") or {}).get("params") or (), name, database, role)
        if params is not None:
            return (must_check.WHITELIST, "run", "--id", str(cand["id"]), *params)
    return None


def search(skills_dir: str, session: str, ledger_path: str, need: str, timeout: float,
           run: Callable = subprocess.run, draft: str = "") -> Mapping[str, Any]:
    """白名单检索一次(--format json,带本轮台账计次数;有 SQL 草稿时经 --sql-stdin 给);失败返回空。
    申请草稿与 action 里的句柄、台账占位换成本次的。"""
    script = os.path.join(skills_dir, must_check.WHITELIST, "scripts", "whitelist.py")
    argv = [sys.executable, script, "search", "--session", session, "--ledger", ledger_path, "--need", need,
            "--format", "json"] + (["--sql-stdin"] if draft else [])
    try:
        proc = run(argv, capture_output=True, text=True, timeout=max(1.0, timeout), input=draft or None)
        found = json.loads(proc.stdout) if proc.returncode == 0 else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}
    return _filled(found, (session, ledger_path)) if isinstance(found, dict) else {}


def _filled(found: Mapping[str, Any], values: Tuple[str, str]) -> Dict[str, Any]:
    def fill(text: str) -> str:
        for mark, at in _PLACEHOLDERS:
            text = text.replace(mark, values[at]) if values[at] else text
        return text
    return {**found, **{k: fill(found[k]) for k in ("propose_template", "action") if isinstance(found.get(k), str)}}


_TEMPLATE_BODY = re.compile(r"(?<=<<'JSON'\n)(.*?)(?=\nJSON)", re.S)


def with_proposal(found: Mapping[str, Any], check: must_check.Check) -> Mapping[str, Any]:
    """检索给的申请写法(按检索草稿拟的)换成这一项的申请 SQL(草稿加细筛,check.proposal),草稿用到、还没声明的
    {{参数}} 补进 params(must_check.draft_params:示例取自问题原文);写法认不出时原样返回。草稿里的对象、账号写成
    参数后,照抄申请不会因「{{x}} 没有用 --param 说明」被退回。"""
    template = found.get("propose_template")
    m = _TEMPLATE_BODY.search(template) if (check.proposal or check.params) and isinstance(template, str) else None
    try:
        body = json.loads(m.group(1)) if m else None
    except ValueError:
        body = None
    if not isinstance(body, dict) or str(body.get("sql") or "").rstrip(";").strip() != check.draft.strip():
        return found
    sql = check.proposal or check.draft
    declared = {str(p).split(":", 1)[0] for p in body.get("params") or ()}
    extra = [p for p in check.params if p.split(":", 1)[0] not in declared and "{{%s}}" % p.split(":", 1)[0] in sql]
    text = json.dumps({**body, "sql": sql, "params": [*(body.get("params") or ()), *extra]}, ensure_ascii=False)
    return {**found, "propose_template": template[:m.start(1)] + text + template[m.end(1):]}


def no_entry_text(need: str, found: Mapping[str, Any]) -> Tuple[str, bool]:
    """检索没有可执行条目时的一段:先写检索给的 action;action 要申请(或没有 action)时接上 propose_template 草稿;
    两样都没有才写 next。第二项:是否给了申请或下一步(action / 草稿),diagnose.py 据此去掉通用体检补查。"""
    action = str(found.get("action") or "").strip()
    template = str(found.get("propose_template") or "").strip()
    draft = template if template and (not action or "propose" in action) else ""
    lead = action or str(found.get("next") or "").strip()
    text = ("白名单检索「%s」：%s。%s" % (need, NO_ENTRY, lead)).strip()
    return text + ("\n%s\n%s" % (DRAFT_HEAD, draft) if draft else ""), bool(action or draft)


@dataclass
class Runner:
    """一次首诊的必查:collect(argv, budget_s, timeout_cap) 走 record 原路、返回退出码;search(need, 秒[, 草稿]) 见上
    (这一项有草稿时才传第三个参数);
    plan_branch(语句号, 秒) 走调度计划 B_SQL 的 plan-branch,返回(退出码, 输出)。database:本会话登录的业务库
    (白名单条目的 db_name / datname 参数填它),不知道时为空。ledger_items():当前台账的条目(record 回显没列出的
    维度概况从这里补,见 with_overviews),不给时不补。"""
    collect: Callable[[Sequence[str], float, float], int]
    search: Callable[[str, float], Mapping[str, Any]]
    plan_branch: Callable[[str, float], Tuple[int, str]]
    render_left: Callable[[], float]
    env: Mapping[str, str]
    database: str = ""
    ledger_items: Callable[[], Sequence[Any]] = lambda: ()

    def run(self, checks: Sequence[must_check.Check]) -> Outcome:
        started, total = time.monotonic(), total_budget(self.render_left(), self.env)
        parts, done, executed, skipped, seeds, unmet = [], [], [], [], "", []
        for check in checks:
            left = total - (time.monotonic() - started)
            if left < tbudget.MUST_CHECK_MIN_STEP_S:
                skipped.append(SKIPPED % (check.label, NO_TIME))
                continue
            text, argv, ok, guided = self._one(check, min(left, tbudget.MUST_CHECK_STEP_S))
            # 检索类只在真执行了条目时算查过(v1.7.7):原先执行前就记,没有可执行条目也关掉插件的自动目录检索
            done += [check.kind] if argv or not check.lookup else []
            unmet += [check.kind] if guided else []
            body, seed = split_seeds(text)
            seeds = seed or seeds
            executed += [argv] if argv else []
            parts.append(body.strip())
            if not ok:
                skipped.append(SKIPPED % (check.label, FAILED if argv else NO_ENTRY))
        text = clip("\n".join(p for p in parts if p))
        lines = ([HEAD, text] if text else []) + [line for line in skipped]
        return Outcome("\n".join(lines) + "\n" if lines else "", tuple(done), seeds, tuple(executed), tuple(skipped),
                       tuple(unmet))

    def _one(self, check: must_check.Check, cap: float) -> Tuple[str, Tuple[str, ...], bool, bool]:
        """(这一项的输出, 执行的 record 参数, 是否成功, 检索没有可执行条目但给了申请或下一步)。"""
        argv: Optional[Tuple[str, ...]] = check.argv
        prefix = ""
        if check.lookup:
            begun = time.monotonic()
            found = self.search(check.need, cap, check.draft) if check.draft else self.search(check.need, cap)
            found = with_proposal(found or {}, check)
            cap = cap - (time.monotonic() - begun)
            argv = pick_entry(found, must_check.qualified_name(check.need), self.database, check.role) if found else None
            if argv is None:
                text, guided = no_entry_text(check.need, found or {})
                return text, (), False, guided
            prefix = "白名单检索「%s」：执行 #%s。\n" % (check.need, argv[3])
        if check.kind == "plan":       # 调度计划的 B_SQL 原路(plan-branch):计划与处置候选进台账,回包带新的提交模板
            code, out = self.plan_branch(argv[1], cap)
            return "$ plan-branch %s（调度计划的 B_SQL）\n%s" % (argv[1], out), argv, code == 0, False
        code, out = _capture(lambda: self.collect(argv, self.render_left(), cap))
        out = with_overviews(out, self.ledger_items())
        return prefix + "$ record -- " + " ".join(argv) + "\n" + out, argv, code == 0, False


def drop_executed(stdout: str, executed: Sequence[Tuple[str, ...]], command: Callable[[Tuple[str, ...]], str],
                  hint: str) -> str:
    """首诊摘要里与已执行的必查相同的 record 补查命令去掉;那一段的命令都去掉了,引导句也去掉。"""
    if not executed:
        return stdout
    done = {command(argv) for argv in executed}
    lines = [line for line in stdout.split("\n") if line not in done]
    out = []
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line == hint and " record " not in nxt:
            continue
        out.append(line)
    return "\n".join(out)


def skipped_items(ledger: Any, notes: Sequence[str]) -> Any:
    """跳过项记进台账(去重、保留原有的)。"""
    return replace(ledger, skipped_items=tuple(dict.fromkeys([*ledger.skipped_items, *notes])))


def compose(stdout: str, submission: str, extra: str, final_submission: str) -> str:
    """必查输出插在末尾提交块之前;final_submission 与原提交块不同时换掉末尾那段。"""
    if not extra and final_submission == submission:
        return stdout
    if submission and stdout.endswith(submission):
        head = stdout[:len(stdout) - len(submission)]
        return head + extra + final_submission
    return stdout + ("" if stdout.endswith("\n") else "\n") + extra


def describe(outcome: Outcome) -> Dict[str, Any]:
    return {"done": list(outcome.done), "skipped": list(outcome.skipped)}
