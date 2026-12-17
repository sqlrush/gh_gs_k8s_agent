"""diagnose.py record:把白名单只读技能的实测记进诊断台账,分配证据编号。

模型只能交命令,不能交数字或文本:record 自己用子进程执行技能(参数列表,不经 shell;补 --format json 与 --session),
把技能输出的 JSON 交给 common.skillrecord 转成条目,追加进台账。条目的数字一律来自技能输出。
source 一律写成「record:<技能> <子命令>」,分支自报的证据冒充不了(ledger 的分支解析拦这个前缀)。

技能判定为告警及以上、并点名了对象的条目,是潜在根因的落点:输出里直接给一份照抄即可提交的 potential 判断。
"""
from __future__ import annotations

import inspect
import json
import pathlib
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import timewin
from ..skillrecord.base import INSTANCE
from .ledger import EvidenceItem, EvidenceLedger, append_items

SOURCE_PREFIX = "record:"
MAX_ITEMS = 40
MAX_SEEDS = 3
MAX_DETAIL_NAMES = 8
MAX_ECHO, ECHO_CHARS = 12, 160          # 回显只列前几条、每条截短;全文在台账里(detail 可查)
MAX_HIDDEN_FINDINGS = 6           # 没展开的发现在回显里点名几个指标
SEED_SEVERITY = 2                 # common.finding.Severity.WARN
# 锁阻塞类读数(维度名 + 指标名):重量级锁与阻塞;轻量级锁(LWLock)是内核内部争用,不算
_LOCK_READING = re.compile(r"(?<!轻量)(?<!轻量级)锁|阻塞|\block|\bblock(?:ed|ing|ers?)\b", re.I)
MIN_TIMEOUT_S, MAX_TIMEOUT_S = 5.0, 60.0
SEED_MISSING = "还差能确证因果的实测（时间吻合、量级、因果链）；确证不了就按潜在根因交，并写明还缺什么"
SEED_TITLE = ("按技能告警挑出的落点，对不上所问现象就把编号换成更对题的实测；"
              "确证不了时整段照抄提交，可补充 app_view / db_mechanism")
# 每次都由 record 自己补的参数,命令里出现就拒(换连接会让台账混进别的实例)
_RESERVED = ("--format", "--session", "-c", "--conn")
# 不放行的参数按原因分;没登记原因的按「现场持续采样」说
_LIVE = "要现场持续采样"
_CALLER_INPUT = "读调用方给的文件或标准输入（读数必须是技能自己从数据库取的）"
_WRITES = "会往文件或别的台账里写"
_EXECUTES = "会真执行这条语句"
STDIN_MAX = 20000                 # 转发给技能的输入块上限(白名单取数的本地 SQL)
STDIN_MISSING = "%s 要在命令末尾接 <<'SQL' 输入块(本地 SQL 写在块里,最后一行单独写 SQL)"
BAN_REASONS: Dict[str, str] = {
    "--window": _LIVE, "--live-sample": _LIVE,
    "--deadlock-log": _CALLER_INPUT, "--sql-stdin": _CALLER_INPUT,
    "--save-html": _WRITES, "--save-evidence": _WRITES, "--export": _WRITES, "--ledger": _WRITES,
    "--analyze": _EXECUTES,
}
LEDGER_FLAG = "--ledger"


class RecordUsageError(ValueError):
    """命令不在白名单、参数不放行:台账不变,退出码 2。"""


class RecordRunError(RuntimeError):
    """技能执行失败、超时或输出解析不了:台账不变,退出码 3。"""


@dataclass(frozen=True)
class SkillSpec:
    entry: str                                   # <技能>/scripts/<entry>
    subcommands: Tuple[str, ...] = ()            # 放行的只读子命令;空 = 技能没有子命令
    banned: Tuple[str, ...] = ()                 # 不放行的参数(现场采样、读调用方输入、写文件、真执行;原因见 BAN_REASONS)
    required: Tuple[Tuple[str, str], ...] = ()   # (必须带的参数, 没带时的提示)
    allowed: Tuple[str, ...] = ()                # 与禁用参数同前缀、但本身放行的参数(整词相等才算)
    pass_ledger: bool = False                    # record 自己补 --ledger <本轮台账>(白名单取数的预算按问题计)
    stdin_flags: Tuple[str, ...] = ()            # 命令里有这些参数(整词相等)时,把 record 收到的输入块转给技能


