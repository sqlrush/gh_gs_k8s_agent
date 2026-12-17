"""脚本注册工具 —— 对应行方的「版本 DML 发布」环节。

**这是发布期工具，不是运行期接口。** 行方的 GRMP 没有脚本管理 API
（「由于安全原因，目前脚本仅能通过版本 dml 带出」），白名单的写权限归
发布流程，读与执行权限归 agent。本工具因此刻意做成命令行，不挂 HTTP ——
挂上去就等于本地放开了行方不给的权限，explain 之类的脚本在本地能动态
注册、到现场环境注册不了，又是一个本地测不出来的落差。

用法：
    python3 -m grmp_middleware.grmp_register --registry scripts/registry \\
        --db ~/.gdaa/grmp/script_config.db --dml-out docs/delivery/scripts.sql

管控 API 条目(v1.7.0,scripts/registry/api/,见 common/grmp/api_entry.py)与 SQL 脚本同一套白名单:
默认一并登记(script_type = API,正文是规范化 JSON),id 先排 SQL 再排 API;--no-api 只登记 SQL。
--dml-out 导出的 DML 里 API 条目与 SQL 同格式;--api-dml-out 另外单独导出 API 条目(交付现场 GRMP 用,默认不导);
只写 --api-dml-out 不跟路径时文件名取交付约定的 scripts-api.sql,放在 --dml-out 同目录(没给 --dml-out 就放当前目录)。
API 条目不做 SQL 的风险扫描(risk.py 是给 SQL 正文看的),也不查「没有技能调用」—— 报告里单列。
宽口径条目(v1.7.1,scripts/registry/adhoc/,YAML 带 dynamic: true)由白名单通用取数技能按编号动态调用,
同样不查「没有技能调用」,随交付 DML 一起导出。
"""
from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import sys
from typing import List, Optional, Sequence, Tuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common.grmp import script as sc  # noqa: E402
from common.grmp.api_entry import ApiEntryError, load_api  # noqa: E402
from common.grmp.registry import api_yaml_paths, sql_yaml_paths  # noqa: E402
from grmp_middleware.grmp_mock import dml, risk, store as st  # noqa: E402
from common.grmp.placeholder import ParamError  # noqa: E402

DEFAULT_REGISTRY = "scripts/registry"
DEFAULT_DB = "~/.gdaa/grmp/script_config.db"
API_DML_NAME = "scripts-api.sql"   # 交付文档约定的 API 登记 DML 文件名
API_DML_DEFAULT = object()          # --api-dml-out 只写开关不跟路径时的取值


def discover(registry: pathlib.Path) -> List[pathlib.Path]:
    """按路径排序，使注册顺序稳定 —— id 分配才可复现。只含 SQL 脚本;api/ 下的管控 API 登记见 discover_api。"""
    return sql_yaml_paths(registry)


def discover_api(registry: pathlib.Path) -> List[pathlib.Path]:
    """api/ 下的管控 API 登记,按路径排序(id 分配可复现)。"""
    return api_yaml_paths(registry)


def _timestamp() -> str:
    """现场样例的 create_time 精确到毫秒：2026-07-03 19:36:58.978。"""
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def load_all(paths: Sequence[pathlib.Path]) -> Tuple[List[sc.ScriptRecord], List[str]]:
    """加载并硬校验。返回 (记录, 错误列表)；有错时不入库任何一条。"""
    records: List[sc.ScriptRecord] = []
    errors: List[str] = []
    seen_names = {}
    for path in paths:
        try:
            rec = sc.load_script(path)
        except (sc.ScriptError, ParamError) as exc:
            errors.append(str(exc))
            continue
        if rec.script_name in seen_names:
            errors.append(
                "%s: 逻辑名 %s 与 %s 重复"
                % (path, rec.script_name, seen_names[rec.script_name])
            )
            continue
        seen_names[rec.script_name] = path
        records.append(rec)
    return records, errors


def load_api_all(paths: Sequence[pathlib.Path]) -> Tuple[List[sc.ScriptRecord], List[str]]:
    """管控 API 登记 → 白名单记录(ApiEntry.to_record,script_type = API)。返回 (记录, 错误列表);有错时一条都不入库。"""
    records: List[sc.ScriptRecord] = []
    errors: List[str] = []
    seen = {}
    for path in paths:
        try:
            rec = load_api(path).to_record()
        except ApiEntryError as exc:
            errors.append(str(exc))
            continue
        if rec.script_name in seen:
            errors.append("%s: 管控 API %s 与 %s 重复" % (path, rec.script_name, seen[rec.script_name]))
            continue
        seen[rec.script_name] = path
        records.append(rec)
    return records, errors


