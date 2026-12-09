"""交付清单复核:列出新增、删除、改名的文件各自怎么进交付包,漏登记、残留登记直接报出来。

清单(manifest.py)只要求手工登记 common 文件;技能目录整体随包(tests/、testdata/ 除外),白名单脚本定义按技能
是否引用挑选,其余(测试、模拟组件、镜像与插件、评测、文档)不在交付范围。本脚本按 assemble.select 的实际挑选
结果标注每个文件,再核对:新增的 common 文件恰好一个归属;删除的 common 文件没留在清单里;新增的技能进了某个包。
环境变量、依赖、白名单 DML 的一致性仍由守卫测试(delivery/tests/)核对,两者一起跑:

    python3 delivery/worktree_audit.py && python3 -m pytest -q -p no:cacheprovider delivery/tests
    python3 delivery/worktree_audit.py --base agent-v1.6.0 --require-tracked   # 代码冻结、打标签前复核

不带 --base 时对比 HEAD(未跟踪 + 已暂存 / 未暂存的增删改名)。有问题退出 1。只用标准库。
另列「未提交」:会进交付包或 runtime 镜像(docker/Dockerfile 整目录拷 agent/ 与 docker/opencode-plugins/)却还没进
git 的文件。转化脚本按标签 git archive、正式镜像按标签构建,漏提交的文件两边都不会带上;插件缺一个被 import 的
文件时 opencode 不加载整个插件,而且不留日志。--require-tracked 时这类文件也算错误。
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import importlib.util
import pathlib
import subprocess
import sys
from typing import Dict, List, Optional, Sequence, Tuple

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
COMMON_PREFIX = "agent/common/"
SKILLS_PREFIX = "agent/skills/"
IMAGE_PREFIXES = ("agent/", "docker/opencode-plugins/")              # docker/Dockerfile 整目录拷进镜像的
IMAGE_IGNORED = ("agent/tests/", "agent/grmp_middleware/", "agent/tools/",        # .dockerignore 排除的 agent/ 下条目
                 "agent/deploy.sh", "agent/UPSTREAM", "agent/scripts/kb-e2e.md")  # (单测核对两边一致)
CACHE_DIRS = ("__pycache__", ".ruff_cache", ".pytest_cache")       # .dockerignore 里任意层排除的缓存目录(**/…)


def _load(name: str):
    spec = importlib.util.spec_from_file_location("deliv_audit_" + name, HERE / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_status(raw: str) -> Tuple[List[str], List[str]]:
    """git status --porcelain=v1 -z -uall → (新增, 删除);改名记为新路径新增、旧路径删除。"""
    added, deleted, tokens = [], [], raw.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC":
            added.append(path)
            if code[0] == "R" and i < len(tokens):
                deleted.append(tokens[i])
            i += 1
        elif code == "??" or ("A" in code and "D" not in code):
            added.append(path)
        elif "D" in code and "A" not in code:      # AD:暂存后又删掉,HEAD 与工作区都没有,不算
            deleted.append(path)
    return added, deleted


def parse_diff(raw: str) -> Tuple[List[str], List[str]]:
    """git diff --name-status -z → (新增, 删除);改名同上。"""
    added, deleted, tokens = [], [], raw.split("\0")
    i = 0
    while i < len(tokens) - 1:
        status, path = tokens[i], tokens[i + 1]
        i += 2
        if status[:1] in "RC":
            new = tokens[i] if i < len(tokens) else ""
            i += 1
            added.append(new)
            if status[0] == "R":
                deleted.append(path)
        elif status == "A":
            added.append(path)
        elif status == "D":
            deleted.append(path)
    return added, deleted


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo)] + list(args), capture_output=True, text=True, check=True).stdout


def untracked_paths(repo: pathlib.Path) -> List[str]:
    return [p for p in _git(repo, "ls-files", "-z", "-o", "--exclude-standard").split("\0") if p]


def changed_paths(repo: pathlib.Path, base: Optional[str]) -> Tuple[List[str], List[str]]:
    if not base:
        return parse_status(_git(repo, "status", "--porcelain=v1", "-z", "-uall"))
    added, deleted = parse_diff(_git(repo, "diff", "--name-status", "-z", "-M", base))
    return added + untracked_paths(repo), deleted


def must_commit(untracked: Sequence[str], shipped: Dict[str, List[str]]) -> List[str]:
    """会进交付包或 runtime 镜像、却还没进 git 的文件。"""
    return sorted(p for p in untracked if not any(c in p for c in CACHE_DIRS) and (
        p in shipped or (p.startswith(IMAGE_PREFIXES) and not p.startswith(IMAGE_IGNORED))))


def common_cats(manifest, rel: str) -> List[str]:
    """common 下相对路径按清单模式匹配到的归属(不看文件在不在)。"""
    return [cat for cat, pats in manifest.COMMON.items()
            if any(fnmatch.fnmatchcase(rel, p) if "*" in p else rel == p for p in pats)]


def shipped_map(assemble, manifest, repo: pathlib.Path) -> Dict[str, List[str]]:
    """测试仓库里的相对路径 → 进了哪些包(包名:包内路径)。清单有错时 select 抛 ValueError。"""
    out: Dict[str, List[str]] = collections.defaultdict(list)
    for package in sorted(manifest.PACKAGES):
        for src, dst in assemble.select(manifest, package, repo):
            out[src.resolve().relative_to(repo.resolve()).as_posix()].append("%s:%s" % (package, dst))
    return out


def _unshipped(manifest, repo: pathlib.Path, path: str) -> Tuple[str, Optional[str]]:
    """没进包的新增文件:(去向说明, 错误或 None)。"""
    if path.startswith(COMMON_PREFIX):
        rel = path[len(COMMON_PREFIX):]
        cats = common_cats(manifest, rel)
        if "__pycache__" in rel:
            return "不交付(字节码缓存)", None
        if len(cats) == 1:      # 登记了却没进包:只会是别处的清单错误让装配失败了(错误另报)
            return "登记为 %s(装配失败,包内路径待清单修好后再看)" % cats[0], None
        return "未登记", "common/%s 的归属是 %s,应恰好一个(manifest.py 的 COMMON)" % (rel, cats or "空")
    if path.startswith(SKILLS_PREFIX):
        parts = path[len(SKILLS_PREFIX):].split("/")
        delivered = {s for pkg in manifest.PACKAGES.values() for s in pkg["skills"]}
        if parts[0] in delivered:
            return "不交付(技能里的测试数据 / 缓存)", None
        if (repo / "agent" / "skills" / parts[0] / "SKILL.md").is_file():
            return "未登记", "技能 %s 没进任何包(manifest.py 的 DIAG_SKILLS / KBIMPORT_SKILLS)" % parts[0]
    if path.startswith("agent/scripts/registry/"):
        return "不交付(没有技能引用这条白名单脚本定义)", None
    return "不在交付范围", None


def audit(manifest, repo: pathlib.Path, added: Sequence[str], deleted: Sequence[str],
          shipped: Dict[str, List[str]]) -> Tuple[List[Tuple[str, str, str]], List[str]]:
    rows, errors = [], []
    for path in sorted(set(added)):
        if path in shipped:
            rows.append(("新增", path, "进包 " + ", ".join(shipped[path])))
            continue
        where, err = _unshipped(manifest, repo, path)
        rows.append(("新增", path, where))
        errors += [err] if err else []
    for path in sorted(set(deleted)):
        rel = path[len(COMMON_PREFIX):] if path.startswith(COMMON_PREFIX) else ""
        exact = rel and any(rel in pats for pats in manifest.COMMON.values())
        rows.append(("删除", path, "清单里还登记着" if exact else "已删除"))
        errors += ["common/%s 已删除,manifest.py 的 COMMON 里要同步去掉" % rel] if exact else []
    return rows, errors


def _by_dir(paths: Sequence[str]) -> str:
    counts = collections.Counter("/".join(p.split("/")[:2]) + "/" if p.count("/") > 1 else p for p in paths)
    return ",".join("%s %d 个" % (k, n) for k, n in sorted(counts.items()))


def report(rows: Sequence[Tuple[str, str, str]], errors: Sequence[str], pending: Sequence[str] = ()) -> str:
    """进包与有问题的逐个列出;不在交付范围的、未提交的按目录计数,免得评测与测试文件刷屏。"""
    outside = [path for _, path, where in rows if where == "不在交付范围"]
    lines = ["%s  %s  → %s" % row for row in rows if row[2] != "不在交付范围"]
    if outside:
        lines.append("不在交付范围(测试、模拟组件、镜像与插件、评测、文档):" + _by_dir(outside))
    if pending:
        lines.append("未提交(会进交付包或 runtime 镜像,打标签前必须提交):" + _by_dir(pending))
    lines += ["错误:" + e for e in errors] or ["清单核对通过(环境变量、依赖、白名单 DML 另由 delivery/tests 核对)"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", help="对比的提交或标签(如 agent-v1.6.0);不给时对比 HEAD")
    ap.add_argument("--require-tracked", action="store_true", help="会进交付包或镜像的文件还没进 git 时也算错误")
    args = ap.parse_args(argv)
    assemble = _load("assemble")
    manifest = assemble.load_manifest(HERE / "manifest.py")
    added, deleted = changed_paths(ROOT, args.base)
    try:
        shipped, select_error = shipped_map(assemble, manifest, ROOT), []
    except (ValueError, FileNotFoundError) as exc:
        shipped, select_error = {}, ["装配失败:%s" % exc]
    rows, errors = audit(manifest, ROOT, added, deleted, shipped)
    pending = must_commit(untracked_paths(ROOT), shipped)
    if args.require_tracked and pending:
        errors = errors + ["%d 个会进交付包或镜像的文件还没进 git(见上面「未提交」)" % len(pending)]
    print(report(rows, select_error + errors, pending))
    return 1 if select_error or errors else 0


if __name__ == "__main__":
    sys.exit(main())
