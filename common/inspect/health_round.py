"""日检的健康检查(设计 §3.3 第 1 轮「库内:health 体检 + 首诊全开采集」)。

**为什么要有。** 日检(只给实例、调度平台的例行巡检)要回答「这个库现在健不健康」,答这个问题的实测来自
gaussdb-health 的整体体检:连接、最长事务、缓存命中率、主备延迟、空间,以及复制槽积压、空闲事务这类隐患。
以前 start 第 1 轮只做首诊与平台探查,体检要靠模型自己 `record -- gaussdb-health`;较弱的模型照抄提交块就收尾,
从没跑过体检,复制槽写满磁盘这类隐患整个漏掉,「没查」被说成了「没问题」。所以:

  · 日检的 start 第 1 轮由程序直接跑一次整体体检(与 `record -- gaussdb-health` 同一条命令、同一套转换规则),
    结果追加进台账;时间不够或出错时记进「查不了的部分」(名字 health),不静默;
  · 「健康」的结论必须有体检实测为证(covered):没有时提交块不预填 healthy,render 也拒收 healthy,
    充分性检查把它当缺口、时间够就自动补跑;
  · 关键健康数字(key_items):体检各维度的概况里,连接、最长事务、命中率、主备延迟、空间这几条,
    回执与写作素材按固定顺序列出,正文照写并带编号。

告警、变更类触发不在第 1 轮跑体检:首诊已按告警的现象开了相关几路采集,整份体检的四十来条读数多半与告警无关,
进了台账反倒变成要逐条表态的干扰项;需要时模型照回执自己 record。
"""
from __future__ import annotations

import functools
import json
import pathlib
import re
import subprocess
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from ..evidence import skillrec
from . import fill_eta, probe_plan

SKILL = "gaussdb-health"
SOURCE = skillrec.SOURCE_PREFIX + SKILL          # 台账条目的 source 以它开头(子技能带来的发现带括注)
ROUND_NAME = "健康检查"
UNCHECKED_NAME = "health"
SUMMARY_METRIC = "概况"
MARGIN_S = 2.0                                   # 子进程超时比本路预算少留一点,免得守护线程先超时、子进程还在跑
MAX_KEY_CHARS = 90
# 关键健康数字:(维度, 正文里的叫法)。总览一条就带命中率、连接、最老事务;其余各取该维度的概况
KEY_DIMS: Tuple[Tuple[str, str], ...] = (
    ("Overview", "总览（命中率、连接、最老事务）"),
    ("Connections", "连接"),
    ("Long & Idle Transactions", "最长事务"),
    ("Replication / Standby", "主备延迟"),
    ("Storage Usage", "空间"),
)
NEED_HEALTH = "本次巡检还没有健康检查的实测：「健康」的结论要有体检读数为证"
RECORD_WHY = "日检:健康检查"
REFUSE_HEALTHY = ("证据门退回：%s，不能交 healthy（没查不等于没问题）。先补一次整体体检：\n  %s\n"
                  "补完再跑 check，照它末尾的提交块提交；时间不够补就改交 inconclusive（查不全），"
                  "并在「查不了的部分」写明体检没做成。")
ALREADY_RAN = ("整体体检本次已经跑过（%s–%s 共 %d 条，在台账里），不重复跑。要看某个维度的明细用 detail，"
               "要重看某几个维度带 --include（如 --include repl,xact）。")
_FENCE = re.compile(r"`{3}(?:json)?\s*\n(.*)\n`{3}", re.I | re.S)


class HealthRoundError(RuntimeError):
    """体检没做成(时间不够、技能出错、输出转不成台账条目)。说明写进「查不了的部分」。"""


def command() -> skillrec.Command:
    return skillrec.Command(SKILL, ())


def wanted(trigger: Any, level: str) -> bool:
    """第 1 轮要不要跑体检:只有日检(L0,或没有告警而报文写明日检 / 调度)。"""
    return probe_plan.daily(trigger, level)


def daily_state(state: Mapping[str, Any]) -> bool:
    """按 state.json 判日检(check、submit、render 读的是落盘的状态,不是 Trigger 对象)。"""
    trig = state.get("trigger") if isinstance(state.get("trigger"), Mapping) else {}
    if state.get("level") == "L0":
        return True
    texts = (str(trig.get(k) or "") for k in ("text", "source", "ref"))
    return not trig.get("alert") and any(probe_plan.DAILY_WORDS.search(t) for t in texts)


def skills_dir_of(script_path: str) -> str:
    """技能目录:inspect.py 在 <技能目录>/gaussdb-inspect/scripts/ 下;路径太浅(认不出)为空串。"""
    parents = pathlib.Path(script_path).resolve().parents if script_path else ()
    return str(parents[2]) if len(parents) > 2 else ""


def collect(skills_dir: str, handle: str, budget_s: float, env: Optional[Mapping[str, str]] = None,
            run: Callable = subprocess.run) -> Tuple[Mapping[str, Any], ...]:
    """跑一次整体体检 → 台账条目(字典,还没编号)。时间不够、找不到技能、技能出错、输出不对都抛 HealthRoundError。"""
    timeout = min(skillrec.MAX_TIMEOUT_S, float(budget_s) - MARGIN_S)
    if timeout < skillrec.MIN_TIMEOUT_S:
        raise HealthRoundError("时间不够（剩 %.0f 秒），没有跑" % max(0.0, float(budget_s)))
    argv = skillrec.build_argv(command(), pathlib.Path(skills_dir or "."), handle)
    if not skills_dir or not pathlib.Path(argv[1]).is_file():
        raise HealthRoundError("找不到健康检查脚本（%s）" % (argv[1] if skills_dir else "技能目录未知"))
    runner = functools.partial(run, env=dict(env)) if env is not None else run
    try:
        payload = skillrec.run_skill(argv, timeout, runner)
        from .. import skillrecord
        return tuple(skillrecord.convert(SKILL, payload))
    except (skillrec.RecordRunError, ValueError) as exc:
        raise HealthRoundError(str(exc)) from exc


