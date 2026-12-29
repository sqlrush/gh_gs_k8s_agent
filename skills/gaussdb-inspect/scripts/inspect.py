#!/usr/bin/env python3
"""gaussdb-inspect — 巡检编排统一入口(只读):start / check / record / detail / plan-branch / confirm / render /
finish / fallback。

  start     第 0–2 轮:校验触发、并发保护、登录、几路并行取证(日检带整体体检)、拐点定位、建账,输出巡检首诊回执
  check     第 4 轮:充分性检查,不足时程序补调库外接口并给出库内补采命令(最多两轮);末尾附按台账预填好的提交块
  submit    只给出按台账预填好、已在本地过了证据门的提交块(照抄执行即提交);带 --render 时直接按这份预填判断走
            同一条 render(取证截止后巡检插件替模型提交,省掉抄写那一轮;已有结论或预填没过本地核对时退出码 2)
  record / detail / plan-branch / confirm / render
            转交诊断脚本执行(同一套证据台账与证据门);render 强制同行复核,通过后自动 finish;
            巡检台账里没有体检实测时 render 拒收 healthy(没查不等于没问题);start 已跑过整体体检时
            record -- gaussdb-health(不带参数)不重复跑;detail 的证据区块直接读巡检台账,列出全部条目
            (分页,--page / --ids / --source,common/inspect/ledger_view.py),其余区块照旧转交
  record … -- platform <函数名> [--from … --to …]
            按需取平台数据:只放行只读的管控适配函数白名单,记成 api:<登记名> 事实(common/inspect/platform_record.py)
  finish    定级、写 status.json,给出正文最后一行要贴的状态注释
  fallback  超时兜底:标准输出即整份兜底正文(落盘守护进程调用)

巡检会话不直接调诊断技能:子命令由本脚本转交,输出里的诊断脚本路径换成本脚本,巡检的计时、提醒与收尾
都在巡检插件这一侧,不与诊断轮插件的计时互相干扰。
"""
from __future__ import annotations

import os
import sys

# 本脚本与标准库 inspect 同名(对接约定里定了这个入口名):先把脚本所在目录移出 sys.path,
# 否则 dataclasses、argparse 等标准库模块 import inspect 时会导入到本脚本自己
_SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
sys.path[:] = [p for p in sys.path if os.path.realpath(p or os.getcwd()) != _SCRIPT_DIR]

import argparse  # noqa: E402
import pathlib  # noqa: E402
import subprocess  # noqa: E402
from typing import List, Optional, Sequence, Tuple

_HERE = pathlib.Path(__file__).resolve()
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common.inspect import (call_gaps, checkflow, closing, fallback, flow, health_round, judgment_help,  # noqa: E402
                            ledger_view, platform_record, submit_block, workdir)

SKILLS_DIR = _HERE.parents[2]
DIAGNOSE = SKILLS_DIR / "gaussdb-diagnose" / "scripts" / "diagnose.py"
LOGIN = SKILLS_DIR / "gaussdb-login" / "scripts" / "login.py"
FORWARDED = ("record", "detail", "plan-branch", "confirm", "render", "merge-branches")
DIAGNOSE_REL = "gaussdb-diagnose/scripts/diagnose.py"
INSPECT_REL = "gaussdb-inspect/scripts/inspect.py"
RUNTIME_ONLY_ENV = ("GSDB_RENDER_CALL",)      # 诊断轮插件的计时钩子:巡检不走诊断轮
MAX_RAW_BYTES = 64 * 1024


def _rewrite(text: str) -> str:
    """诊断脚本输出里的脚本路径换成本脚本:模型照抄的命令都回到巡检入口。"""
    return (text or "").replace(str(DIAGNOSE), str(_HERE)).replace(DIAGNOSE_REL, INSPECT_REL)


def _child_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in RUNTIME_ONLY_ENV}


def _work_from_env() -> Optional[pathlib.Path]:
    sid = os.environ.get(workdir.ENV_SESSION_ID, "").strip()
    if not sid:
        return None
    try:
        return workdir.work_dir(workdir.work_root(), sid)
    except ValueError:
        return None


def _work(arg: str, ledger_ref: str = "") -> pathlib.Path:
    """工作目录:--work 优先,其次会话环境,再其次 --ledger 指向的台账里的巡检标记。"""
    path = pathlib.Path(arg) if arg else (_work_from_env() or (_ledger_work(ledger_ref) if ledger_ref else None))
    if path is None:
        raise SystemExit("error: 缺少 --work <巡检工作目录>（会话环境里也没有 %s）" % workdir.ENV_SESSION_ID)
    return path


def _emit(code: int, text: str) -> int:
    stream = sys.stdout if code == 0 else sys.stderr
    stream.write(text if text.endswith("\n") else text + "\n")
    stream.flush()
    return code


