#!/usr/local/bin/python3 -I
"""模型工具的文件作用域。shell 只运行受信技能和受限只读命令；参数从不作为 shell 程序执行。"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import shlex
import sys


IMAGE_SKILLS = Path("/opt/agent/config/opencode/skills")
TOOL_SHELL = "/opt/agent/toolscope.py"
VARS = ("GSDB_SKILLS_DIR", "GSDB_ROOTSPEC_HOME", "GSDB_KB_DIR", "GSDB_KB_INBOX", "GSDB_REPORTS_DIR", "WORKSPACE")
DOCS_DEFAULT = "/workspace"
FILE_FLAGS = {
    "cat": "bEnsTtv", "ls": "1aAdFhiltSr", "head": "nqc", "tail": "nqc", "wc": "clmwL",
    "du": "ahksm", "df": "hikmPT", "stat": "", "file": "bi", "realpath": "e", "basename": "", "dirname": "",
    "diff": "qu", "cd": "", "cut": "", "grep": "EFinHhirsvwxc", "find": "",
}
RELATIVE = re.compile(r"\$(?:\{([A-Z_]+)\}|([A-Z_]+))(?=/|$)")
ENTRY = re.compile(r"gaussdb-[a-z0-9-]+/scripts/[a-zA-Z0-9_]+\.py\Z")
LEDGER = re.compile(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+\.json\Z")
REDIRECT = re.compile(r"\s+(2>\s*/dev/null|2>&1|>\s*/dev/null)\s*$")
# 管道里每一段末尾的错误输出重定向(`cmd 2>&1 | head`、`cmd 2>/dev/null | wc -l`):只认这两种、只在段尾
# (后面紧跟 | ; && 或命令结尾)。命中处先换成占位词再分词 —— 引号里的同样文字分词后原样还回去,不当重定向。
SEGMENT_REDIRECT = re.compile(r"(?<=\s)2>(?:&1|\s*/dev/null)(?=\s*(?:\||;|&&|$))")
_SEGMENT_MARK = "\x00R%d\x00"
_SEGMENT_MARK_RE = re.compile(r"\x00R(\d+)\x00")


ROLE_INSPECT, INSPECT_WORK_VAR, INSPECT_WORK_DEFAULT = "inspect", "INSPECT_WORK", "/var/lib/gsdb/inspect"
ROOTSPEC_SEARCH = "/workspace/search_docs.py"     # 镜像里的根规范检索脚本(知识库不可用或查不到时用)
DIAGNOSE_ENTRY = "gaussdb-diagnose/scripts/diagnose.py"
# 根提示词里写环境变量(由 shell 展开),opencode 按命令原文匹配规则,变量写法与固定路径均限定到技能脚本目录。
# 运行时通过 BASH_ENV 锁定上述路径变量为只读。
SKILLS_VAR, ROOTSPEC_VAR = "GSDB_SKILLS_DIR", "GSDB_ROOTSPEC_HOME"
# 白名单取数(v1.7.1):开关的读法只在技能公共代码 common/wl/settings.py 一处(按文件单独加载这一个模块,只用标准库,
# 不导入技能公共包)。巡检环境(AGENT_ROLE=inspect 或有 INSPECT_HOME)按 GSDB_WL_INSPECT 放行:由 settings 统一判断。
# 巡检执行只准通过 inspect.py record 记账。
WL_SKILL = "gaussdb-whitelist"
WL_ENTRY = WL_SKILL + "/scripts/whitelist.py"
WL_SETTINGS = ("common", "wl", "settings.py")
WL_SUBCOMMANDS = ("search", "show", "run", "propose", "proposals", "doctor")    # 与 common/wl/settings.SUBCOMMANDS 一致
_RECORD_HOSTS = ("diagnose.py", "inspect.py")      # 能用 record 转交技能的入口(主诊;巡检经 inspect.py 转交)
_WL_REPO_SETTINGS = Path(__file__).resolve().parents[1] / "agent" / Path(*WL_SETTINGS)


_PY = ("python3", "python")


def _var_forms(var: str) -> tuple:
    return ("$%s" % var, "${%s}" % var, '"$%s' % var, '"${%s}' % var)


# 纯只读命令(支持常规参数,受下方敏感路径与重定向规则约束)
_READ_ONLY_COMMANDS = (
    "cat", "grep", "head", "tail", "ls", "wc", "cut", "echo", "pwd",
    "df", "du", "free", "find", "cd", "stat", "file", "realpath", "basename",
    "dirname", "which", "diff", "true",
)
# 收紧只读命令的放行规则:对含输出文件或环境变更选项的命令仅放行安全的标准输入/只读形式
_RESTRICTED_READ_ONLY = (
    "sort", "sort -r", "sort -n", "sort -u", "sort -h",
    "sort -rn", "sort -nr", "sort -ru", "sort -ur", "sort -nu", "sort -un",
    "sort -rnu", "sort -nru", "sort -hr", "sort -rh",
    "sort -k ?", "sort -k?", "sort -k ?,?",
    "sort -rn -k ?", "sort -nr -k ?", "sort -n -k ?", "sort -r -k ?",
    "sort -rn -k?", "sort -nr -k?", "sort -n -k?", "sort -r -k?",
    "sort -k ? -n", "sort -k ? -rn", "sort -t ? -k ?", "sort -t ? -k ? -rn", "sort -t ? -k ? -nr",
    "uniq", "uniq -c", "uniq -d", "uniq -u", "uniq -i",
    "uniq -ci", "uniq -ic", "uniq -cd", "uniq -cu", "uniq -c -i", "uniq -i -c",
    "date", "date -u", "date -I", "date -I*", "date +*", "date -u +*",
    # 带引号的格式串:执行层 shlex 后照样认,原生规则缺这几种写法时会拒,报错带出整份规则表
    "date '+*'", 'date "+*"', "date -u '+*'", 'date -u "+*"',
)
# 无害的重定向后缀:丢弃输出或把错误并进标准输出。只给放行过的命令补这几种结尾;一条命令里有两个以上 `>` 一律拒。
_SAFE_REDIRECTS = ("2>/dev/null", "2> /dev/null", "2>&1", ">/dev/null", "> /dev/null")
_BASH_SENSITIVE_DENY = (
    "*/proc/*", "*environ*", "*opencode.json*", "*/data/oc/*", "*/gdaa/key*", "*/credentials/*",
)
_BASH_DENY_FINAL = (
    "*>*>*",            # 多个重定向一律拒
    "*/../../*",        # 限制多层目录穿越
) + _BASH_SENSITIVE_DENY + (
    # 收紧 find 与 date 的非只读参数
    "find *-exec*", "find *-execdir*", "find *-ok*", "find *-delete*", "find *-fprint*", "find *-fls*",
    "date *-s*", "date *--set*", "date *-f*", "date *--file*",
    # 拒绝环境导出与查看命令
    "env", "env *", "printenv", "printenv *", "set", "set *", "export", "export *", "declare *",
)
# heredoc 交给技能脚本(2026-12-01,v1.5.5)。只给 python3 技能脚本放行加引号的标记与安全结尾。
_HEREDOC_MARKS = ("SQL", "JSON", "EOF")
_HEREDOC_TAILS = ("", " 2>&1", " 2>/dev/null")
# heredoc 命令行(标记之前)里出现重定向、多层目录穿越或敏感路径时一律拒
_HEREDOC_HEADER_DENY = ("*>*", "*/../../*") + _BASH_SENSITIVE_DENY


def _skill_script_patterns(skills: str) -> list:
    """固定技能脚本目录放行路径(gaussdb-*/scripts/*.py),区分无引号与双引号变量写法。"""
    unquoted = (skills, str(IMAGE_SKILLS)) + _var_forms(SKILLS_VAR)[:2]
    quoted = _var_forms(SKILLS_VAR)[2:]
    out = []
    for py in _PY:
        for d in unquoted:
            base = "%s %s/gaussdb-*/scripts/*.py" % (py, d)
            out.extend((base, base + " *"))
        for d in quoted:
            base = '%s %s/gaussdb-*/scripts/*.py"' % (py, d)
            out.extend((base, base + " *"))
    return out


def _heredoc_rules(skill_cmds) -> list:
    """技能脚本接加引号 heredoc 的放行,以及把命令行上的重定向、越界与敏感路径拒回去的规则;按顺序追加在全部规则最后。"""
    rules = [("%s <<'%s'%s\n*\n%s" % (cmd, mark, tail, mark), "allow")
             for cmd in skill_cmds if cmd.startswith("python3 ")
             for mark in _HEREDOC_MARKS for tail in _HEREDOC_TAILS]
    for cmd in skill_cmds:
        if cmd.startswith("python3 ") and not cmd.endswith(" *"):
            entry = cmd.replace("gaussdb-*/scripts/*.py", DIAGNOSE_ENTRY)
            rules.extend(("%s *triage *--query-stdin* <<'QUESTION'%s\n*\nQUESTION" % (entry, tail), "allow")
                         for tail in _HEREDOC_TAILS)
    return rules + [(pat + "<<'*", "deny") for pat in _HEREDOC_HEADER_DENY]


def _redirect_forms(pattern: str) -> list:
    """放行规则补安全重定向结尾:`*` 结尾的直接接(星号已含空格);引号格式串结尾的隔一个空格再接。"""
    if pattern.endswith("*"):
        return [pattern + suffix for suffix in _SAFE_REDIRECTS]
    if pattern.endswith(("*'", '*"')):
        return [pattern + " " + suffix for suffix in _SAFE_REDIRECTS]
    return []


def bash_permissions(skills: str) -> dict:
    skill_cmds = _skill_script_patterns(skills)
    allowed = list(skill_cmds)
    search = [ROOTSPEC_SEARCH] + ["%s/search_docs.py" % v for v in _var_forms(ROOTSPEC_VAR)[:2]] \
        + ['%s/search_docs.py"' % v for v in _var_forms(ROOTSPEC_VAR)[2:]]
    allowed += ["%s %s" % (py, s) + tail for py in _PY for s in search for tail in ("", " *")]   # 根规范检索
    allowed += [p for cmd in _READ_ONLY_COMMANDS for p in (cmd, cmd + " *")]
    allowed += list(_RESTRICTED_READ_ONLY)
    bash: dict[str, str] = {"*": "deny"}
    bash.update((p, "allow") for p in allowed)
    bash["*>*"] = "deny"
    bash.update((form, "allow") for p in allowed for form in _redirect_forms(p))
    bash.update((p, "deny") for p in _BASH_DENY_FINAL)
    bash.update(_heredoc_rules(skill_cmds))
    return bash


class ScopeError(ValueError):
    pass


# 白名单取数(v1.7.1)里只放文字的参数:申请的四项说明、SQL、本地 SQL、参数值。不按路径核对(里面常有 /,
# 例如「连接串/口令」、除法);--ledger 仍按台账路径核对
_WL_TEXT_FLAGS = ("--need", "--sql", "--purpose", "--gap", "--decides", "--impact", "--param", "--local-sql")


def _is_symlink(base, value) -> bool:
    """工作区里同名的软链接也按路径核对。值不可能是文件名时(某一段超过文件名长度上限等)文件系统会报错:不算路径。
    v1.7.1 实测:申请的说明文字(中文 100 字以上)直接拿去 is_symlink,报 File name too long,整条命令被当成意外拒掉。"""
    try:
        return (base / value).is_symlink()
    except (OSError, ValueError):
        return False


def _join_continuations(command: str) -> str:
    """输入块之前的续行(行尾反斜杠 + 换行)按 shell 的规矩接成一行;输入块正文不动。"""
    head, newline, rest = command.partition("\n")
    while newline and head.endswith("\\") and not head.endswith("\\\\"):
        nxt, newline, rest = rest.partition("\n")
        head = head[:-1] + nxt
    return head + newline + rest


def inspect_env(env) -> bool:
    return (env.get("AGENT_ROLE") or "").strip() == ROLE_INSPECT or bool((env.get("INSPECT_HOME") or "").strip())


def wl_settings(env):
    """按 common/wl/settings.py 读白名单开关;镜像与源码树都读不到时返回 None(调用方按不放行处理)。"""
    for path in (IMAGE_SKILLS / Path(*WL_SETTINGS), _WL_REPO_SETTINGS):
        if path.is_file():
            spec = importlib.util.spec_from_file_location("gsdb_wl_settings", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module          # dataclass 按模块名找注解所在的模块
            spec.loader.exec_module(module)
            return module.load(env)
    return None


def whitelist_refusal(env, subcommand: str) -> str:
    """巡检环境里白名单技能的某个子命令放不放行:放行返回空串,否则返回原因。诊断环境一律空串(技能自己判)。"""
    if not inspect_env(env):
        return ""
    settings = wl_settings(dict(env, INSPECT_HOME=(env.get("INSPECT_HOME") or "").strip() or "inspect"))
    if settings is None:
        return "巡检环境未启用白名单取数"
    return settings.refusal(subcommand) or ""


def skills_dir(env):
    return (env.get("XDG_CONFIG_HOME") or "/data/config").rstrip("/") + "/opencode/skills"


def directories(env):
    state = Path(env.get("STATE_LOCAL") or "/data/state")
    nas = Path(env.get("NAS_ME") or "/nas/me")
    kb = Path(env.get("GSDB_KB_DIR") or env.get("NAS_KB") or "/nas/kb")
    out = {
        "WORKSPACE": Path(env.get("WORKSPACE") or state / "workspace"),
        "GSDB_KB_DIR": kb, "GSDB_KB_INBOX": Path(env.get("GSDB_KB_INBOX") or kb / "inbox/uploads"),
        "GSDB_REPORTS_DIR": Path(env.get("GSDB_REPORTS_DIR") or nas / "reports"),
        "GSDB_SKILLS_DIR": Path(skills_dir(env)),
        "GSDB_ROOTSPEC_HOME": Path(env.get("GSDB_ROOTSPEC_HOME") or DOCS_DEFAULT),
    }
    # 巡检角色(v1.7.0):巡检编排的工作目录(触发输入、证据台账、状态)只读可见,技能参数可以写 $INSPECT_WORK/…;
    # 写它的只有技能脚本自己(进程内写文件,不经工具),模型的工具照旧只读
    if (env.get("AGENT_ROLE") or "").strip() == ROLE_INSPECT:
        out[INSPECT_WORK_VAR] = Path(env.get(INSPECT_WORK_VAR) or INSPECT_WORK_DEFAULT)
    return out


def read_roots(paths):
    return (paths["WORKSPACE"], paths["GSDB_KB_DIR"], paths["GSDB_KB_INBOX"], paths["GSDB_REPORTS_DIR"],
            paths["GSDB_SKILLS_DIR"], IMAGE_SKILLS, paths["GSDB_ROOTSPEC_HOME"] / "docs") \
        + tuple(paths[k] for k in (INSPECT_WORK_VAR,) if k in paths)


_SENSITIVE_PATH_DENY = (
    "*/proc", "*/proc/*", "*environ*", "*opencode.json*", "*/oc", "*/oc/*",
    "*/gdaa", "*/gdaa/*", "*/credentials", "*/credentials/*",
)


def permissions(env, *, writable, worker):
    paths = directories(env)
    ext = {"*": "deny"}
    # read 匹配相对工作树的文件名；grep/glob 匹配表达式。实际路径统一经 tool-scope 核验。
    read = {"*": "allow", "/*": "deny", "..": "deny", "../*": "deny"}
    for root in read_roots(paths):
        for path in (str(root), os.path.relpath(root, paths["WORKSPACE"])):
            read.update({path: "allow", path + "/*": "allow"})
        ext.update({str(root): "allow", str(root) + "/*": "allow"})
    denied = dict.fromkeys(_SENSITIVE_PATH_DENY, "deny")
    ext.update(denied)
    read.update(denied)
    task = {"*": "deny", worker: "allow"} if worker else "deny"
    return {
        "edit": "allow" if writable else "deny",
        "webfetch": "deny", "websearch": "deny",
        "skill": {"*": "deny", "gaussdb-*": "allow"}, "task": task,
        "read": read, "list": dict(read), "grep": {"*": "allow", **denied}, "glob": {"*": "allow", **denied},
        "external_directory": ext, "bash": bash_permissions(str(paths["GSDB_SKILLS_DIR"])),
    }


def _inside(path, root):
    return path == root or root in path.parents


def protected(path, env):
    config = Path(env.get("OPENCODE_CONFIG") or "/data/oc/opencode.json").resolve()
    discovery = directories(env)["GSDB_SKILLS_DIR"].resolve()
    if _inside(path, config.parent) and not (discovery.parent == config.parent and _inside(path, discovery)):
        return True
    private = (Path("/proc"), Path(env.get("GSDB_HOME") or "/nas/me/gdaa").resolve(),
               Path("/run/credproxy"), Path("/run/sandbox"), Path("/run/gsdb"), Path("/var/run/secrets"))
    return (any(_inside(path, item) for item in private)
            or any(p in (".opencode", ".git") or p in ("opencode.json", "opencode.jsonc") for p in path.parts))


class Scope:
    def __init__(self, env, workdir=None):
        self.env = env
        self.paths = directories(env)
        self.roots = tuple(root.resolve() for root in read_roots(self.paths))
        self.workdir = self.paths["WORKSPACE"].resolve()
        if workdir:
            self.workdir = self.path(workdir)

    def path(self, raw, *, write=False, evidence=""):
        name = str(raw)
        match = RELATIVE.match(name)
        if match:
            key = match.group(1) or match.group(2)
            if key not in self.paths:
                raise ScopeError("目录变量未授权")
            name = str(self.paths[key]) + name[match.end():]
        path = (self.workdir / name).resolve()
        if evidence:
            stores = [Path(self.env.get("GSDB_HOME") or "/nas/me/gdaa") / evidence]
            if evidence == "wdr-evidence":
                stores.append(Path("/tmp") / ("gsdb-wdr-evidence-%d" % os.getuid()))
            for store in stores:
                store = store.parent.resolve() / store.name
                if path.is_relative_to(store) and LEDGER.fullmatch(str(path.relative_to(store))):
                    return path
        roots = self.roots
        if write:
            if self.env.get("AGENT_ROLE") != "kb-import":
                raise ScopeError("诊断角色只读")
            if _inside(path, self.paths["GSDB_SKILLS_DIR"].resolve()) or _inside(path, IMAGE_SKILLS):
                raise ScopeError("预置技能只读")
            roots = tuple(self.paths[k].resolve() for k in ("WORKSPACE", "GSDB_KB_DIR", "GSDB_KB_INBOX"))
        if protected(path, self.env) or not any(_inside(path, root) for root in roots):
            raise ScopeError("路径超出授权目录")
        return path

    def skill(self, raw):
        if raw in (str(self.paths["GSDB_ROOTSPEC_HOME"] / "search_docs.py"), "$GSDB_ROOTSPEC_HOME/search_docs.py",
                    "${GSDB_ROOTSPEC_HOME}/search_docs.py"):
            return self.paths["GSDB_ROOTSPEC_HOME"] / "search_docs.py"
        # 技能入口只从镜像执行。用户态的技能目录是 opencode 的发现/展示目录。
        base = self.paths["GSDB_SKILLS_DIR"].resolve()
        image_path = Path(raw)
        if image_path.is_absolute() and image_path.is_relative_to(IMAGE_SKILLS):
            script = image_path.resolve()
            base = IMAGE_SKILLS
        else:
            script = self.path(raw)
        if not script.is_relative_to(base):
            raise ScopeError("只允许预置技能入口")
        relative = str(script.relative_to(base))
        if not ENTRY.fullmatch(relative):
            raise ScopeError("只允许预置技能入口")
        return IMAGE_SKILLS / relative

    def skill_args(self, script, args):
        checked = []
        last = ""
        text_flags = _WL_TEXT_FLAGS if (script == IMAGE_SKILLS / WL_ENTRY or WL_SKILL in args) else ()
        for arg in args:
            if arg == "environ":
                raise ScopeError("进程环境不在工具作用域内")
            option, sep, val = arg.partition("=") if arg.startswith("--") else ("", "", arg)
            value = val if sep else arg
            # SQL/JSON 正文通过引号或标准输入传递。路径参数保留工作区内的相对写法。
            filearg = (value.startswith(("/", "./", "../", "$", "~")) or "/" in value and not any(c.isspace() for c in value)
                       or value and not value.startswith("-") and _is_symlink(self.workdir, value))
            if filearg and (option if sep else last) in text_flags:
                filearg = False                     # 白名单取数的说明文字、SQL、参数值不是路径(v1.7.1)
            if filearg:
                flag = option if sep else last
                evidence = "evidence" if flag == "--ledger" else ""
                if flag == "--evidence" and script.name == "wdr.py":
                    evidence = "wdr-evidence"
                value = str(self.path(value, evidence=evidence))
                arg = option + "=" + value if sep else value
            checked.append(arg)
            last = arg
        return checked

    def whitelist_gate(self, script, args):
        """巡检环境按 GSDB_WL_INSPECT 拦白名单技能:直接调用看子命令;经 record 转交的只会是 run。"""
        if script == IMAGE_SKILLS / WL_ENTRY:
            sub = next((a for a in args if a in WL_SUBCOMMANDS), "")
        elif script.name in _RECORD_HOSTS and "record" in args and (WL_SKILL in args or "whitelist" in args):
            sub = "run"
        else:
            return
        reason = whitelist_refusal(self.env, sub)
        if reason:
            raise ScopeError(reason)
        if inspect_env(self.env) and sub == "run" and script.name != "inspect.py":
            raise ScopeError("巡检环境请经 inspect.py record 执行白名单取数并记入本轮台账")

    def command(self, words):
        name, args = words[0], words[1:]
        if name in ("python3", "python") and args:
            script = self.skill(args[0])
            self.whitelist_gate(script, args[1:])
            return ["/usr/local/bin/python3", "-E", "-s", str(script), *self.skill_args(script, args[1:])]
        if name in ("true", "pwd", "free") and not args:
            return [name]
        if name == "echo":
            return [name, *(str(self.paths[a[1:]]) if a.startswith("$") and a[1:] in VARS else a for a in args)]
        if name == "which" and args in (["python"], ["python3"]):
            return [name, *args]
        if name == "date" and all(a in ("-u", "-I", "-Iseconds") or a.startswith("+") for a in args):
            return [name, *args]
        if name in ("sort", "uniq", "cut"):
            grammar = {"sort": r"(?:-[rnuh]+|-k[0-9]+(?:,[0-9]+)?|-k [0-9]+(?:,[0-9]+)?|-t .)(?: |$)",
                       "uniq": r"-[cdui]+(?: |$)", "cut": r"(?:-[fcb] ?[0-9,-]+|-d .)(?: |$)"}[name]
            if re.fullmatch("(?:" + grammar + ")*", " ".join(args)):
                return [name, *args]
            raise ScopeError("只允许标准输入与只读选项")
        if name not in FILE_FLAGS:
            raise ScopeError("命令未授权")
        return self.file_command(name, args)

    def file_command(self, name, args):
        out = [name]
        pattern = name == "grep"
        value_for = ""
        for arg in args:
            if value_for:
                if value_for == "n" and not re.fullmatch(r"[0-9]+", arg):
                    raise ScopeError("行数须为数字")
                out.append(arg)
                value_for = ""
            elif name == "find" and arg in ("-type", "-name", "-iname", "-newermt"):
                out.append(arg)
                value_for = "literal"
            elif arg == "--":
                raise ScopeError("请直接给出只读参数或使用内置读取工具")
            elif arg.startswith("-") and arg != "-":
                allowed = FILE_FLAGS[name]
                count = name in ("head", "tail") and re.fullmatch(r"-(?:[nc])?[0-9]+", arg)
                if not count and (not allowed or not re.fullmatch("-[" + allowed + "]+", arg)):
                    raise ScopeError("命令选项未授权")
                if name in ("head", "tail") and arg in ("-c", "-n"):
                    value_for = "n"
                out.append(arg)
            elif pattern:
                out.extend(("-e", arg))
                pattern = False
            elif arg == "-" and name in ("cat", "wc", "head", "tail"):
                out.append(arg)
            else:
                out.append(str(self.path(arg)))
        if value_for or pattern or name == "cd" and len(out) != 2:
            raise ScopeError("缺少参数")
        if name == "cd" and len(out) == 2:
            self.workdir = Path(out[1])
        return out

    def shell(self, command, *, classify=False):
        if len(command.encode()) > 65000:
            raise ScopeError("命令过长")
        # 仅接受技能的单个字面 heredoc；正文中的 SQL 与 JSON 从不重新分词或展开。行尾反斜杠续行先接成一行(v1.7.1)
        first, newline, body = _join_continuations(command).partition("\n")
        simple = re.search(r"\s+<<(SQL|JSON|EOF)\s*$", first)
        if simple and not re.search(r"[\x24`\\<>]", body):
            first = first[:simple.start()] + " <<'" + simple[1] + "'"
        heredoc = re.search(r"\s+<<'(SQL|JSON|EOF|QUESTION)'(?:\s+(2>&1|2>/dev/null))?\s*$", first)
        tail = ""
        if heredoc:
            mark = heredoc[1]
            rows = body.rstrip("\n").split("\n")
            if not newline or not rows or rows[-1] != mark or mark in rows[:-1]:
                raise ScopeError("输入块须以独立标记结束")
            tail = " <<'" + mark + "'\n" + "\n".join(rows)
            first = first[:heredoc.start()] + (" " + heredoc[2] if heredoc[2] else "")
        elif newline and body.strip():
            raise ScopeError("跨行输入请使用技能的引号输入块")
        redirect = REDIRECT.search(first)
        if redirect:
            tail = " " + redirect[1] + tail
            first = first[:redirect.start()]
        parts, words, seg_tail = _segments(first, self.command)
        tail = seg_tail + tail
        if heredoc and (parts or len(words) < 2 or words[0] != "python3" or
                        not self.skill(words[1]).is_relative_to(IMAGE_SKILLS)):
            raise ScopeError("输入块只能交给一个技能")
        if heredoc and heredoc[1] == "QUESTION":
            args = words[2:]
            if (self.skill(words[1]) != IMAGE_SKILLS / DIAGNOSE_ENTRY or "--query-stdin" not in args
                    or "triage" not in args[:args.index("--query-stdin")]):
                raise ScopeError("题面输入块只供主诊 triage --query-stdin 使用")
        return _shell_result(parts, self.command(words), tail, classify)


def _punctuation_error(item):
    """分词后落单的控制符:说清是哪种写法不支持(模型据此改写,而不是以为路径错了)。"""
    if item == "|&":
        return ScopeError("管道请写成「命令 2>&1 | 下一段」，不支持 |&")
    if ">" in item or "<" in item:
        return ScopeError("重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件")
    if item in ("&", "&&&"):
        return ScopeError("不支持后台执行")
    if "(" in item or ")" in item:
        return ScopeError("不支持子 shell")
    return ScopeError("仅允许只读管道或技能输入块")


def _segments(first, command):
    """命令行(已去掉整条末尾的重定向与输入块)→ (前面各段与分隔符, 最后一段的词, 最后一段末尾的重定向)。

    每一段末尾可带 2>&1 或 2>/dev/null(SEGMENT_REDIRECT);其余控制符一律拒。各段都经 command() 校验后重新拼出,
    执行的永远是校验过的形式。
    """
    if "\x00" in first:
        raise ScopeError("命令里有不可见字符")
    found = []

    def mark(m):
        found.append(m.group(0))
        return _SEGMENT_MARK % (len(found) - 1)
    lexer = shlex.shlex(SEGMENT_REDIRECT.sub(mark, first), posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    parts, words, seg_tail = [], [], ""
    for item in lexer:
        whole = _SEGMENT_MARK_RE.fullmatch(item)
        if item in (";", "|", "&&"):
            if not words:
                raise ScopeError("命令不完整")
            parts.extend((shlex.join(command(words)) + seg_tail, item))
            words, seg_tail = [], ""
        elif whole:
            if not words or seg_tail:
                raise ScopeError("重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件")
            seg_tail = " " + re.sub(r"\s+", "", found[int(whole[1])])
        elif seg_tail:
            raise ScopeError("重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件")
        elif item and all(c in ";&|<>()" for c in item):
            raise _punctuation_error(item)
        else:
            words.append(_SEGMENT_MARK_RE.sub(lambda m: found[int(m[1])], item))   # 引号里的同样文字原样还回
    if not words:
        raise ScopeError("命令不完整")
    return parts, words, seg_tail


# diagnose.py record 自己带值的选项;技能名(第一个位置参数)或 `--` 之后全归技能(argparse.REMAINDER)
_RECORD_VALUE_OPTS = ("--session", "--ledger", "--instance-key", "--dims", "--timeout")


def _record_own(args):
    """record 自己的参数:到 `--` 或技能名为止。技能参数里的 --ledger、-h 不算 record 的。"""
    index = 1
    while index < len(args) and args[index] != "--" and args[index].startswith("-"):
        index += 2 if args[index] in _RECORD_VALUE_OPTS else 1
    return args[:index]


def _ledger_arg(args):
    for index in range(len(args) - 1, 0, -1):
        if args[index].startswith("--ledger="):
            return args[index].partition("=")[2]
        if args[index] == "--ledger" and index + 1 < len(args):
            return args[index + 1]
    return ""


def _shell_result(parts, final, tail, classify):
    if classify:
        if not parts and final[:4] == ["/usr/local/bin/python3", "-E", "-s",
                                      str(IMAGE_SKILLS / "gaussdb-changes/scripts/changes.py")]:
            return "changes-environment"
        target = ["/usr/local/bin/python3", "-E", "-s", str(IMAGE_SKILLS / DIAGNOSE_ENTRY)]
        args = final[len(target):]
        if args[:1] == ["--session"]:
            args = args[2:]
        elif args and args[0].startswith("--session="):
            args = args[1:]
        own = _record_own(args) if args[:1] == ["record"] else args   # record:v1.6.1 技能实测记进台账
        if final[:len(target)] == target and own[:1] in (["render"], ["record"]) and any(a in ("-h", "--help") for a in own[1:]):
            return ""  # 只打印用法即退出,不读台账、不提交:按普通只读技能命令执行,不走台账核对
        if not parts and final[:len(target)] == target and own[:1] in (["render"], ["triage"], ["record"]):
            kind = "diagnose-" + own[0]
            ledger = _ledger_arg(own) if own[0] != "triage" else ""
            # render、record 带出台账,插件据此核对本轮首诊
            return kind + "\n" + ledger if ledger else kind
        if not parts and final[:len(target)] == target and args[:1] == ["emergency"] and not tail:
            # 仅返回同一已校验入口与参数的首诊形式；调用方附原题后仍要走常规权限检查。
            prefix = final[len(target):len(final) - len(args)]
            return "diagnose-emergency\n" + shlex.join([
                "python3", target[-1], *prefix, "triage", *args[1:], "--query-stdin",
            ])
        return ""
    return " ".join([*parts, shlex.join(final)]) + tail


# 拒绝时附的一行改写示例:按原因挑(原因是 ScopeError 的固定文字,不含路径与取值)
_REWRITE_HINTS = (
    (("重定向", "管道", "|&", "后台", "子 shell", "不可见字符"),
     "<只读命令或技能入口> 2>&1 | head -n 50（每段末尾可带 2>&1 或 2>/dev/null；不写文件、不开子 shell、不后台执行）"),
    (("路径超出授权目录", "目录变量未授权", "诊断角色只读", "预置技能只读"),
     'cat "$GSDB_SKILLS_DIR/gaussdb-<技能>/SKILL.md" | head -n 50（只读已授权目录里的文件；要落盘的内容交给技能脚本）'),
    (("只允许预置技能入口", "进程环境"),
     'python3 "$GSDB_SKILLS_DIR/gaussdb-<技能>/scripts/<入口>.py" --session <句柄> <参数>'),
    (("输入块",),
     "python3 \"$GSDB_SKILLS_DIR/gaussdb-<技能>/scripts/<入口>.py\" <参数> <<'SQL'（换行写正文，最后一行单独写 SQL）"),
    (("命令未授权", "命令选项未授权", "只允许标准输入与只读选项", "行数须为数字", "只读参数", "缺少参数"),
     "<技能入口> 2>&1 | grep -n <关键字> | head -n 50（只读命令：cat、grep、head、tail、ls、wc、cut、sort、uniq）"),
)
_DEFAULT_HINT = "<只读命令或技能入口> 2>&1 | head -n 50"
# 诊断环境(v1.7.1):想绕开技能自己取数被拒时,指一条正路 —— 技能取不到的数据先在白名单里找只读条目,没有再申请
_WL_HINT_KEYS = ("命令未授权", "只允许预置技能入口")
_WL_HINT = "；技能取不到、又会改变结论的数据，加载 gaussdb-whitelist 在白名单里找只读条目（search → run），白名单也没有就 propose 提交申请"
# 巡检角色(v1.7.0):写判断时被拒(先写文件、输入块写走样、跨行),改写示例直接给 render 的输入块写法 ——
# 判断只能经输入块交给 inspect.py,不能先写文件;check 输出末尾有预填好的提交块。只换提示,权限一点不放宽
_INSPECT_KEYS = ("输入块", "重定向", "跨行输入")
_INSPECT_HINT = ('python3 "$GSDB_SKILLS_DIR/gaussdb-inspect/scripts/inspect.py" render --session <句柄> --ledger <台账> '
                 "--judgment=- <<'JSON'（换行写判断 JSON，最后一行单独写 JSON）。不能先写文件再提交，判断直接写在输入块里；"
                 "check 的输出末尾有预填好的提交块，照抄执行即可")


def rewrite_hint(reason: str, role: str = "") -> str:
    if role == ROLE_INSPECT and any(k in reason for k in _INSPECT_KEYS):
        return _INSPECT_HINT
    hint = next((hint for keys, hint in _REWRITE_HINTS if any(k in reason for k in keys)), _DEFAULT_HINT)
    if role in ("", "runtime") and any(k in reason for k in _WL_HINT_KEYS):
        return hint + _WL_HINT
    return hint


def refusal(reason: str, role: str = "") -> str:
    """拒绝时给模型看的两行:具体原因 + 改写示例(巡检角色写判断被拒时给 render 的写法)。"""
    return "工具权限拒绝：%s。\n改写示例：%s" % (str(reason).rstrip("。"), rewrite_hint(str(reason), role))


def main():
    try:
        if sys.argv[1:2] == ["path"] and len(sys.argv) == 5:
            scope = Scope(os.environ, sys.argv[2])
            print(scope.path(sys.argv[4], write=sys.argv[3] == "write"))
            return 0
        if sys.argv[1:2] == ["check"] and len(sys.argv) == 3:
            Scope(os.environ, sys.argv[2]).shell(sys.stdin.read(65001))
            return 0
        if sys.argv[1:2] == ["classify"] and len(sys.argv) == 3:
            print(Scope(os.environ, sys.argv[2]).shell(sys.stdin.read(65001), classify=True))
            return 0
        if len(sys.argv) != 3 or sys.argv[1] != "-c":
            return 2
        safe = Scope(os.environ, os.getcwd()).shell(sys.argv[2])
        os.execve("/bin/bash", ["bash", "--noprofile", "--norc", "-c", safe],
                  dict(os.environ, PATH="/usr/local/bin:/usr/bin:/bin", BASH_ENV="/opt/agent/readonly-env.sh"))
    except ScopeError as exc:
        print(refusal(str(exc), (os.environ.get("AGENT_ROLE") or "").strip()), file=sys.stderr)
        return 2
    except (ValueError, OSError, KeyError, TypeError, RuntimeError):
        print("工具权限拒绝：请使用已授权目录和只读技能入口。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
