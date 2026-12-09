#!/usr/bin/env python3
"""交付范围内的禁用称呼、内部实例代号与内部路径扫描(v1.6.1 发版前加)。

    python3 agent/tools/wording_scan.py                # 在仓库根运行;有命中退出码 1,干净 0
    python3 agent/tools/wording_scan.py --scope        # 只列出扫描范围(文件清单)
    python3 agent/tools/wording_scan.py --summary      # 只按类别、按文件计数
    python3 agent/tools/wording_scan.py --fix dry-run  # 列出自动替换的改前改后(--fix write 写入)

交付物里不能出现「行方 / 贵行 / 贵方」(统一写「本行」;「本行」「行内」照常使用),不能用「客户」称呼本行
(「客户端」是技术术语,不算),也不能出现内部实例代号(测试库别名 og5 / og7 这类)、内部仓库名和测试环境路径。
「部署方」只作提示、不算命中:v1.6.1 冻结前曾把「行方」换成「部署方」,随后口径定为「本行」,提示用来核对有没有漏改。

扫描范围与交付包一致,按 delivery/manifest.py 选,不是按排除法:
  - 两个包 delivery/assemble.py 的 select() 选中的全部文件(技能目录去掉 tests / testdata、common 里登记过的文件、
    AGENTS.md / AGENTS-kb-import.md、白名单脚本定义与 whitelist/ 交付件、根规范检索脚本);
  - docker/Dockerfile 里 COPY 进镜像的 docker/ 文件;
  - agent/scripts/registry/ 整个目录:install-opencode.sh 整目录拷进镜像,没有技能引用的定义也在镜像里;
  - 生成补充说明.md 的 delivery/manifest.py、delivery/supplement.py;
  - docs/delivery/ 下当前版本的修改说明;
  - 离线包 *-k8s.tar.gz 里给运维和本行看的 k8s/ 与 docs/(照 scripts/package-images.sh 的 tar 命令取,
    含 k8s/release/changes.yaml、版本说明、各手册与对接清单)。
历次已交付的白名单增量(scripts-delta-*.sql 里除最新一份以外的)已经交给中间件团队,不回头改,也不扫。
知识库数据字段名、代码标识符里确实要保留的,登记到 KEEP(写明原因),不在扫描结果里出现。
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import importlib.util
import pathlib
import re
import shlex
import sys
from typing import Dict, Iterable, List, NamedTuple, Set

ROOT = pathlib.Path(__file__).resolve().parents[2]
RELEASE_NOTES = ("docs/delivery/v1.6.1-修改说明.md",)
SUPPLEMENT_SOURCES = ("delivery/manifest.py", "delivery/supplement.py")
DOCKERFILE = "docker/Dockerfile"
PACKAGE_SCRIPT = "scripts/package-images.sh"   # 离线包 *-k8s.tar.gz 的打包命令
IMAGE_REGISTRY = "agent/scripts/registry"      # install-opencode.sh 用 cp -R 整目录装进镜像

# (类别, 正则)。「执行方式 / 执行方向」这类词里的「行方」不是称呼
RULES = (
    ("称呼", re.compile(r"(?<!执)行方(?![式向法案面])|贵行|贵方|客户(?!端)")),
    ("内部实例代号", re.compile(r"(?<![A-Za-z0-9_])og[0-9]+(?![A-Za-z0-9_])")),
    ("内部路径", re.compile(r"/Users/sqlrush|/workspace/sqlrush|gh_agent_k8s|gh_skill|p2venv|~/\.deploy-doc|docs/test/")),
)
HINTS = (("提示", re.compile(r"部署方(?!式)")),)      # 只提示,不影响退出码

# 确认要保留的命中:(相对仓库根的路径, 命中行里要出现的片段, 原因)
_LOCAL_ALIAS_REASON = ("本地 mock 的实例别名,本地验收清单(acceptance/run.example.yaml 的 instance / alias)按这个名字找实例,"
                       "两边互相引用,改名会让本地验收跑不起来;下个版本两边一起换成中性名字")
KEEP = (
    ("delivery/manifest.py", 'TEST_REPO = "gh_agent_k8s"', "测试仓库名,故意写进补充说明与 .delivery.json 作追溯,历次交付都有"),
    ("k8s/local/configmap-agent-local.yaml", "10.0.0.9→og5", _LOCAL_ALIAS_REASON),
    ("k8s/local/configmap-agent-local.yaml", "og5=10.0.0.9/postgres", _LOCAL_ALIAS_REASON),
)


class Hit(NamedTuple):
    path: str
    line: int
    rule: str
    word: str
    context: str


def _load(name: str):
    spec = importlib.util.spec_from_file_location("wording_scan_%s" % name, ROOT / "delivery" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _docker_files(root: pathlib.Path) -> Set[pathlib.Path]:
    """Dockerfile 里 COPY 进镜像的 docker/ 文件(--from 的多阶段拷贝不算)。"""
    out: Set[pathlib.Path] = set()
    for line in (root / DOCKERFILE).read_text(encoding="utf-8").splitlines():
        if not line.startswith("COPY ") or "--from" in line:
            continue
        for src in shlex.split(line)[1:-1]:
            if not src.startswith("docker/"):
                continue
            p = root / src
            out |= {q for q in p.rglob("*") if q.is_file()} if p.is_dir() else {p}
    return out


def _image_registry_files(root: pathlib.Path) -> Set[pathlib.Path]:
    """白名单脚本定义目录整个进镜像(不只是技能引用到的那些),注释里的措辞同样会交出去。"""
    return {q for q in (root / IMAGE_REGISTRY).rglob("*") if q.is_file()}


def _offline_package_files(root: pathlib.Path) -> Set[pathlib.Path]:
    """离线包 *-k8s.tar.gz 里的文件:照 scripts/package-images.sh 那条 tar 命令取(k8s/ 与 docs/,去掉 --exclude 的)。"""
    text = (root / PACKAGE_SCRIPT).read_text(encoding="utf-8")
    cmd = text[text.index("tar czf"):]
    cmd = cmd[:cmd.index("\n", cmd.index(" k8s docs"))]
    excludes = re.findall(r"--exclude='([^']+)'", cmd)
    out: Set[pathlib.Path] = set()
    for top in ("k8s", "docs"):
        for q in (root / top).rglob("*"):
            rel = q.relative_to(root).as_posix()
            if q.is_file() and not any(fnmatch.fnmatch(rel, e) or rel.startswith(e.rstrip("/") + "/")
                                       or fnmatch.fnmatch(q.name, e) for e in excludes):
                out.add(q)
    return out


def _delivered_deltas(files: Set[pathlib.Path]) -> Set[pathlib.Path]:
    """历次已交付的白名单增量:不回头改,不扫。只有最新的一份(按文件名里的日期)是本版新增的。"""
    deltas = sorted(p for p in files if p.name.startswith("scripts-delta-") and p.suffix == ".sql")
    return set(deltas[:-1])


def scope(root: pathlib.Path = ROOT, offline: bool = True) -> List[pathlib.Path]:
    manifest, assemble = _load("manifest"), _load("assemble")
    files: Set[pathlib.Path] = set()
    for package in manifest.PACKAGES:
        files |= {pathlib.Path(src) for src, _ in assemble.select(manifest, package, root)}
    files |= _docker_files(root)
    files |= _image_registry_files(root)
    files |= {root / p for p in RELEASE_NOTES + SUPPLEMENT_SOURCES}
    if offline:
        files |= _offline_package_files(root)
    files -= _delivered_deltas(files)
    return sorted(p.resolve() for p in files if "__pycache__" not in p.parts)


def _kept(rel: str, line_text: str) -> bool:
    return any(rel == path and frag in line_text for path, frag, _ in KEEP)


def scan_text(rel: str, text: str, rules=RULES) -> Iterable[Hit]:
    lines = text.splitlines()
    for rule, pat in rules:
        for m in pat.finditer(text):
            n = text.count("\n", 0, m.start()) + 1
            line_text = lines[n - 1] if n <= len(lines) else ""
            if not _kept(rel, line_text):
                yield Hit(rel, n, rule, m.group(0), line_text.strip()[:120])


def scan(root: pathlib.Path = ROOT, rules=RULES) -> List[Hit]:
    hits: List[Hit] = []
    for p in scope(root):
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        hits.extend(scan_text(p.relative_to(root.resolve()).as_posix(), text, rules))
    return sorted(hits)


# --fix 的替换(冻结后补扫用):称呼统一成「本行」;示例别名 og5 换成 db01;注释里的测试实例换成版本号。
_B, _E = r"(?<![A-Za-z0-9_])", r"(?![A-Za-z0-9_])"
FIXES = tuple((re.compile(a), b) for a, b in (
    (r"(?<!执)行方(?![式向法案面])|贵行|贵方", "本行"),
    (_B + r"og5\s*[(（]\s*(?:openGauss )?5\.0\.3\s*[)）]|" + _B + r"og5 5\.0\.3", "openGauss 5.0.3"),
    (_B + r"og7\s*[(（]\s*(?:openGauss )?7\.0\.0\s*[)）]|" + _B + r"og7 7\.0\.0", "openGauss 7.0.0"),
    (r"(「|alias |如 |实例 |别名[(（]|登记了 |--alias=)og5" + _E, r"\1db01"),
    (_B + r"og5" + _E, "openGauss 5.0.3"),
    (_B + r"og7" + _E, "openGauss 7.0.0"),
))


def fixed(text: str) -> str:
    for pat, rep in FIXES:
        text = pat.sub(rep, text)
    return text


def fix(root: pathlib.Path = ROOT, write: bool = False) -> List[str]:
    """按 FIXES 替换;write=False 只列出「文件:行号 改前 → 改后」。写入前一刻重新读盘,只改有变化的文件。
    读不通的地方仍要人工按语义微调;内部路径不自动改。"""
    out: List[str] = []
    for p in scope(root):
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError):
            continue
        new = fixed(text)
        if new == text:
            continue
        rel = p.relative_to(root.resolve()).as_posix()
        for n, (a, b) in enumerate(zip(text.split("\n"), new.split("\n")), 1):
            if a != b:
                out.append("%s:%d\n  - %s\n  + %s" % (rel, n, a.strip()[:160], b.strip()[:160]))
        if write:
            p.write_text(new, encoding="utf-8")
    return out


def summary(hits: List[Hit]) -> List[str]:
    by_rule: Dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for h in hits:
        by_rule[h.rule][h.path] += 1
    out = []
    for rule, files in sorted(by_rule.items()):
        out.append("%s:%d 处,%d 个文件" % (rule, sum(files.values()), len(files)))
        out += ["  %4d  %s" % (n, f) for f, n in files.most_common()]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="交付范围内的禁用称呼 / 内部实例代号 / 内部路径扫描")
    ap.add_argument("--scope", action="store_true", help="只列出扫描范围")
    ap.add_argument("--summary", action="store_true", help="只按类别、按文件计数")
    ap.add_argument("--fix", choices=("dry-run", "write"), help="按 FIXES 替换:dry-run 只列改前改后,write 写入")
    args = ap.parse_args(argv)
    if args.fix:
        changes = fix(write=args.fix == "write")
        print("\n".join(changes))
        print("%s %d 行" % ("已替换" if args.fix == "write" else "将替换", len(changes)), file=sys.stderr)
        return 0
    if args.scope:
        files = scope()
        print("\n".join(p.relative_to(ROOT.resolve()).as_posix() for p in files))
        print("共 %d 个文件" % len(files), file=sys.stderr)
        return 0
    hits, hints = scan(), scan(rules=HINTS)
    show = summary if args.summary else (lambda hs: ["%s:%d: [%s] %s | %s" % h for h in hs])
    print("\n".join(show(hits) + show(hints)))
    print("禁用称呼扫描:%s;另有 %d 处「部署方」提示(不算命中)"
          % ("干净" if not hits else "%d 处命中" % len(hits), len(hints)), file=sys.stderr)
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
