"""扫交付文件里的评测痕迹:回放题号与轨迹名、旧 Harbor 题号、回放场景里的对象名(表、应用、账号、库)。

修复要按「一类问题」做,技能的提示词、代码、模板、插件里不能出现评测题的编号和具体对象 —— 之后要用没见过的新题检验。
本脚本只报不改,命中的行由人判断(多数在注释与文档字符串里,改成按机制描述,来历写「评测试跑发现」即可)。

扫描范围按 delivery/manifest.py 现取,选文件与 assemble.py 同一套规则:两个包的根提示词、登记过的 common 文件、
清单里的技能目录(SKILL_EXCLUDE_DIRS 除外)、包里的 extra 文件、白名单交付文件;另加随镜像走的部分 ——
docker/Dockerfile 里点名的 docker/*.py、docker/opencode-plugins/,以及 agent/scripts/registry/ 下全部脚本定义。
agent/common 下还没登记进清单的文件也扫,行首标「[未登记]」单列(登记后就会进交付)。

对象名每次从 eval/harbor/scenarios 的 world.yaml 现取(带 schema 的表名、应用、账号、库),场景增减不用改本脚本。
不带 schema 的表名只认两段以上的(t_acct_txn),t_order 这种一段的太常见,参考文档的通用例子里也用,只在带 schema 时才算。

用法(在仓库根):python3 delivery/replay_refs.py [仓库根]        有命中退出 1。只用标准库。
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
from typing import Iterable, List, Optional, Sequence, Set, Tuple

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
SCENARIOS = ROOT / "eval" / "harbor" / "scenarios"
BINARY = {".pyc", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".gz", ".zip", ".tar", ".whl", ".so", ".db", ".sqlite"}
GENERIC = {"postgres", "public", "gaussdb", "root"}
UNREG = "[未登记] "

# 前后的边界只认 ASCII(re.ASCII):中文紧挨着写的「按CHG-1的」也要认出来,汉字不算「字母」。
# 回放题号(CHG-1、IO-1 …,前面不能紧挨字母、数字或连字符,免得误中知识库编号 GS-CHG-003;SQL-92 这类标准名不算)、
# 轨迹名(h-CHG-1-v161ws3-k1)与回放题目录名(H-CHG-1)、评测字样
_REPLAY = (r"(?<![\w-])(?!SQL-(?:86|89|92|99)\b)(?:CHG|CON|CPU|IO|LCK|MEM|PRC|REP|SQL|VAC)-\d{1,2}(?![\w-])"
           r"|\b[hH]-[A-Z]+-\d+|v1\d\dws\d|回放评测|评测轨迹")
# 旧 Harbor 题集(eval/harbor/tasks 的 A01…G15、K01…K04、S01,带后缀的如 A15a):「Harbor E04」「Harbor 试跑 A01」
# 「Harbor 试跑缺陷 A」「试跑缺陷 A」;单写「Harbor」也算(交付代码里不该提评测框架,代码标识 harbor_job 是小写,不算)。
# 不带前缀的裸编号(「A12:」)前后不能紧挨字母、数字、点或连字符,免得误中 GS-A12-003、0xA12、x.A12
_HARBOR = (r"Harbor(?:\s*试跑)?(?:\s*缺陷)?(?:\s*[A-Z](?:\d{2}[ab]?)?(?![\w-]))?"
           r"|试跑缺陷\s*[A-Z](?![\w-])"
           r"|(?<![\w.-])[A-GKS]\d{2}[ab]?(?![\w.-])")
MARKS = re.compile(_REPLAY + "|" + _HARBOR, re.ASCII)
_QUALIFIED = re.compile(r"\b[a-z][a-z0-9_]*\.t_[a-z0-9_]+\b", re.ASCII)
_FIELD = re.compile(r"^\s*-?\s*(?:app|user|db):\s*([A-Za-z][\w.-]*)\s*$", re.M)
_APP_KEYS = re.compile(r"\bapp:\s*\{([^}]*)\}")
_DOCKER_PY = re.compile(r"docker/[\w.-]+\.py", re.ASCII)


def scenario_names(root: pathlib.Path = SCENARIOS) -> Set[str]:
    """回放场景里出现的带 schema 表名(连同不带 schema 的表名)、应用、账号、库。"""
    names: Set[str] = set()
    for path in sorted(root.rglob("*.yaml")) if root.is_dir() else ():
        text = path.read_text(encoding="utf-8", errors="replace")
        for qualified in _QUALIFIED.findall(text):
            bare = qualified.split(".", 1)[1]
            names |= {qualified, bare} if bare.count("_") >= 2 else {qualified}
        names |= set(_FIELD.findall(text))
        for keys in _APP_KEYS.findall(text):
            names |= {k.split(":")[0].strip() for k in keys.split(",") if ":" in k}
    return {n for n in names if len(n) > 3 and n not in GENERIC}


def _assemble():
    """按文件载入同目录的 assemble.py(与 checks.py 同一做法,不经 sys.path)。"""
    spec = importlib.util.spec_from_file_location("delivery_replay_refs_assemble", HERE / "assemble.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _text_files(paths: Iterable[pathlib.Path]) -> List[pathlib.Path]:
    return sorted({p for p in paths if p.is_file() and p.suffix not in BINARY and "__pycache__" not in p.parts})


def _image_files(root: pathlib.Path) -> Set[pathlib.Path]:
    """随 runtime 镜像走、不在交付包里的:Dockerfile 点名的 docker/*.py 与 opencode 插件。"""
    dockerfile = root / "docker" / "Dockerfile"
    text = dockerfile.read_text(encoding="utf-8", errors="replace") if dockerfile.is_file() else ""
    plugins = root / "docker" / "opencode-plugins"
    out = {root / rel for rel in _DOCKER_PY.findall(text)}
    return out | ({p for p in plugins.rglob("*") if "node_modules" not in p.parts} if plugins.is_dir() else set())


def _package_files(asm, manifest, root: pathlib.Path, exclude: Set[str]) -> Set[pathlib.Path]:
    agent = root / manifest.SOURCE_ROOT
    out: Set[pathlib.Path] = set()
    for pkg in manifest.PACKAGES.values():
        out.add(agent / pkg["agents_md"])
        out |= {p for skill in pkg["skills"] for p in asm._skill_files(agent, skill, exclude)}
        out |= {root / src for src, _dst, _why in pkg.get("extra", ())}
        if pkg.get("whitelist"):
            wl = root / manifest.WHITELIST_DIR
            out |= set(wl.glob("scripts*.sql")) | {wl / "白名单脚本清单.md"}
    return out


def scope(root: pathlib.Path = ROOT) -> Tuple[List[pathlib.Path], List[pathlib.Path]]:
    """(交付文件, agent/common 下还没登记进清单的文件)。"""
    asm = _assemble()
    manifest = asm.load_manifest(root / "delivery" / "manifest.py")
    agent = root / manifest.SOURCE_ROOT
    exclude = set(manifest.SKILL_EXCLUDE_DIRS)
    owners = {rel: cats for rel, cats in asm.common_owner(manifest, agent).items()
              if not exclude.intersection(pathlib.PurePosixPath(rel).parts)}
    files = {agent / "common" / rel for rel, cats in owners.items() if cats}
    files |= _package_files(asm, manifest, root, exclude) | _image_files(root)
    files |= set((agent / "scripts" / "registry").glob("*/*.yaml"))
    return _text_files(files), _text_files(agent / "common" / rel for rel, cats in owners.items() if not cats)


