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
import subprocess
import sys
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

from .. import timewin
from ..skillrecord.base import INSTANCE
from .ledger import EvidenceItem, EvidenceLedger, append_items

SOURCE_PREFIX = "record:"
MAX_ITEMS = 40
MAX_SEEDS = 3
MAX_DETAIL_NAMES = 8
MAX_ECHO, ECHO_CHARS = 12, 160          # 回显只列前几条、每条截短;全文在台账里(detail 可查)
SEED_SEVERITY = 2                 # common.finding.Severity.WARN
MIN_TIMEOUT_S, MAX_TIMEOUT_S = 5.0, 60.0
SEED_MISSING = "还差能确证因果的实测（时间吻合、量级、因果链）；确证不了就按潜在根因交，并写明还缺什么"
SEED_TITLE = ("按技能告警挑出的落点，对不上所问现象就把编号换成更对题的实测；"
              "确证不了时整段照抄提交，可补充 app_view / db_mechanism")
# 每次都由 record 自己补的参数,命令里出现就拒(换连接会让台账混进别的实例)
_RESERVED = ("--format", "--session", "-c", "--conn")


class RecordUsageError(ValueError):
    """命令不在白名单、参数不放行:台账不变,退出码 2。"""


class RecordRunError(RuntimeError):
    """技能执行失败、超时或输出解析不了:台账不变,退出码 3。"""


@dataclass(frozen=True)
class SkillSpec:
    entry: str                                   # <技能>/scripts/<entry>
    subcommands: Tuple[str, ...] = ()            # 放行的只读子命令;空 = 技能没有子命令
    banned: Tuple[str, ...] = ()                 # 不放行的参数(长时间现场采样)
    required: Tuple[Tuple[str, str], ...] = ()   # (必须带的参数, 没带时的提示)


TOPSQL_SPAN_ONLY = "record 只记 topsql 的时段增量，请带 --from/--to"

SKILLS: Dict[str, SkillSpec] = {
    "gaussdb-health": SkillSpec("health.py"),
    "gaussdb-memanalyze": SkillSpec("memanalyze.py", ("snapshot", "history")),     # watch 要持续采样
    # 两次现场采样要等;不带 --from 是统计重置以来的累计榜,不对应此刻或所问时段,不能作为已证实实测入账
    "gaussdb-topsql": SkillSpec("topsql.py", banned=("--window", "--live-sample"),
                                required=(("--from", TOPSQL_SPAN_ONLY),)),
}
# gaussdb-lockwait(--deadlock-log 读调用方给的文件或标准输入)与 gaussdb-wdr(collect 的 --save-html /
# --save-evidence 往任意路径写文件)暂不放行:等逐个禁用这些参数并审完再加回。锁链与 WDR 快照对比首诊本身已覆盖。


@dataclass(frozen=True)
class Command:
    skill: str
    args: Tuple[str, ...]

    @property
    def label(self) -> str:
        sub = self.args[0] if self.args and SKILLS[self.skill].subcommands else ""
        return ("%s %s" % (self.skill, sub)).strip()


@dataclass(frozen=True)
class Recorded:
    """一次 record 的结果:新台账、本次追加的条目、可作潜在根因落点的条目、截掉的条数。"""
    ledger: EvidenceLedger
    added: Tuple[EvidenceItem, ...]
    seeds: Tuple[EvidenceItem, ...] = ()
    dropped: int = 0


def recordable(supported: Sequence[str]) -> List[str]:
    """既在白名单、又有转换规则的技能。"""
    return [name for name in SKILLS if name in set(supported)]


def parse_command(argv: Sequence[str], supported: Sequence[str]) -> Command:
    words = [str(w) for w in argv if str(w).strip()]
    if not words:
        raise RecordUsageError("record 后面要跟 -- <技能名> <参数…>,可用技能:%s" % "、".join(recordable(supported)))
    skill, args = words[0], tuple(words[1:])
    if skill not in recordable(supported):
        raise RecordUsageError("技能 %s 不能用 record(可用:%s)" % (skill, "、".join(recordable(supported))))
    spec = SKILLS[skill]
    if spec.subcommands and (not args or args[0] not in spec.subcommands):
        raise RecordUsageError("%s 只放行子命令:%s" % (skill, "、".join(spec.subcommands)))
    for word in args:
        flag = word.split("=", 1)[0]
        if flag in _RESERVED:
            raise RecordUsageError("参数 %s 由 record 自己补,不要写在命令里" % flag)
        if flag in spec.banned:
            raise RecordUsageError("%s 的 %s 要现场持续采样,record 不放行" % (skill, flag))
    flags = {word.split("=", 1)[0] for word in args}
    missing = next((hint for flag, hint in spec.required if flag not in flags), "")
    if missing:
        raise RecordUsageError(missing)
    return Command(skill, args)


