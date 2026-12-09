"""给各技能的 scripts/ 放内部模块守卫的薄壳(正文在 common/notentry.py),并给内部模块注入守卫。

做法比照 tools/inject_red_lines.py:说明正文只有 common/notentry.py 一份;每个有内部模块的技能,scripts/ 里放一个
逐字节相同的薄壳 notentry.py(下面的 SHELL):守卫要在 import common 之前就能用,薄壳像入口脚本那样往上找到
common/notentry.py、按路径加载后调它的 refuse,找不到时自己说一句、同样退出码 2。薄壳不到 100 个 token、10 行,
低于代码扫描(SonarQube)判重复块的门槛,不会因为每个技能一份而计成重复代码。入口以 SKILL.md 里
`{baseDir}/scripts/X.py` 的写法为准,scripts/ 里其余的 .py 都是内部模块,要在文档字符串(及 from __future__)
之后、其余 import 之前带守卫。SKILL.md 还要有一句「`scripts/` 里只有 `X.py` 是入口,其余……」(在安全红线块、
知识库契约块之外;位置因技能而异,本工具只核对、不代写),列出的入口必须与上面一致。

用法:
    python3 tools/inject_notentry.py            # 同步薄壳、给缺守卫的内部模块注入守卫
    python3 tools/inject_notentry.py --check    # 只核对,有问题退出 1(单测与交付前用)
"""
from __future__ import annotations

import argparse
import ast
import pathlib
import re
import sys
from typing import List, Optional, Sequence

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common import notentry  # noqa: E402

CANON = "common/notentry.py"
ENTRY_REF = re.compile(r"\{baseDir\}/scripts/([\w.-]+\.py)")
SENTENCE = re.compile(r"`scripts/` 里只有(.+?)是入口，其余([^。\n]*)")
_NAME = re.compile(r"`([\w.-]+\.py)`")
_BLOCKS = (re.compile(r"<!-- RED-LINES:BEGIN.*?<!-- RED-LINES:END -->", re.S),
           re.compile(r"<!-- KB-CONTRACT:BEGIN.*?<!-- KB-CONTRACT:END -->", re.S))
_GUARD_LINES = notentry.GUARD.splitlines()

# 各技能 scripts/notentry.py 的全文。改它要同时满足 test_notentry_units 的上限(少于 100 个 token、不超过 10 行)
SHELL = (
    '"""内部模块守卫的薄壳:说明正文在 common/notentry.py(按路径加载,不经 common 包);找不到时只说一句,同样退出码 2。"""\n'
    "import pathlib, runpy, sys\n"
    "def refuse(path):\n"
    "    for d in pathlib.Path(__file__).resolve().parents:\n"
    '        if (d / "common/notentry.py").is_file():\n'
    '            return runpy.run_path(str(d / "common/notentry.py"))["refuse"](path)\n'
    '    print("error: %s 是内部模块,不单独运行:请按 SKILL.md 运行该技能的入口脚本。" % path, file=sys.stderr)\n'
    "    return 2\n"
    'if __name__ == "__main__":\n'
    "    raise SystemExit(refuse(__file__))\n"
)


def skill_dirs(root: pathlib.Path) -> List[pathlib.Path]:
    return sorted(p.parent for p in (root / "skills").glob("gaussdb-*/SKILL.md"))


def declared_entries(skill: pathlib.Path) -> List[str]:
    """SKILL.md 里以 `{baseDir}/scripts/X.py` 写出来的本技能脚本 —— 这就是入口。"""
    return sorted(set(ENTRY_REF.findall((skill / "SKILL.md").read_text(encoding="utf-8"))))


def modules(skill: pathlib.Path) -> List[str]:
    return sorted(p.name for p in (skill / "scripts").glob("*.py") if p.name != notentry.SELF)


def internal_modules(skill: pathlib.Path) -> List[str]:
    entries = set(declared_entries(skill))
    return [m for m in modules(skill) if m not in entries]


def _anchor(tree: ast.Module) -> int:
    """守卫插在哪一行之后:文档字符串与 from __future__ 的最后一行(都没有就是 0,即文件开头)。"""
    end = 0
    for i, node in enumerate(tree.body):
        is_doc = i == 0 and isinstance(node, ast.Expr) and isinstance(getattr(node, "value", None), ast.Constant) \
            and isinstance(node.value.value, str)
        is_future = isinstance(node, ast.ImportFrom) and node.module == "__future__"
        if not (is_doc or is_future):
            break
        end = node.end_lineno or node.lineno
    return end


def _first_after_anchor(tree: ast.Module) -> Optional[ast.stmt]:
    anchor = _anchor(tree)
    return next((n for n in tree.body if n.lineno > anchor), None)


def has_guard(source: str) -> bool:
    """守卫是文档字符串 / from __future__ 之后的第一条语句,且三行与 notentry.GUARD 逐字相同。"""
    node = _first_after_anchor(ast.parse(source))
    if not isinstance(node, ast.If):
        return False
    lines = source.splitlines()[node.lineno - 1:node.lineno - 1 + len(_GUARD_LINES)]
    return lines == _GUARD_LINES and (node.end_lineno or 0) == node.lineno + len(_GUARD_LINES) - 1