def _read_raw(use_stdin: bool) -> str:
    raw = os.environ.get(workdir.ENV_TRIGGER_TEXT, "")
    if not raw and use_stdin:
        raw = sys.stdin.read(MAX_RAW_BYTES + 1)
    return raw.strip()


def cmd_start(args: argparse.Namespace) -> int:
    raw = _read_raw(args.stdin)
    rt = flow.Runtime(env=dict(os.environ), login_script=str(LOGIN), script_path=str(_HERE))
    return _emit(*flow.start(raw, rt, given_db=args.database))


def cmd_check(args: argparse.Namespace) -> int:
    return _emit(*checkflow.run(_work(args.work, args.ledger), str(_HERE)))


def cmd_submit(args: argparse.Namespace) -> int:
    work = _work(args.work, args.ledger)
    if getattr(args, "render", False):
        return _prefilled_render(work)
    return _emit(*submit_block.for_work(work, str(_HERE)))


def _prefilled_render(work: pathlib.Path) -> int:
    """submit --render:按台账预填的判断走 render(与模型照抄提交块同一条路:同一证据门、通过后自动 finish)。
    首诊命中的无关先例让第一次只因先例被退回时,原样再交一次(第二次按「与先例的关系尚未核清」核对,同 render 规则)。"""
    argv, judgment, why = submit_block.render_args(work)
    if argv is None:
        return _emit(2, "error: %s" % why)
    ledger_ref = _option(argv, "--ledger")
    waive = bool(_pending_precedents(ledger_ref, judgment))
    code = cmd_forward("render", argv, judgment_text=judgment)
    if code == 2 and waive and not (work / workdir.STATUS_FILE).exists():
        code = cmd_forward("render", argv, judgment_text=judgment)
    return code


def _pending_precedents(ledger_ref: str, judgment: str) -> Tuple[str, ...]:
    import json
    from common.evidence.ledger import load_ledger
    try:
        return submit_block.pending_precedents(load_ledger(ledger_ref), json.loads(judgment))
    except (OSError, ValueError):
        return ()


def cmd_finish(args: argparse.Namespace) -> int:
    return _emit(*closing.finish(_work(args.work, args.ledger)))


def cmd_fallback(args: argparse.Namespace) -> int:
    return _emit(*fallback.run(_work(args.work, args.ledger)))


def _split_why(argv: Sequence[str]) -> Tuple[List[str], str]:
    """record 的 --why <原因>(只在 `--` 之前认):取出来记进 state.json,不转给诊断脚本。"""
    out, why, i = [], "", 0
    items = list(argv)
    while i < len(items):
        if items[i] == "--":
            return out + items[i:], why
        if items[i] == "--why" and i + 1 < len(items):
            why, i = items[i + 1], i + 2
            continue
        if items[i].startswith("--why="):
            why, i = items[i].split("=", 1)[1], i + 1
            continue
        out.append(items[i])
        i += 1
    return out, why


def _option(argv: Sequence[str], name: str) -> str:
    items = list(argv)
    for i, item in enumerate(items):
        if item == "--":
            break
        if item == name and i + 1 < len(items):
            return items[i + 1]
        if item.startswith(name + "="):
            return item.split("=", 1)[1]
    return ""


def _forward(sub: str, argv: Sequence[str], stdin_text: Optional[str] = None) -> Tuple[int, str, str]:
    """转交诊断脚本。stdin_text:本脚本已经读过的标准输入(render 的判断),原样转给子进程。"""
    extra = {"input": stdin_text} if stdin_text is not None else {}
    env = _child_env()
    if sub == "record":
        from common.wl.inspect_scope import RECORD_ENV
        env[RECORD_ENV] = _option(argv, "--ledger")
    proc = subprocess.run([sys.executable, str(DIAGNOSE), sub, *argv], capture_output=True, text=True,
                          env=env, **extra)
    return proc.returncode, _rewrite(proc.stdout), _rewrite(proc.stderr)


def _platform(argv: Sequence[str], ledger_ref: str) -> Tuple[int, str, str]:
    """record -- platform …:在本进程里按需取平台数据(不转诊断脚本)。命令写错时提示写在标准错误。"""
    items = list(argv)
    args = items[items.index("--") + 2:]
    code, text = platform_record.run(ledger_ref, _option(argv, "--session"), args,
                                     _ledger_work(ledger_ref) if ledger_ref else None)
    return (code, text, "") if code == 0 else (code, "", text)


def _skill_argv(argv: Sequence[str]) -> List[str]:
    items = list(argv)
    return items[items.index("--") + 1:] if "--" in items else []