TOPSQL_SPAN_ONLY = "record 只记 topsql 的时段增量，请带 --from/--to"
# 技能名:省掉前缀的短名按全名记(回显提示一句);认不出的分「白名单里有、但还没有转换规则」与「名字不对或不支持」两种说
SKILL_PREFIX = "gaussdb-"
SHORT_NAME_NOTE = "（命令里写的技能名是 %s，已按 %s 记录；以后请直接写全名）"
NOT_RECORDABLE = ("技能 %s 暂不支持 record（还没有把它的输出记进台账的转换规则）；这个技能可以直接运行看结果，只是读数不进台账。"
                  "可记的技能（写全名）：%s")
UNKNOWN_SKILL = ("认不出技能名 %s：名字可能写错了，或这个技能不支持 record（record 只记只读实测技能）。"
                 "可记的技能（写全名）：%s")

SKILLS: Dict[str, SkillSpec] = {
    "gaussdb-health": SkillSpec("health.py"),
    "gaussdb-memanalyze": SkillSpec("memanalyze.py", ("snapshot", "history")),     # watch 要持续采样
    # 两次现场采样要等;不带 --from 是统计重置以来的累计榜,不对应此刻或所问时段,不能作为已证实实测入账
    "gaussdb-topsql": SkillSpec("topsql.py", banned=("--window", "--live-sample"),
                                required=(("--from", TOPSQL_SPAN_ONLY),)),
    # --deadlock-log 解析调用方给的日志文件或标准输入,不是对库的实测
    "gaussdb-lockwait": SkillSpec("lockwait.py", banned=("--deadlock-log",)),
    # 只放行 collect(snaps 的输出转换不认;render 读证据包与判断文件、--out 写文件)。--save-html / --save-evidence
    # 往参数给的任意路径写;不带它们时证据包与原生报告只落在技能自己的固定目录(状态目录 / 报告目录)。
    # --focus 不改 --format json 的形状(仍是同一份证据包),放行
    "gaussdb-wdr": SkillSpec("wdr.py", ("collect",), banned=("--save-html", "--save-evidence")),
    # --analyze 真执行语句;--sql-stdin 从标准输入读语句(只能按 --sql-id / --pid 取库里的语句)
    "gaussdb-explain": SkillSpec("explain.py", banned=("--sql-stdin", "--analyze")),
    # 另禁 --ledger:sqltune 自己往主诊台账写,与 record 入账重复且绕过 record 的来源前缀
    "gaussdb-sqltune": SkillSpec("sqltune.py", banned=("--sql-stdin", "--analyze", "--ledger")),
    "gaussdb-changes": SkillSpec("changes.py"),
    "gaussdb-waitevent": SkillSpec("waitevent.py"),
    "gaussdb-vacuum": SkillSpec("vacuum.py"),
    "gaussdb-procinfo": SkillSpec("procinfo.py"),
    "gaussdb-slowsql": SkillSpec("slowsql.py", banned=("--export",)),             # --export 导出 CSV 写文件
    # v1.7.1 白名单通用取数:只记 run(search / show / propose 不是实测)。本地 SQL 可写在 --local-sql 参数里,
    # 也可用 --local-sql-stdin 接 <<'SQL' 输入块(record 只为它转发输入块:本地 SQL 是对已取回的行再加工,不是读数);
    # --ledger 由 record 补成本轮台账(预算按问题计,run 不写台账)
    "gaussdb-whitelist": SkillSpec("whitelist.py", ("run",), pass_ledger=True, stdin_flags=("--local-sql-stdin",)),
}
# 只有在 common.skillrecord 登记了转换规则的技能才真正能 record(recordable 取两者交集)。


@dataclass(frozen=True)
class Command:
    skill: str
    args: Tuple[str, ...]
    typed: str = ""                              # 命令里写的是省掉前缀的短名时,记下原样(回显里提示已按全名记录)

    @property
    def label(self) -> str:
        sub = self.args[0] if self.args and SKILLS[self.skill].subcommands else ""
        return ("%s %s" % (self.skill, sub)).strip()

    @property
    def note(self) -> str:
        return SHORT_NAME_NOTE % (self.typed, self.skill) if self.typed and self.typed != self.skill else ""


@dataclass(frozen=True)
class Recorded:
    """一次 record 的结果:新台账、本次追加的条目、可作潜在根因落点的条目、截掉的条数。"""
    ledger: EvidenceLedger
    added: Tuple[EvidenceItem, ...]
    seeds: Tuple[EvidenceItem, ...] = ()
    dropped: int = 0
    severities: Tuple[int, ...] = ()             # 与 added 一一对应:技能判定的严重度(发现 > 0)