SKILLS_SUBDIR = "skills"
DYNAMIC_KEY = "dynamic"


def dynamic_scripts(registry: pathlib.Path) -> List[str]:
    """标了 `dynamic: true` 的脚本逻辑名(v1.7.1 宽口径条目包,registry/adhoc/)。

    它们由白名单通用取数技能(gaussdb-whitelist)按编号动态调用,技能代码里不会出现全名 —— 按「没有技能调用」
    剔除会把整包剔光。只认布尔 true(load_script 另核类型);读不了的文件不算,留给 load_all 报错。
    """
    import yaml
    out = []
    for f in sorted(pathlib.Path(registry).glob("*/*.yaml")):
        try:
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(data, dict) and data.get(DYNAMIC_KEY) is True:
            out.append("%s.%s" % (f.parent.name, f.stem))
    return out


def scripts_no_skill_calls(registry: pathlib.Path) -> List[str]:
    """列出注册目录里**没有任何 skill 调用**的脚本逻辑名。

    判据是逻辑名全串在 skills/ 的 .py 源码里出现过。skill 里两种写法都有：

        runner.run("health.overview")            # 字面量
        TOP_SQL_SCRIPT = "topsql.top_sql"        # 常量,再 run(TOP_SQL_SCRIPT)

    两种都是全串,所以搜全串就够，不必解析。**刻意不加「短名也算」的兜底** ——
    试过，它把 perf.memory / perf.locks 全放过了（"memory"/"locks" 在别处
    当维度名用着）。兜底比漏报危险：它让检查看起来跑过了。
    """
    root = pathlib.Path(__file__).resolve().parents[1]
    skills = root / SKILLS_SUBDIR
    if not skills.is_dir():          # 单测里指到临时目录，没有 skills/
        return []
    from common.grmp.registry import skill_call_sources
    text = skill_call_sources(skills)
    names = ["%s.%s" % (f.parent.name, f.stem)
             for f in sorted(pathlib.Path(registry).glob("*/*.yaml"))]
    dynamic = set(dynamic_scripts(registry))      # 动态调用的宽口径条目豁免这项检查(v1.7.1)
    return [n for n in names if n not in text and n not in dynamic]


def report_risks(records: Sequence[sc.ScriptRecord]) -> List[str]:
    """风险标注 —— 只报告，不拦截。现场环境能跑通的脚本，本地不能拒绝。"""
    lines: List[str] = []
    for rec in records:
        for item in risk.assess(rec.script_content, rec.params):
            lines.append("  [%s] %s：%s" % (item.code, rec.script_name, item.detail))
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="注册 GRMP 诊断脚本与管控 API 条目")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument(
        "--replace",
        action="store_true",
        help="重名时覆盖（保持原 id 不变）。不给此参数时重名一律拒绝。",
    )
    parser.add_argument("--dml-out", default=None, help="导出行方格式 INSERT DML 的路径(含管控 API 条目,--no-api 时不含)")
    parser.add_argument("--api-dml-out", nargs="?", const=API_DML_DEFAULT, default=None,
                        help="另外单独导出管控 API 条目的 INSERT DML(交付现场 GRMP 用);不给不导,"
                             "只写开关不跟路径时为 --dml-out 同目录下的 %s" % API_DML_NAME)
    parser.add_argument("--no-api", action="store_true",
                        help="只登记 SQL 脚本,不登记 api/ 下的管控 API 条目(现场 GRMP 还不支持 API 时)")
    parser.add_argument(
        "--include-unused",
        action="store_true",
        help="导出时连「没有任何 skill 调用」的脚本一起带上。默认拒绝导出。",
    )
    parser.add_argument(
        "--exclude-unused",
        action="store_true",
        help="导出时剔掉「没有任何 skill 调用」的脚本。交付通常用这个。",
    )
    parser.add_argument(
        "--user",
        default=os.environ.get("GRMP_REGISTER_USER", "grmp-register"),
        help="写入 create_user/last_modify_user。交付给行方的 DML 应填真实工号。",
    )
    parser.add_argument("--dry-run", action="store_true", help="只校验与出报告，不写库")
    return parser


def _load(registry: pathlib.Path, with_api: bool) -> Tuple[List[sc.ScriptRecord], List[sc.ScriptRecord], List[str]]:
    """(SQL 记录, API 记录, 错误)。两边的错误一起报,有一条错就一条都不入库。"""
    records, errors = load_all(discover(registry))
    apis, api_errors = load_api_all(discover_api(registry)) if with_api else ([], [])
    clash = sorted({r.script_name for r in records} & {r.script_name for r in apis})
    extra = ["逻辑名 %s 既是 SQL 脚本又是管控 API" % n for n in clash]
    return records, apis, errors + api_errors + extra