def build_argv(cmd: Command, skills_dir: pathlib.Path, session: str) -> List[str]:
    entry = pathlib.Path(skills_dir) / cmd.skill / "scripts" / SKILLS[cmd.skill].entry
    argv = [sys.executable, str(entry), *cmd.args, "--format", "json"]
    return argv + (["--session", session] if session else [])


def timeout_for(budget_s: float) -> float:
    """技能子进程的超时:截止线剩余时间留 10 秒写结论,最长 60 秒;不够 5 秒返回 0(不执行)。"""
    left = min(MAX_TIMEOUT_S, float(budget_s) - 10.0)
    return left if left >= MIN_TIMEOUT_S else 0.0


def run_skill(argv: Sequence[str], timeout: float, run: Callable = subprocess.run) -> Any:
    try:
        # 技能不读调用方的标准输入:命令行之外不能给技能喂数据(读数必须是技能自己从数据库取的)
        proc = run(list(argv), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise RecordRunError("技能执行超过 %.0f 秒,已中止,台账未改" % timeout) from exc
    except OSError as exc:
        raise RecordRunError("技能启动失败(%s),台账未改" % exc) from exc
    text = (proc.stdout or "").strip()
    try:
        return json.loads(text)
    except ValueError as exc:
        why = (proc.stderr or text or "没有输出").strip().splitlines()
        raise RecordRunError("技能退出码 %s,输出不是 JSON:%s" % (proc.returncode, why[-1][:200] if why else "")) from exc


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


def _seeds(ledger: EvidenceLedger, skill: str, kept: Sequence[Mapping[str, Any]],
           added: Sequence[EvidenceItem]) -> Tuple[EvidenceItem, ...]:
    """落点:告警及以上、点名具体对象(不含「实例」)、对题(所问现象)、时刻在所问时段里。"""
    from ..triage import nextrec
    found = [it for raw, it in zip(kept, added) if _is_seed(raw, it) and _in_window(it.ts, ledger.eval_window)
             and nextrec.on_topic(ledger.query_text, skill, "%s %s" % (it.category, it.metric))]
    return tuple(found)[:MAX_SEEDS]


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
    return Recorded(updated, tuple(added), _seeds(ledger, cmd.skill, kept, added), max(0, len(rows) - len(kept)))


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
    """record 的回显。detail:这次没记逐行明细、可用 --dims 点名的维度。"""
    if not rec.added:
        return ["%s 没有可记的实测，台账未改。" % cmd.label]
    lines = ["已记入台账 %d 条（%s–%s），来源 %s：" % (len(rec.added), rec.added[0].id, rec.added[-1].id, cmd.label)]
    shown = [it for i, it in enumerate(rec.added) if i < MAX_ECHO or it in rec.seeds]
    lines += ["- [%s] %s" % (it.id, _clip(it.summary)) for it in shown]
    if len(shown) < len(rec.added):
        lines.append("（其余 %d 条也已记入台账，没有逐条列出；全文用 detail --section evidence 查）"
                     % (len(rec.added) - len(shown)))
    if rec.dropped:
        lines.append("（另有 %d 条超出单次上限 %d 条没有记）" % (rec.dropped, MAX_ITEMS))
    if detail:
        lines.append("要某一维度的逐行明细，在 record 与 -- 之间加 --dims <维度> 再执行一次（可选：%s）"
                     % "、".join(detail[:MAX_DETAIL_NAMES]))
    if rec.seeds:
        lines.append("可作潜在根因落点的实测：%s" % "、".join("%s（%s）" % (it.id, it.objects[0]) for it in rec.seeds))
    return lines


def _detail_dims(module: Any, skill: str, payload: Any) -> List[str]:
    fn = getattr(module, "detail_dims", None)
    try:
        return [str(name) for name in fn(skill, payload)] if fn else []
    except ValueError:
        return []


def cli(argv: Sequence[str], *, ledger: EvidenceLedger, ledger_ref: str, budget_s: float,
        update: Callable[[Callable[[EvidenceLedger], EvidenceLedger]], Any], skills_dir: pathlib.Path,
        session: str = "", dims: Sequence[str] = (), script_path: str = "",
        run: Callable = subprocess.run, out=None, err=None) -> int:
    """diagnose.py record 的主体。update(fn) 在台账锁内对当前台账套用 fn 并落盘(diagnose.update_ledger)。"""
    from .. import skillrecord
    out = out or (lambda s: print(s))
    err = err or (lambda s: print(s, file=sys.stderr))
    words = list(argv)[1:] if list(argv)[:1] == ["--"] else list(argv)
    try:
        cmd = parse_command(words, skillrecord.supported())
        if dims and not _accepts_dims(skillrecord.convert):
            raise RecordUsageError("当前的转换规则不支持 --dims,去掉 --dims 只记概况与发现")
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
        payload = run_skill(build_argv(cmd, skills_dir, session), timeout, run)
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