def apply(ledger: Any, rows: Sequence[Mapping[str, Any]]) -> Tuple[Any, Tuple[str, ...]]:
    """体检条目追加进台账(与 record 同一套:发现优先、最多 skillrec.MAX_ITEMS 条)→ (新台账, 新增编号)。"""
    if not rows:
        return ledger, ()
    rec = skillrec.record(ledger, command(), list(rows), lambda _skill, payload: [dict(r) for r in payload])
    # 体检条目进账后合成「约 N 天写满」(fill_eta;缺数据不记)。它的编号不并进返回值:返回的只该是体检自己的条目
    updated, _eta_ids, _note = fill_eta.record(rec.ledger)
    return updated, tuple(it.id for it in rec.added)


def _is_health(item: Any) -> bool:
    return str(getattr(item, "source", "") or "").startswith(SOURCE) and getattr(item, "kind", "") == "measured"


def covered(ledger: Any) -> bool:
    """台账里有体检实测(start 第 1 轮跑的,或模型 / check 补的 record -- gaussdb-health)。"""
    return any(_is_health(it) for it in getattr(ledger, "items", ()) or ())


def health_ids(ledger: Any) -> Tuple[str, ...]:
    return tuple(it.id for it in ledger.items if _is_health(it))


def key_items(ledger: Any) -> List[Any]:
    """关键健康数字的台账条目,按 KEY_DIMS 的顺序;同一维度有几次体检时取最后一次。没有体检为空。"""
    return key_items_of(ledger.items)


def key_items_of(items: Sequence[Any]) -> List[Any]:
    """同 key_items,从一组台账条目里挑(兜底正文排「已查实」时用)。"""
    latest = {}
    for it in items:
        if _is_health(it) and str(getattr(it, "metric", "")) == SUMMARY_METRIC:
            latest[str(getattr(it, "category", ""))] = it
    return [latest[dim] for dim, _label in KEY_DIMS if dim in latest]


def _clip(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= MAX_KEY_CHARS else text[:MAX_KEY_CHARS - 1] + "…"


def key_lines(ledger: Any) -> List[str]:
    """回执、写作素材用的一行一条:「[E26] 总览（命中率、连接、最老事务）：命中率 96.8%、连接 410/1000……」。"""
    labels = dict(KEY_DIMS)
    return ["[%s] %s：%s" % (it.id, labels.get(it.category, it.category), _clip(it.value)) for it in key_items(ledger)]


def record_command(script_path: str, ledger_path: str, handle: str) -> str:
    """补体检的 record 命令(与回执、check 里别的补采命令同一写法)。"""
    import shlex
    return "python3 %s record --ledger %s --session %s --why %s -- %s" % (
        shlex.quote(script_path), shlex.quote(ledger_path), shlex.quote(handle), shlex.quote(RECORD_WHY), SKILL)


def claims_healthy(text: str) -> bool:
    """判断原文(render 的 --judgment 输入)申报的是不是 healthy。读不懂的交给 render 自己报错,这里不拦。"""
    raw = str(text or "").lstrip("\ufeff").strip()
    fenced = _FENCE.fullmatch(raw)
    try:
        data = json.loads(fenced.group(1) if fenced else raw)
    except ValueError:
        return False
    return isinstance(data, Mapping) and str(data.get("status") or "").strip().lower() == "healthy"


def healthy_refusal(ledger: Any, text: str, script_path: str, ledger_path: str, handle: str) -> str:
    """巡检台账上申报 healthy、台账里却没有体检实测:退回说明;其余为空串(照常交给 render)。"""
    if not getattr(ledger, "is_inspect", False) or covered(ledger) or not claims_healthy(text):
        return ""
    return REFUSE_HEALTHY % (NEED_HEALTH, record_command(script_path, ledger_path, handle))


def full_rerun(skill_argv: Sequence[str]) -> bool:
    """record 的技能参数是不带任何参数的整体体检(gaussdb-health / health)。"""
    words = [str(w) for w in skill_argv if str(w).strip()]
    return words in ([SKILL], [SKILL.split("-", 1)[1]])


def already_ran(ids: Sequence[str]) -> str:
    """start 第 1 轮已跑过整体体检(state.json 的 health_ids)时的回显(不重复跑);没跑过为空串。
    只看 start 跑的那次:模型自己先跑过 --include 的局部体检,再跑整体体检照常放行。"""
    ids = [str(i) for i in ids or () if str(i).strip()]
    return ALREADY_RAN % (ids[0], ids[-1], len(ids)) if ids else ""


__all__ = ["HealthRoundError", "KEY_DIMS", "NEED_HEALTH", "ROUND_NAME", "SKILL", "SOURCE", "UNCHECKED_NAME",
           "already_ran", "apply", "claims_healthy", "collect", "covered", "daily_state", "full_rerun",
           "health_ids", "healthy_refusal", "key_items", "key_lines", "record_command", "skills_dir_of", "wanted"]