def recordable(supported: Sequence[str]) -> List[str]:
    """既在白名单、又有转换规则的技能。"""
    return [name for name in SKILLS if name in set(supported)]


def flag_hit(word: str, names: Sequence[str]) -> str:
    """命令里的一个词命中了哪个参数(返回参数全名,没命中返回空)。argparse 默认认前缀缩写(--dead 就是
    --deadlock-log),所以长参数完全相等或是它的前缀(-- 开头、长度 > 2)都算;短参数连写值(-cfoo、-c=foo)也算。
    负数(位置参数里的 sql_id 可以是负数)不以参数名开头,不会误判。"""
    flag = word.split("=", 1)[0]
    for name in names:
        if name.startswith("--"):
            if flag.startswith("--") and len(flag) > 2 and name.startswith(flag):
                return name
        elif word.startswith(name):
            return name
    return ""


def _check_word(skill: str, spec: SkillSpec, word: str) -> None:
    if word == "--":
        raise RecordUsageError("命令里不能有单独的 --(会让 record 补的参数变成位置参数)")
    reserved = flag_hit(word, _RESERVED + ((LEDGER_FLAG,) if spec.pass_ledger else ()))
    if reserved:
        raise RecordUsageError("参数 %s 由 record 自己补,不要写在命令里" % reserved)
    if word.split("=", 1)[0] in spec.allowed:
        return
    banned = flag_hit(word, spec.banned)
    if banned:
        raise RecordUsageError("%s 的 %s %s,record 不放行" % (skill, banned, BAN_REASONS.get(banned, _LIVE)))


def resolve_skill(name: str, supported: Sequence[str]) -> str:
    """命令里的技能名 → 可记技能的全名;省掉 gaussdb- 前缀的短名补上前缀后可记也认。认不出返回空串。
    只补前缀、不放宽:补全后仍要在可记技能里,参数与子命令照旧逐项核对。"""
    names = recordable(supported)
    for candidate in (name, SKILL_PREFIX + name):
        if candidate in names:
            return candidate
    return ""


def _unknown_skill(name: str, supported: Sequence[str]) -> str:
    names = "、".join(recordable(supported))
    known = next((c for c in (name, SKILL_PREFIX + name) if c in SKILLS), "")
    if known:
        return NOT_RECORDABLE % (known, names)
    return UNKNOWN_SKILL % (name, names)


def parse_command(argv: Sequence[str], supported: Sequence[str]) -> Command:
    words = [str(w) for w in argv if str(w).strip()]
    if not words:
        raise RecordUsageError("record 后面要跟 -- <技能名> <参数…>,可用技能:%s" % "、".join(recordable(supported)))
    typed, args = words[0], tuple(words[1:])
    skill = resolve_skill(typed, supported)
    if not skill:
        raise RecordUsageError(_unknown_skill(typed, supported))
    spec = SKILLS[skill]
    if spec.subcommands and (not args or args[0] not in spec.subcommands):
        raise RecordUsageError("%s 只放行子命令:%s" % (skill, "、".join(spec.subcommands)))
    for word in args:
        _check_word(skill, spec, word)
    flags = {word.split("=", 1)[0] for word in args}
    missing = next((hint for flag, hint in spec.required if flag not in flags), "")
    if missing:
        raise RecordUsageError(missing)
    return Command(skill, args, typed if typed != skill else "")


def build_argv(cmd: Command, skills_dir: pathlib.Path, session: str, ledger_ref: str = "") -> List[str]:
    spec = SKILLS[cmd.skill]
    entry = pathlib.Path(skills_dir) / cmd.skill / "scripts" / spec.entry
    argv = [sys.executable, str(entry), *cmd.args, "--format", "json"]
    argv += [LEDGER_FLAG, ledger_ref] if spec.pass_ledger and ledger_ref else []
    return argv + (["--session", session] if session else [])


def timeout_for(budget_s: float) -> float:
    """技能子进程的超时:截止线剩余时间留 10 秒写结论,最长 60 秒;不够 5 秒返回 0(不执行)。"""
    left = min(MAX_TIMEOUT_S, float(budget_s) - 10.0)
    return left if left >= MIN_TIMEOUT_S else 0.0