def _health_rerun(argv: Sequence[str], ledger_ref: str) -> str:
    """record -- gaussdb-health(不带参数),而 start 已跑过整体体检:不重复跑,给回显;其余为空串。"""
    if not health_round.full_rerun(_skill_argv(argv)):
        return ""
    work = _ledger_work(ledger_ref) if ledger_ref else None
    try:
        state = workdir.load_state(work) if work is not None else {}
    except (OSError, ValueError):
        return ""
    return health_round.already_ran(state.get("health_ids") or ())


def _read_judgment(argv: Sequence[str], given: Optional[str] = None) -> Tuple[Optional[str], str]:
    """(转给子进程的标准输入, 判断原文)。given:调用方已经备好的判断(submit --render);--judgment 缺省或为 - 时
    读标准输入;是文件时读文件(子进程自己再读)。"""
    if given is not None:
        return given, given
    arg = _option(argv, "--judgment") or "-"
    if arg == "-":
        try:
            text = sys.stdin.read()
        except (OSError, ValueError):
            return None, ""                          # 标准输入读不了:不拦,交给 render 自己读
        return text, text
    try:
        return None, pathlib.Path(arg).read_text(encoding="utf-8")
    except OSError:
        return None, ""                              # 读不到交给 render 自己报错


def _ledger_detail(argv: Sequence[str], ledger_ref: str) -> Optional[Tuple[int, str]]:
    """detail 的证据区块:巡检台账时直接列全部条目(分页);不是巡检台账、读不到时返回 None(交诊断脚本)。"""
    from common.evidence.ledger import load_ledger
    if not ledger_view.wanted(_option(argv, "--section")) or not ledger_ref:
        return None
    try:
        ledger = load_ledger(ledger_ref)
    except (OSError, ValueError):
        return None
    if not getattr(ledger, "is_inspect", False):
        return None
    try:
        return 0, ledger_view.from_argv(ledger, _option(argv, "--page"), _option(argv, "--ids"),
                                        _option(argv, "--source"))
    except ledger_view.ViewError as exc:
        return 2, "error: %s\n" % exc


def _healthy_guard(argv: Sequence[str], ledger_ref: str, given: Optional[str] = None) -> Tuple[Optional[str], str]:
    """(转给子进程的标准输入, 退回说明)。巡检台账里没有体检实测却申报 healthy 时给退回说明。"""
    from common.evidence.ledger import load_ledger
    stdin_text, text = _read_judgment(argv, given)
    try:
        ledger = load_ledger(ledger_ref) if ledger_ref else None
    except (OSError, ValueError):
        ledger = None
    refusal = health_round.healthy_refusal(ledger, text, str(_HERE), ledger_ref, _option(argv, "--session")) \
        if ledger is not None else ""
    return stdin_text, refusal


def _ledger_work(ledger_ref: str) -> Optional[pathlib.Path]:
    """台账巡检标记里的工作目录(record / render 之后更新副本、收尾用)。"""
    from common.evidence.ledger import load_ledger
    try:
        ledger = load_ledger(ledger_ref)
    except (OSError, ValueError):
        return None
    work = str(ledger.inspect.get("work") or "") if ledger.inspect else ""
    return pathlib.Path(work) if work else None


def _print(out: str, err: str) -> None:
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    if err:
        sys.stderr.write(err)
        sys.stderr.flush()


def cmd_forward(sub: str, argv: Sequence[str], judgment_text: Optional[str] = None) -> int:
    if sub == "render" and ("-h" in argv or "--help" in argv):
        return _emit(0, judgment_help.text())          # 巡检档的判断字段与最小样例(诊断的帮助不讲健康问题)
    argv, why = _split_why(argv) if sub == "record" else (list(argv), "")
    if sub == "render" and "--peer-reviewed" not in argv and "--peer-review" not in argv:
        argv = [*argv, "--peer-review"]             # 巡检档强制同行复核(§3.7 第 8 条)
    ledger_ref = _option(argv, "--ledger")
    before = _ledger_ids(ledger_ref) if sub == "record" else ()
    stdin_text = None
    if sub == "render":
        stdin_text, refusal = _healthy_guard(argv, ledger_ref, judgment_text)
        if refusal:
            return _emit(2, refusal)
    rerun = _health_rerun(argv, ledger_ref) if sub == "record" else ""
    if rerun:
        return _emit(0, rerun)
    shown = _ledger_detail(argv, ledger_ref) if sub == "detail" else None
    if shown is not None:
        return _emit(*shown)
    if sub == "record" and platform_record.wanted(argv):
        code, out, err = _platform(argv, ledger_ref)
    else:
        code, out, err = _forward(sub, argv) if stdin_text is None else _forward(sub, argv, stdin_text)
    _print(out, err)
    work = _ledger_work(ledger_ref) if ledger_ref else None
    if work is not None and sub == "record" and not platform_record.wanted(argv):
        _note_call(work, argv, code, err)
    if work is None or code != 0:
        return code
    if sub == "record":
        _note_supplement(work, ledger_ref, before, argv, why)
    if sub == "render":
        fin_code, text = closing.finish(work)
        return _emit(fin_code, text)
    return code