def _report(records: Sequence[sc.ScriptRecord], apis: Sequence[sc.ScriptRecord]) -> None:
    print("校验通过：%d 条脚本" % len(records) + ("，管控 API %d 条" % len(apis) if apis else ""))
    risks = report_risks(records)
    if risks:
        print("\n风险标注（放行，但需人工确认 —— 这些脚本在现场环境同样存在该风险）：")
        for line in risks:
            print(line)
    else:
        print("风险标注：无")
    if apis:
        print("\n管控 API 条目 %d 条（只读接口，不做 SQL 风险扫描、不查技能调用；接口二按名字调用，结果 type=json）：" % len(apis))
        for rec in apis:
            print("  %s" % rec.script_name)


def _refuse_unused(args, registry: pathlib.Path) -> bool:
    """导出交付 DML 而没说怎么处理「没有任何 skill 调用」的 SQL 脚本时拒绝。返回 True = 已拒绝。"""
    if not args.dml_out or args.include_unused or args.exclude_unused:
        return False
    unused = scripts_no_skill_calls(registry)
    if not unused:
        return False
    print("\n拒绝导出交付 DML：以下 %d 条脚本没有任何 skill 调用。" % len(unused), file=sys.stderr)
    for n in unused:
        print("  - %s" % n, file=sys.stderr)
    print(
        "\n导出的每一条 INSERT 都要灌进生产库的 script_config，"
        "行方得为它走变更评审。\n"
        "这些多半是中间件自测用的脚本（perf.* 是动态性能视图那组验证场景，"
        "session.* 给 grmp_demo.sh 用）—— 该留在仓库里，不该混进交付物。\n"
        "确实要一起交付就加 --include-unused；否则用 --registry 指一个"
        "只含交付脚本的目录。",
        file=sys.stderr)
    return True


def _dry_run(args) -> int:
    if args.dml_out or args.api_dml_out:
        # 原先这里直接 return 0，**而 --dml-out 的导出代码在下面** ——
        # 于是 `--dry-run --dml-out X` 静默什么都不做还返回 0，调用方以为
        # 生成好了。实测被它骗过一次：交付 DML 明明没更新，命令却成功了。
        print(
            "\n--dry-run 不能与 --dml-out / --api-dml-out 同用：DML 里的 id 来自脚本库"
            "（每条 INSERT 都要带 id），不写库就分配不出 id。\n"
            "要生成交付 DML，去掉 --dry-run：\n"
            "  python3 -m grmp_middleware.grmp_register --registry %s \\\n"
            "      --db ~/.gdaa/grmp/script_config.db --replace \\\n"
            "      --exclude-unused --dml-out %s"
            % (args.registry, args.dml_out or "<交付 DML 路径>"), file=sys.stderr)
        return 2
    print("\n--dry-run：未写库")
    return 0


def _register(args, records: Sequence[sc.ScriptRecord]) -> Optional[List[sc.ScriptRecord]]:
    """按给定顺序入库(调用方先 SQL 后 API,id 分配因此稳定)。重名中止时返回 None。"""
    when = _timestamp()
    store = st.ScriptStore(pathlib.Path(args.db).expanduser())
    stored: List[sc.ScriptRecord] = []
    try:
        for rec in records:
            stored.append(store.register(rec.stamped(args.user, when), replace=args.replace))
    except st.StoreError as exc:
        print("\n注册中止：%s" % exc, file=sys.stderr)
        return None
    print("\n已注册：")
    for rec in stored:
        print("  id=%-4s %s%s" % (rec.id, rec.script_name, "  [API]" if rec.script_type == "API" else ""))
    return stored


def _write(path: object, text: str) -> pathlib.Path:
    out = pathlib.Path(str(path)).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out


def api_dml_path(api_dml_out: object, dml_out: Optional[str]) -> pathlib.Path:
    """--api-dml-out 的落盘路径。只写开关(值为 API_DML_DEFAULT)时取交付约定的文件名,
    跟 --dml-out 放同一目录,没给 --dml-out 就放当前目录。"""
    if api_dml_out is not API_DML_DEFAULT:
        return pathlib.Path(str(api_dml_out))
    base = pathlib.Path(dml_out).expanduser().parent if dml_out else pathlib.Path(".")
    return base / API_DML_NAME