def wants_stdin(cmd: Command) -> bool:
    return any(word.split("=", 1)[0] in SKILLS[cmd.skill].stdin_flags for word in cmd.args)


def _read_stdin() -> str:
    if sys.stdin is None or sys.stdin.isatty():
        return ""
    return sys.stdin.read(STDIN_MAX + 1)


def stdin_for(cmd: Command, reader: Callable[[], str]) -> Optional[str]:
    """要转给技能的输入块;这条命令不需要时为 None。需要却没给、或超长时抛 RecordUsageError。"""
    if not wants_stdin(cmd):
        return None
    text = reader() or ""
    flag = next(w.split("=", 1)[0] for w in cmd.args if w.split("=", 1)[0] in SKILLS[cmd.skill].stdin_flags)
    if not text.strip():
        raise RecordUsageError(STDIN_MISSING % flag)
    if len(text) > STDIN_MAX:
        raise RecordUsageError("%s 的输入块超过 %d 字,请精简本地 SQL" % (flag, STDIN_MAX))
    return text


def run_skill(argv: Sequence[str], timeout: float, run: Callable = subprocess.run, stdin_text: Optional[str] = None) -> Any:
    try:
        # 技能不读调用方的标准输入:命令行之外不能给技能喂数据(读数必须是技能自己从数据库取的)。
        # 唯一例外是 SkillSpec.stdin_flags 点名的输入块(白名单取数的本地 SQL:对已取回的行再加工)
        feed = {"stdin": subprocess.DEVNULL} if stdin_text is None else {"input": stdin_text}
        proc = run(list(argv), capture_output=True, text=True, timeout=timeout, **feed)
    except subprocess.TimeoutExpired as exc:
        raise RecordRunError("技能执行超过 %.0f 秒,已中止,台账未改" % timeout) from exc
    except OSError as exc:
        raise RecordRunError("技能启动失败(%s),台账未改" % exc) from exc
    text = (proc.stdout or "").strip()
    try:
        data = json.loads(text)
    except ValueError as exc:
        why = (proc.stderr or text or "没有输出").strip().splitlines()
        raise RecordRunError("技能退出码 %s,输出不是 JSON:%s" % (proc.returncode, why[-1][:200] if why else "")) from exc
    refused = refusal_text(proc.returncode, data)
    if refused:
        raise RecordRunError(refused)
    return data


MAX_PROBLEMS = 5


def refusal_text(code: Any, data: Any) -> str:
    """技能非零退出、输出是 {"error": …, "problems": […]} 时原样转出原因(v1.7.1:白名单取数的次数用完、参数不合规等),
    不再当成「转不成台账条目」—— 模型看不到真实原因,会换写法反复重试。不是这种形状返回空串。"""
    if not code or not isinstance(data, Mapping) or not str(data.get("error") or "").strip():
        return ""
    problems = [str(p).strip() for p in data.get("problems") or () if str(p).strip()][:MAX_PROBLEMS]
    tail = ":" + ";".join(problems) if problems else ""
    return "技能没有执行(退出码 %s):%s%s。台账未改" % (code, str(data["error"]).strip(), tail)


def _item(raw: Mapping[str, Any], label: str) -> EvidenceItem:
    data = {k: v for k, v in raw.items() if k != "id"}
    data["source"] = SOURCE_PREFIX + (str(raw.get("source") or "").strip() or label)
    return EvidenceItem.from_dict(data)


def _severity(raw: Mapping[str, Any]) -> int:
    try:
        return int(raw.get("severity") or 0)
    except (TypeError, ValueError):
        return 0


def _is_seed(raw: Mapping[str, Any], item: EvidenceItem) -> bool:
    """告警及以上、实测且已证实、点名了具体对象。对象只是「实例」的(如连接使用率超过 100%)是现象,
    不是能点名的根因对象,照抄提交会被证据门以没点名具体对象退回,不作落点。"""
    return (_severity(raw) >= SEED_SEVERITY and item.kind == "measured" and item.confirmed and bool(item.objects)
            and str(item.objects[0]).strip() != INSTANCE)


def _accepts_dims(convert: Callable) -> bool:
    try:
        params = inspect.signature(convert).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == "dims" or p.kind is p.VAR_KEYWORD for p in params)