def _ledger_ids(ledger_ref: str) -> Tuple[str, ...]:
    from common.evidence.ledger import load_ledger
    try:
        return tuple(it.id for it in load_ledger(ledger_ref).items)
    except (OSError, ValueError):
        return ()


def _skill_call(argv: Sequence[str]) -> Tuple[str, str]:
    """(技能名, 「技能 子命令」):` -- ` 之后的技能名与紧跟的子命令(紧跟的是选项时只有技能名)。"""
    skill = list(argv[list(argv).index("--") + 1:]) if "--" in argv else []
    if not skill:
        return "", ""
    sub = skill[1] if len(skill) > 1 and not skill[1].startswith("-") else ""
    return skill[0], " ".join(x for x in (skill[0], sub) if x)


def _of_skill(text: object, skill: str) -> bool:
    """未核实项 / 失败说明是这个技能的(「gaussdb-wdr collect」「gaussdb-wdr collect:……」)。"""
    return str(text) == skill or str(text).startswith((skill + " ", skill + ":"))


def _note_call(work: pathlib.Path, argv: Sequence[str], code: int, err: str) -> None:
    """record 转交的技能失败(退出码非 0)记进未核实项与失败说明(收尾按说明分参数不全 / 超时 / 被拒写);
    同一技能后来成功了就撤掉这一条。"""
    skill, name = _skill_call(argv)
    if not skill:
        return
    try:
        state = workdir.load_state(work)
    except (OSError, ValueError):
        return
    unchecked = list(state.get("unchecked") or [])
    errors = list(state.get(call_gaps.ERRORS_KEY) or [])
    if code == 0:
        unchecked = [u for u in unchecked if not _of_skill(u, skill)]
        errors = [e for e in errors if not _of_skill(e, skill)]
    else:
        first = next((ln.strip() for ln in str(err or "").splitlines() if ln.strip()), "退出码 %d" % code)
        first = first[len("error:"):].strip() if first.lower().startswith("error:") else first
        unchecked = list(dict.fromkeys(unchecked + [name]))
        errors = [e for e in errors if not str(e).startswith(name + ":")] + ["%s:%s" % (name, first[:160])]
    try:
        workdir.updated_state(work, unchecked=unchecked, **{call_gaps.ERRORS_KEY: errors})
    except (OSError, ValueError) as exc:
        print("warn: 调用结果没写进巡检状态（%s）" % exc, file=sys.stderr)


def _note_supplement(work: pathlib.Path, ledger_ref: str, before: Sequence[str], argv: Sequence[str],
                     why: str) -> None:
    """自行补采记账(§3.3):命令、原因与新增的证据编号写进 state.json,台账副本同步更新。"""
    added = [i for i in _ledger_ids(ledger_ref) if i not in set(before)]
    skill = list(argv[list(argv).index("--") + 1:]) if "--" in argv else []
    try:
        state = workdir.load_state(work)
        entry = {"skill": " ".join(skill), "why": why or "未写原因", "evidence_ids": added}
        workdir.updated_state(work, supplements=list(state.get("supplements") or []) + [entry])
        workdir.copy_ledger(work, ledger_ref)
    except (OSError, ValueError) as exc:
        print("warn: 补采记录没写进巡检状态（%s）" % exc, file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="inspect.py", description="GaussDB 巡检编排(只读)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start", help="第 0–2 轮取证并输出巡检首诊回执")
    p_start.add_argument("--stdin", action="store_true", help="从标准输入读触发原文(JSON 或一句写明实例的话)")
    p_start.add_argument("--database", default="", help="原文里写的业务库名(照原文抄;原文没写就不带)")
    for name, text in (("check", "充分性检查与定向补采"), ("submit", "给出按台账预填好的提交块"),
                       ("finish", "定级并给出状态注释"), ("fallback", "超时兜底正文")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--work", default="", help="巡检工作目录(缺省按会话环境推算)")
        # 模型常照 record / render 的写法带上这两个:不需要,收下不报错(工作目录按会话环境推算)
        p.add_argument("--session", default="", help="可不写(按会话环境推算)")
        p.add_argument("--ledger", default="", help="可不写(按会话环境推算)")
        if name == "submit":
            p.add_argument("--render", action="store_true",
                           help="直接按预填判断提交(取证截止后巡检插件用;已有结论时不提交)")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in FORWARDED:
        return cmd_forward(argv[0], argv[1:])
    args = build_parser().parse_args(argv)
    dispatch = {"start": cmd_start, "check": cmd_check, "submit": cmd_submit, "finish": cmd_finish,
                "fallback": cmd_fallback}
    try:
        return dispatch[args.cmd](args)
    except (OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