def with_guard(source: str) -> str:
    """在文档字符串 / from __future__ 之后插入守卫,前后各空一行;已有守卫原样返回。"""
    if has_guard(source):
        return source
    lines = source.splitlines(keepends=True)
    anchor = _anchor(ast.parse(source))
    head, tail = lines[:anchor], lines[anchor:]
    blanks = 0
    while blanks < len(tail) and not tail[blanks].strip():
        blanks += 1
    gap = tail[:blanks] or ["\n"]          # 守卫之后保留原来的空行数(至少一行),diff 里只多出守卫与它前面一行空行
    sep = ["\n"] if head else []
    return "".join(head + sep + [notentry.GUARD] + (gap if tail[blanks:] else []) + tail[blanks:])


def _outside_blocks(text: str) -> str:
    for block in _BLOCKS:
        text = block.sub("", text)
    return text


def sentence_names(text: str) -> List[tuple]:
    """SKILL.md 里(块外)每一句「`scripts/` 里只有 … 是入口，其余 …」的(入口名, 举例的内部模块名)。"""
    return [(_NAME.findall(m.group(1)), _NAME.findall(m.group(2))) for m in SENTENCE.finditer(_outside_blocks(text))]


def _copy_problems(root: pathlib.Path, skill: pathlib.Path, internal: Sequence[str]) -> List[str]:
    copy = skill / "scripts" / notentry.SELF
    rel = copy.relative_to(root)
    if not internal:
        return ["%s 多余:这个技能没有内部模块" % rel] if copy.exists() else []
    if not copy.is_file():
        return ["%s 缺:有内部模块就要有守卫薄壳" % rel]
    if copy.read_text(encoding="utf-8") != SHELL:
        return ["%s 与 tools/inject_notentry.py 的 SHELL 不一致" % rel]
    return []


def _guard_problems(root: pathlib.Path, skill: pathlib.Path, internal: Sequence[str]) -> List[str]:
    out = []
    scripts = skill / "scripts"
    for name in modules(skill):
        path = scripts / name
        guarded = has_guard(path.read_text(encoding="utf-8"))
        if name in internal and not guarded:
            out.append("%s 是内部模块,缺守卫(或不在文档字符串之后、其余 import 之前)" % path.relative_to(root))
        elif name not in internal and notentry.MARKER in path.read_text(encoding="utf-8"):
            out.append("%s 是 SKILL.md 写的入口,却带了守卫" % path.relative_to(root))
    return out


def _sentence_problems(root: pathlib.Path, skill: pathlib.Path, internal: Sequence[str]) -> List[str]:
    rel = (skill / "SKILL.md").relative_to(root)
    found = sentence_names((skill / "SKILL.md").read_text(encoding="utf-8"))
    if not internal:
        return []
    if len(found) != 1:
        return ["%s 要在安全红线块之外恰好有一句「`scripts/` 里只有 … 是入口，其余…」(现有 %d 句)" % (rel, len(found))]
    names, examples = found[0]
    out = []
    if sorted(names) != declared_entries(skill):
        out.append("%s 那句话列的入口 %s 与命令里写的 %s 不一致" % (rel, sorted(names), declared_entries(skill)))
    out += ["%s 那句话举例的 %s 不是内部模块" % (rel, e) for e in examples if e not in internal]
    return out


def skill_problems(root: pathlib.Path, skill: pathlib.Path) -> List[str]:
    internal = internal_modules(skill)
    missing = [e for e in declared_entries(skill) if not (skill / "scripts" / e).is_file()]
    out = ["%s 写的入口 %s 不存在" % ((skill / "SKILL.md").relative_to(root), e) for e in missing]
    return out + _copy_problems(root, skill, internal) + _guard_problems(root, skill, internal) \
        + _sentence_problems(root, skill, internal)


def check(root: pathlib.Path = ROOT) -> List[str]:
    missing = [] if (root / CANON).is_file() else ["%s 不存在:薄壳找不到说明正文" % CANON]
    return missing + [p for skill in skill_dirs(root) for p in skill_problems(root, skill)]


def inject(root: pathlib.Path = ROOT, only: Sequence[str] = ()) -> List[str]:
    """同步薄壳、注入守卫,返回改过的文件。only 非空时只处理这些技能(目录名)。
    多余的薄壳、SKILL.md 那句话只在 check 里报,不替人删、不替人写。"""
    changed = []
    for skill in skill_dirs(root):
        if only and skill.name not in only:
            continue
        internal = internal_modules(skill)
        copy = skill / "scripts" / notentry.SELF
        if internal and (not copy.is_file() or copy.read_text(encoding="utf-8") != SHELL):
            copy.write_text(SHELL, encoding="utf-8")
            changed.append(str(copy.relative_to(root)))
        for name in internal:
            path = skill / "scripts" / name
            text = path.read_text(encoding="utf-8")
            new = with_guard(text)
            if new != text:
                path.write_text(new, encoding="utf-8")
                changed.append(str(path.relative_to(root)))
    return changed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="只核对,不改文件")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--skill", action="append", default=[], help="只处理这些技能(目录名,可重复;只对注入生效)")
    args = ap.parse_args(argv)
    root = pathlib.Path(args.root)
    if args.check:
        bad = check(root)
        for b in bad:
            print(b)
        print("核对 %s" % ("通过" if not bad else "不通过:%d 处" % len(bad)))
        return 1 if bad else 0
    for path in inject(root, args.skill):
        print("已更新 %s" % path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
