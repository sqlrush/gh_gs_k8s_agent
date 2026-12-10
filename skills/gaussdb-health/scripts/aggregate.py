"""向其他 skill 索取风险 —— **子进程，不是 import**。

同进程 import 走不通：render.py 在 14 个 skill 里出现 13 次，model.py /
collectors.py / report.py / thresholds.py / util.py 也各有 3–4 份。
每个 skill 都 `sys.path.insert(0, 自己的目录)` 然后 `import render` ——
同进程加载两个 skill，`import render` 会解析到最后插入的那个目录，
**拿到别的 skill 的模块，且不报错**。

子进程还带来两个好处：某个 skill 崩了只影响那一格；health 里跑的
与用户单独跑的是同一条代码路径，不会出现「health 说有问题、单独跑看不到」。

**这个模块里最重要的规则**：子 skill 失败必须被记成失败，不能记成
「没查出风险」。两者的区别就是这个模块存在的意义——如果子进程崩了、
超时了、或者吐出来的东西解析不了，而我们返回空 findings 列表，health
会打印一份干净的报告，读者会以为那块没问题。这比 health 直接报错更糟。

**为什么解析 `findings_from_json` 那步用 `except Exception` 兜底，不是
按具体异常类型挨个接**：这是解析一个我们不控制的子进程吐出来的文本的
信任边界。三轮走查已经从「碰巧发现」的方式摸出 `ValueError`（形状不
对）→ `TypeError`（`severity` 是 `null`，`int(None)`）→ `OverflowError`
（`severity` 是 `1e400`，`json.loads` 饱和成 `inf`，`int(inf)`）——没有
理由相信这份清单已经穷尽。这个模块的承诺是「不管子 skill 吐出什么，
health 都能把它记成失败」，不是「这几种已经想到的畸形能接住」；在信任
边界上按类型枚举，意味着承诺只对已经想到的畸形成立，而这恰恰是这个
模块不能有的属性。错误文案里带上异常类型名，是为了不把
`findings_from_json` 自身的编程错误（比如以后重构出来的
`AttributeError`）也误标成「子 skill 数据不对」——运维看到类型名就知道
该往哪查。不捕 `BaseException`：`KeyboardInterrupt` / `SystemExit` 该
往上抛还是要往上抛。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import pathlib
import subprocess
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable, List, Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules（如果以后有的话）
for _anc in _HERE.parents:                      # locate common/（仓库根或安装目录都适用）
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common.access import DEFAULT_SKILL_TIMEOUT_SECONDS  # noqa: E402
from common.finding import findings_from_json  # noqa: E402
from common.grmp import stale  # noqa: E402

# 子进程的墙钟上限 = 语句超时 + 这点余量(起解释器、建连、序列化)。
PROCESS_GRACE_SECONDS = 15

# script_path() 用来定位子 skill 脚本的那一级目录：
# aggregate.py 在 skills/gaussdb-health/scripts/ 下，parents[2] 就是 skills/。
# 仓库里和装好之后是同一层级结构，gaussdb-explain/SKILL.md 引用
# gaussdb-login/scripts/login.py 用的就是这个约定。
_SKILLS_DIR = _HERE.parents[2]

# 能在没有额外输入（sql_id / 目标 SQL / 目标存储过程）的情况下自己查完的子 skill。
# health 汇总时把它们各跑一遍。
SUB_SKILLS: tuple[str, ...] = ("gaussdb-lockwait", "gaussdb-waitevent", "gaussdb-vacuum")

# 逐快照窗口各判一次的子 skill(v1.6.1):waitevent 对最近几个窗口分别判定,--format json 里只有发现、
# 不带窗口标注,并进健康检查的结论表后同一条看起来重复 4–5 行。汇总时按 (code, metric) 合成一条,
# 证据里写明几个窗口越过阈值、从早到晚各是多少(见 collapse_windows)。
PER_WINDOW_SKILLS: frozenset = frozenset({"gaussdb-waitevent"})

# 需要用户指名 SQL / sql_id / 存储过程才能跑的 skill —— health 没有这类输入，
# 跑不了。列出来是为了让 health 的报告明说「这几项没覆盖」，而不是悄悄漏掉。
NEEDS_TARGET: tuple[str, ...] = (
    "gaussdb-explain", "gaussdb-sqltune", "gaussdb-sqlreview",
    "gaussdb-sqlfetch", "gaussdb-proctune",
)


@dataclass(frozen=True)
class SubSkillResult:
    """一次子 skill 子进程调用的结果。

    ok=False 时 findings 必须是空列表、error 必须是非空的、人能看懂的原因——
    "解析不出来"和"没有风险"是两件不同的事，绝不能用同一个空列表表示。
    """
    skill: str
    ok: bool
    findings: list = field(default_factory=list)
    error: str = ""
    # 子 skill 在自己进程里认出的白名单问题(common/grmp/stale,v1.5.9):并进健康检查开头的「白名单没对齐」
    whitelist: list = field(default_factory=list)


def script_path(skill: str) -> pathlib.Path:
    """把 skill 名解析成脚本路径：skills/<skill>/scripts/<去掉前缀的名字>.py。

    仓库里和装好之后是同一层结构，所以这条路径在两边都成立。
    """
    name = skill.replace("gaussdb-", "", 1) + ".py"
    return _SKILLS_DIR / skill / "scripts" / name


# 子 skill 在报错前会打的提示行:不是失败原因,取原因时跳过
_NOTICE_PREFIXES = ("注意：", "注意:", "[warn]", "提示：", "提示:")


def sub_skill_argv(skill: str, conn: str, timeout: Optional[int] = None) -> List[str]:
    """子 skill 的命令行。**只有用户给了 --timeout 才往下传**(2026-12-01 v1.5.5 N4)。

    原先总是拼 `--timeout <默认值>`:经中间件访问时子 skill 的取数层把它当成「用户显式要了超时」,
    每次都打一句「--timeout 不会生效」(common/access.py 只在显式指定时提示)—— 用户什么都没设,
    却每次都看到这句。不传时子 skill 用自己的默认值,与用户单独跑它时完全一样。"""
    argv = [sys.executable, str(script_path(skill)), "-c", conn, "--format", "json"]
    if timeout is not None:
        argv += ["--timeout", str(timeout)]
    return argv


def process_timeout(timeout: Optional[int] = None) -> int:
    """子进程的墙钟上限:用户给了超时按它算,没给按子 skill 的默认语句超时算(与原先一致)。"""
    base = DEFAULT_SKILL_TIMEOUT_SECONDS if timeout is None else timeout
    return base + PROCESS_GRACE_SECONDS


def collapse_windows(findings: list) -> list:
    """同一条发现(code 与 metric 都相同)在多个窗口各出一次时合成一条。

    子 skill 按快照升序逐窗口输出,同组的先后就是窗口的先后。留下最重的那个窗口(一样重取最晚的),
    值与严重度不变;证据末尾补一句各窗口的值。只出现一次的原样保留,位置按每组第一次出现的位置。"""
    groups: dict = {}
    for f in findings:
        groups.setdefault((f.code, f.metric), []).append(f)
    out = []
    for group in groups.values():
        if len(group) == 1:
            out.append(group[0])
            continue
        pick = max(reversed(group), key=lambda f: int(f.severity))   # reversed:一样重时 max 取到最晚的
        note = ("近几个快照窗口里有 %d 个越过阈值（从早到晚依次 %s），这里列的是%s那个窗口"
                % (len(group), "、".join(str(f.value) for f in group),
                   "最近" if pick is group[-1] else "最严重"))
        out.append(replace(pick, evidence="%s；%s" % (pick.evidence, note) if pick.evidence else note))
    return out


def run_sub_skill(skill: str, conn: str, timeout: Optional[int] = None,
                   runner: Optional[Callable[..., Any]] = None) -> SubSkillResult:
    """跑一个子 skill 的脚本，`--format json` 拿结果。

    **绝不 raise**——子 skill 挂了、超时了、吐出来的东西解析不了，都记录成
    ok=False + 一句人能看懂的 error，而不是让异常掀翻整个 health 汇总。

    不传 `env=`，让子进程自然继承 `os.environ`（含中间件令牌）；
    否则子进程一律鉴权失败，看起来像是一堆连不上的假警报。

    timeout:用户给的 --timeout;None = 用户没给,不往下传(见 sub_skill_argv)。
    runner 默认在调用时取 subprocess.run(不在定义时绑死),单测可以整体替换。
    """
    argv = sub_skill_argv(skill, conn, timeout)
    wall = process_timeout(timeout)
    run = runner or subprocess.run

    try:
        proc = run(argv, capture_output=True, text=True, timeout=wall)
    except subprocess.TimeoutExpired:
        return SubSkillResult(skill=skill, ok=False, findings=[],
                               error="超时（%ds）" % (wall - PROCESS_GRACE_SECONDS))
    except Exception as exc:  # 子进程起不来也不能掀翻 health（脚本路径错/权限问题……）
        return SubSkillResult(skill=skill, ok=False, findings=[],
                               error="子进程启动失败：%s" % exc)

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if stderr:
            # 跳过提示行取真正的原因:GRMP 路径上首行常是「注意:…--timeout 不会生效」
            lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
            real = [ln for ln in lines if not ln.startswith(_NOTICE_PREFIXES)]
            reason = (real or lines)[0]
        else:
            reason = "退出码 %d，无 stderr 输出" % proc.returncode
        return SubSkillResult(skill=skill, ok=False, findings=[], error=reason)

    try:
        findings = findings_from_json(proc.stdout)
    except Exception as exc:
        # 刻意用 except Exception，不再枚举具体异常类型：见模块文档字符
        # 串顶部「为什么这里要用 except Exception」那一段。错误文案里带
        # 上异常类型名（%s: %s），是为了把「子 skill 数据烂」和
        # 「findings_from_json 自己有编程错误」区分开——不带类型名的话，
        # 一个本该修代码的 bug 会被误标成「等对方修数据」，排查方向就错了。
        # 不捕 BaseException：KeyboardInterrupt / SystemExit 该往上抛还是
        # 要往上抛，不能被这里吞掉。
        return SubSkillResult(
            skill=skill, ok=False, findings=[],
            error="解析子 skill 输出失败（%s）：%s" % (type(exc).__name__, exc))

    if skill in PER_WINDOW_SKILLS:
        findings = collapse_windows(findings)
    return SubSkillResult(skill=skill, ok=True, findings=findings, error="",
                          whitelist=stale.from_json(proc.stdout))


@dataclass(frozen=True)
class Pending:
    """后台在跑的子 skill(start_all 的返回)。results() 等它们都结束,按 SUB_SKILLS 的顺序给结果。"""
    future: Optional[Future] = None

    def results(self) -> list:
        return self.future.result() if self.future is not None else []


def collect_all(conn: str, timeout: Optional[int] = None) -> list:
    """跑完 SUB_SKILLS 里的每一个,一个失败不影响其它的继续跑;结果按 SUB_SKILLS 的顺序。
    timeout 是用户给的 --timeout;None = 没给,不往子 skill 传(见 sub_skill_argv)。

    **几个子进程同时跑(v1.6.2)。** 原来一个接一个跑完,本地各维度再接着跑;试跑发现备库全量体检
    (取数次数最多的一种)跑一次就要一分多钟,有答题时限时占掉一大半。子进程彼此独立、各连各的(见模块说明),并行不改变任何一个的结果;
    run_sub_skill 绝不 raise,一个失败照旧记成 ok=False、不影响其它的。墙钟约等于最慢的那一路。"""
    if not SUB_SKILLS:
        return []
    with ThreadPoolExecutor(max_workers=len(SUB_SKILLS), thread_name_prefix="sub-skill") as pool:
        futures = [pool.submit(run_sub_skill, skill, conn, timeout) for skill in SUB_SKILLS]
        return [f.result() for f in futures]


def start_all(conn: str, timeout: Optional[int] = None) -> Pending:
    """在后台跑 collect_all,立即返回(health.py 趁这时采本地维度,最后一起汇总)。
    调的是本模块当时的 collect_all —— 单测整体替换它时这里跟着换。"""
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sub-skills")
    future = pool.submit(lambda: collect_all(conn, timeout))
    pool.shutdown(wait=False)
    return Pending(future=future)