def _in_window(ts: str, window: Mapping[str, Any]) -> bool:
    """台账按时段评估时,落点的时刻要在所问时段里(当前值、取不到时刻的不算);不是时段模式不限。"""
    if (window or {}).get("mode") != "window":
        return True
    try:
        begin, end = (timewin.parse_time(str(window.get(k, ""))[:19], "时间") for k in ("begin", "end"))
    except ValueError:
        return True                                   # 按快照编号评估:判不了时刻,不拦
    try:
        return begin <= timewin.parse_time(str(ts or "")[:19], "时间") <= end
    except ValueError:
        return False


def _on_topic(query_text: str, skill: str, text: str) -> bool:
    """读数与所问现象对题(triage.nextrec.on_topic),外加一条成因关系:锁阻塞是「慢 / 卡住 / 超时」(认不出
    具体现象的一般问题)和「连接被占满」的常见成因 —— 会话堆在持锁的根后面,业务卡住、连接一直不释放。
    所问是这两类时,锁维度的读数(持锁的根、阻塞)也对题;问内存等别的现象不放宽。"""
    from ..triage import nextrec
    if nextrec.on_topic(query_text, skill, text):
        return True
    found = nextrec.symptoms(query_text)
    return (not found or nextrec.CONN in found) and bool(_LOCK_READING.search(text or ""))


def _seeds(ledger: EvidenceLedger, skill: str, kept: Sequence[Mapping[str, Any]],
           added: Sequence[EvidenceItem]) -> Tuple[EvidenceItem, ...]:
    """落点:告警及以上、点名具体对象(不含「实例」)、对题(所问现象)、时刻在所问时段里。"""
    found = [it for raw, it in zip(kept, added) if _is_seed(raw, it) and _in_window(it.ts, ledger.eval_window)
             and _on_topic(ledger.query_text, skill, "%s %s" % (it.category, it.metric))]
    return _one_per_category(found)[:MAX_SEEDS]


def _one_per_category(found: Sequence[EvidenceItem]) -> Tuple[EvidenceItem, ...]:
    """同一维度只留一个落点(kept 已按严重度从高到低排,留下的是该维度最严重的那条),免得几个落点都是同一类读数。"""
    seen: set = set()
    out: List[EvidenceItem] = []
    for it in found:
        if it.category not in seen:
            out.append(it)
            seen = seen | {it.category}
    return tuple(out)


def record(ledger: EvidenceLedger, cmd: Command, payload: Any, convert: Callable[..., List[Dict[str, Any]]],
           dims: Sequence[str] = ()) -> Recorded:
    """技能输出 → 新台账。转换失败抛 RecordRunError(台账不变)。纯函数,不执行技能。"""
    if dims and not _accepts_dims(convert):
        raise RecordUsageError("当前的转换规则不支持 --dims,去掉 --dims 只记概况与发现")
    try:
        rows = convert(cmd.skill, payload, **({"dims": list(dims)} if dims else {}))
    except ValueError as exc:
        raise RecordRunError("技能输出转不成台账条目:%s" % exc) from exc
    ordered = sorted(enumerate(rows), key=lambda kv: (-_severity(kv[1]), kv[0]))   # 发现优先,其余保持原序
    kept = [raw for _, raw in ordered[:MAX_ITEMS]]
    items = [_item(raw, cmd.label) for raw in kept]
    updated = append_items(ledger, items)
    added = updated.items[len(ledger.items):]
    return Recorded(updated, tuple(added), _seeds(ledger, cmd.skill, kept, added), max(0, len(rows) - len(kept)),
                    tuple(_severity(raw) for raw in kept))


def potential_template(seeds: Sequence[EvidenceItem]) -> Dict[str, Any]:
    """落点 → 照抄即可提交的潜在根因判断(对象、数值都取自所引条目)。"""
    roots = [{"id": "RC%d" % i, "title": "%s：%s %s" % (it.objects[0], it.metric, it.value),
              "primary_object": it.objects[0], "evidence_ids": [it.id], "missing": SEED_MISSING}
             for i, it in enumerate(seeds, 1)]
    return {"status": "potential", "root_causes": roots, "actions": []}


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= ECHO_CHARS else text[:ECHO_CHARS] + "…"