def _export(args, registry: pathlib.Path, stored: Sequence[sc.ScriptRecord]) -> None:
    sql = [r for r in stored if r.script_type != "API"]
    apis = [r for r in stored if r.script_type == "API"]
    if args.dml_out:
        shipped = sql
        if args.exclude_unused:
            drop = set(scripts_no_skill_calls(registry))
            shipped = [r for r in sql if r.script_name not in drop]
            # 剔掉了什么必须逐条说出来 —— 静默少几条，行方那边就表现成
            # 「某个 skill 突然报脚本不存在」，而发布记录上看不出少了谁
            print("\n已剔除 %d 条无人调用的脚本（未进交付 DML）：" % len(drop))
            for n in sorted(drop):
                print("  - %s" % n)
        note = "其中管控 API 条目 %d 条(script_type = API)" % len(apis) if apis else ""
        out = _write(args.dml_out, dml.script_file(shipped + apis, header_note=note))
        print("\n交付 DML 已写出：%s" % out)
        print("  注意：create_user 当前为 %r，交付前应改成真实工号。" % args.user)
    if args.api_dml_out:
        out = _write(api_dml_path(args.api_dml_out, args.dml_out),
                     dml.script_file(apis, title=dml.TITLE_API, unit="管控 API 条目"))
        print("\n管控 API 登记 DML 已写出：%s（%d 条）" % (out, len(apis)))


def main(argv: Sequence[str] = None) -> int:
    args = build_parser().parse_args(argv)
    registry = pathlib.Path(args.registry).expanduser()
    if not registry.is_dir():
        print("脚本目录不存在：%s" % registry, file=sys.stderr)
        return 2
    if args.no_api and args.api_dml_out:
        print("--no-api 与 --api-dml-out 矛盾：不登记管控 API 就导不出它们的 DML", file=sys.stderr)
        return 2
    if not discover(registry) and (args.no_api or not discover_api(registry)):
        print("脚本目录为空：%s" % registry, file=sys.stderr)
        return 2
    records, apis, errors = _load(registry, with_api=not args.no_api)
    if errors:
        print("校验失败，未注册任何脚本：", file=sys.stderr)
        for line in errors:
            print("  - %s" % line, file=sys.stderr)
        return 1
    _report(records, apis)
    if _refuse_unused(args, registry):
        return 1
    if args.dry_run:
        return _dry_run(args)
    stored = _register(args, list(records) + list(apis))
    if stored is None:
        return 1
    _export(args, registry, stored)
    return 0


# -- 导入登记语句(v1.7.1 白名单取数,wl-mock 维护;只加不改上面的登记与导出)-----------------------------------------------
IMPORT_FLAG = "--import-dml"


def wants_import_dml(argv: Sequence[str]) -> bool:
    return any(a == IMPORT_FLAG or a.startswith(IMPORT_FLAG + "=") for a in argv)


def import_dml_main(argv: Sequence[str]) -> int:
    """grmp_register --import-dml <登记语句文件> [--import-dml …] --db <白名单 sqlite>

    把与 docs/delivery/scripts.sql 同一形态的登记语句(白名单申请生成的 ext.* 条目也是这个形态)导进 mock 的白名单库,
    验证「登记语句可导入」并驱动「导入后再问」的闭环。id 写 nextval 的接在已有最大 id 后面;名字已存在、id 撞车、
    写法不对时一条都不导,退出码 1。mock 逐次读库,导入后下一次清单里就有(开着 --watch-db 时另打一行日志)。
    """
    from grmp_middleware.grmp_mock import dml_import

    ap = argparse.ArgumentParser(prog="grmp_register --import-dml", description="导入登记语句到 mock 白名单库")
    ap.add_argument(IMPORT_FLAG, dest="files", action="append", required=True, metavar="文件")
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args(list(argv))
    store = st.ScriptStore(pathlib.Path(args.db).expanduser())
    done: List[str] = []
    for f in args.files:
        try:
            done += dml_import.import_into(store, pathlib.Path(f).expanduser().read_text(encoding="utf-8"))
        except (OSError, dml_import.DmlImportError) as exc:
            print("导入失败(%s):%s" % (f, exc), file=sys.stderr)
            print("已导入 %d 条:%s" % (len(done), ", ".join(done) or "无"), file=sys.stderr)
            return 1
    for rec in (store.find_by_name(n) for n in done):
        print("  id=%-5s %s" % (rec.id if rec else "?", rec.script_name if rec else "?"))
    print("已导入 %d 条登记语句到 %s" % (len(done), store.path))
    return 0


if __name__ == "__main__":
    raise SystemExit(import_dml_main(sys.argv[1:]) if wants_import_dml(sys.argv[1:]) else main())