def scope_files(root: pathlib.Path = ROOT) -> List[pathlib.Path]:
    return scope(root)[0]


def name_pattern(names: Iterable[str]):
    alts = sorted((re.escape(n) for n in names), key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(?:%s)(?![\w-])" % "|".join(alts), re.ASCII) if alts else None


def scan(files: Iterable[pathlib.Path], names: Set[str], root: pathlib.Path = ROOT) -> List[Tuple[str, int, str]]:
    objects = name_pattern(names)
    hits = []
    for path in files:
        for no, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            found = MARKS.findall(line) + (objects.findall(line) if objects else [])
            if found:
                hits.append((path.relative_to(root).as_posix(), no, "、".join(dict.fromkeys(found))))
    return hits


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = pathlib.Path(args[0]).expanduser().resolve() if args else ROOT
    files, unreg = scope(root)
    names = scenario_names(root / "eval" / "harbor" / "scenarios")
    hits = [("", h) for h in scan(files, names, root)] + [(UNREG, h) for h in scan(unreg, names, root)]
    for tag, (rel, no, found) in hits:
        print("%s%s:%d: %s" % (tag, rel, no, found))
    counted = len({rel for _, (rel, _, _) in hits})
    print("交付文件 %d 个、未登记 common 文件 %d 个;%s" % (
        len(files), len(unreg), "评测痕迹 %d 处,%d 个文件" % (len(hits), counted) if hits else "评测痕迹:没有命中"))
    if unreg:
        print("未登记(登记进 manifest.COMMON 后就会进交付):" + "、".join(p.relative_to(root).as_posix() for p in unreg[:20])
              + (" 等" if len(unreg) > 20 else ""))
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