def summary_lines(rec: Recorded, cmd: Command, detail: Sequence[str] = ()) -> List[str]:
    """record 的回显。detail:这次没记逐行明细、可用 --dims 点名的维度。命令里写的是短名时,第一行先提示已按全名记录。"""
    note = [cmd.note] if cmd.note else []
    if not rec.added:
        return note + ["%s 没有可记的实测，台账未改。" % cmd.label]
    lines = note + ["已记入台账 %d 条（%s–%s），来源 %s：" % (len(rec.added), rec.added[0].id, rec.added[-1].id,
                                                          cmd.label)]
    shown = [it for i, it in enumerate(rec.added) if i < MAX_ECHO or it in rec.seeds]
    lines += ["- [%s] %s" % (it.id, _clip(it.summary)) for it in shown]
    if len(shown) < len(rec.added):
        lines.append("（其余 %d 条也已记入台账，没有逐条列出；全文用 detail --section evidence 查）"
                     % (len(rec.added) - len(shown)))
        hidden = _hidden_findings(rec, shown)
        if hidden:
            lines.append("（没展开的发现还有：%s）" % "，".join(hidden))
    if rec.dropped:
        lines.append("（另有 %d 条超出单次上限 %d 条没有记）" % (rec.dropped, MAX_ITEMS))
    if detail:
        lines.append("要某一维度的逐行明细，在 record 与 -- 之间加 --dims <维度> 再执行一次（可选：%s）"
                     % "、".join(detail[:MAX_DETAIL_NAMES]))
    if rec.seeds:
        lines.append("可作潜在根因落点的实测：%s" % "、".join("%s（%s）" % (it.id, it.objects[0]) for it in rec.seeds))
    return lines


def _hidden_findings(rec: Recorded, shown: Sequence[EvidenceItem]) -> List[str]:
    """回显没列出的发现(技能判定严重度 > 0)的指标名,最多 MAX_HIDDEN_FINDINGS 个:让模型知道还有哪些告警。"""
    ids = {it.id for it in shown}
    names = [it.metric for it, sev in zip(rec.added, rec.severities) if sev > 0 and it.id not in ids and it.metric]
    return list(dict.fromkeys(names))[:MAX_HIDDEN_FINDINGS]


def _detail_dims(module: Any, skill: str, payload: Any) -> List[str]:
    fn = getattr(module, "detail_dims", None)
    try:
        return [str(name) for name in fn(skill, payload)] if fn else []
    except ValueError:
        return []


def cli(argv: Sequence[str], *, ledger: EvidenceLedger, ledger_ref: str, budget_s: float,
        update: Callable[[Callable[[EvidenceLedger], EvidenceLedger]], Any], skills_dir: pathlib.Path,
        session: str = "", dims: Sequence[str] = (), script_path: str = "",
        run: Callable = subprocess.run, out=None, err=None, stdin_reader: Optional[Callable[[], str]] = None) -> int:
    """diagnose.py record 的主体。update(fn) 在台账锁内对当前台账套用 fn 并落盘(diagnose.update_ledger)。"""
    from .. import skillrecord
    out = out or (lambda s: print(s))
    err = err or (lambda s: print(s, file=sys.stderr))
    words = list(argv)[1:] if list(argv)[:1] == ["--"] else list(argv)
    try:
        cmd = parse_command(words, skillrecord.supported())
        if dims and not _accepts_dims(skillrecord.convert):
            raise RecordUsageError("当前的转换规则不支持 --dims,去掉 --dims 只记概况与发现")
        stdin_text = stdin_for(cmd, stdin_reader or _read_stdin)
    except RecordUsageError as exc:
        err("error: %s" % exc)
        return 2
    timeout = timeout_for(budget_s)
    if not timeout:
        out("已到本轮截止线，record 没有执行，台账未改；请根据台账里已有的实测形成结论。")
        return 4
    box: Dict[str, Recorded] = {}

    def apply(current: EvidenceLedger) -> EvidenceLedger:
        box["rec"] = record(current, cmd, payload, skillrecord.convert, dims)
        return box["rec"].ledger

    try:
        payload = run_skill(build_argv(cmd, skills_dir, session, ledger_ref), timeout, run, stdin_text)
        update(apply)
    except RecordRunError as exc:
        err("error: %s" % exc)
        return 3
    except (OSError, ValueError) as exc:
        err("error: 追加台账失败(%s),台账未改" % exc)
        return 3
    rec = box["rec"]
    out("\n".join(summary_lines(rec, cmd, () if dims else _detail_dims(skillrecord, cmd.skill, payload))))
    if rec.seeds:
        from ..triage.summary import submission_block
        out(submission_block(potential_template(rec.seeds), ledger_ref, session, script_path=script_path,
                             title=SEED_TITLE))
    return 0
