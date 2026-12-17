"""grmp-mock 启动入口。

    GRMP_AUTH_TOKEN=xxx python3 -m grmp_middleware.grmp_mock --port 8765

令牌只从环境变量读，不落盘、不进代码、不进版本库；缺失即拒绝启动。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
from typing import Sequence

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from grmp_middleware.grmp_mock import access_log as alog, instances as inst, mjdbc, signature  # noqa: E402
from grmp_middleware.grmp_mock import api_invoke, api_platform  # noqa: E402
from grmp_middleware.grmp_mock import wl_catalog, wl_setup  # noqa: E402
from grmp_middleware.grmp_mock.replay.model import platform_ids  # noqa: E402
from grmp_middleware.grmp_mock.executor import (  # noqa: E402
    DEFAULT_MAX_RESULT_ROWS,
    DEFAULT_STATEMENT_TIMEOUT_SECONDS,
)
from grmp_middleware.grmp_mock.http_server import BIND_HOST, serve  # noqa: E402
from grmp_middleware.grmp_mock.server import App, _default_open_db  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402
from grmp_middleware.grmp_mock.store import ScriptStore  # noqa: E402

DEFAULT_PORT = 8765
DEFAULT_DB = "~/.gdaa/grmp/script_config.db"
DEFAULT_INSTANCES = "~/.gdaa/grmp/instances.yaml"


def banner(app_settings: Settings, store: ScriptStore, imap: inst.InstanceMap,
           port: int, max_rows: int, timeout: int, list_path: str, host: str = BIND_HOST,
           whitelist: "wl_catalog.Whitelist" = None) -> str:
    lines = [
        "=" * 74,
        "grmp-mock —— GRMP 协议兼容中间件（测试替身）",
        "",
        "⚠️  仅限本机开发调试。只监听 %s，不得部署到共享或生产环境。" % host,
        "    本进程对 {{}} 采用文本替换而非绑定变量 —— 这是为复现行方行为",
        "    而刻意保留的注入面，对外暴露等于把它挂到网上。",
        "",
        "监听      http://%s:%d%s(路径前缀取 GRMP_PATH_PREFIX,没设用样例前缀)" % (host, port, list_path),
        "脚本      %d 条（is_valid=1）" % len(store.list_all()),
    ] + (wl_setup.describe(whitelist) if whitelist is not None else []) + [
        "实例映射  %d 条" % imap.count(),
    ]
    for data_ip, conn in imap.items():
        lines.append("            %s -> %s" % (data_ip, conn))
    if imap.count() == 0:
        lines.append("            （空：任何 dataIp 都会返回「查不到实例」）")

    writable = store.writable_names()
    if writable:
        lines.append("⚠️ 可写脚本 %d 条（执行时开可写会话）：" % len(writable))
        lines += ["            %s" % n for n in writable]
    else:
        lines.append("可写脚本  无 —— 全部脚本都以只读会话执行")
    lines += [
        "",
        "本进程当前的假设（未经现场环境证实，猜错多半不报错、只出错值）：",
    ]
    lines += ["  - %s" % line for line in app_settings.assumption_lines()]
    lines += [
        "  - 执行失败的响应：**本实现发明**——不产出 result 键，错误放 msg。",
        "    文档对该分支零样例。这样写是为了让盲目取 result.data 的调用方",
        "    当场报错，而不是安静地拿到空列表、把「执行失败」读成「没有数据」。",
        "  - 结果集上限 %d 行、语句超时 %d 秒：文档均未定义，超限一律报错不截断。"
        % (max_rows, timeout),
        "",
        "未实现且会明确报错的：作用域过滤、异步执行、PYTHON 命令。",
        "管控 API 条目(script_type=API):结果 type=json;连真库时没有管控平台,一律回 HTTP 501(除非给了 --api-fixtures)。",
        "=" * 74,
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动 grmp-mock")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--instances", default=DEFAULT_INSTANCES)
    parser.add_argument("--bool-style", default="t_f")
    parser.add_argument("--null-text", default="")
    parser.add_argument("--string-param-policy", default="as_is")
    parser.add_argument(
        "--max-result-rows", type=int, default=DEFAULT_MAX_RESULT_ROWS
    )
    parser.add_argument(
        "--statement-timeout", type=int, default=DEFAULT_STATEMENT_TIMEOUT_SECONDS
    )
    parser.add_argument(
        "--standby", action="store_true",
        help="模拟备机：读 statement_history 的脚本回 HTTP 400 + unlogged 报错，health.overview 的 in_recovery 置 t",
    )
    parser.add_argument(
        "--bank-like", action="store_true",
        help="行方模式:一条脚本里有多条语句时回 HTTP 400、执行失败只回「agent诊断脚本执行失败」(与行方真实 GRMP 一致)",
    )
    parser.add_argument(
        "--m-jdbc", action="store_true",
        help="模拟现场中间件连 M 兼容业务库(本地用 B 兼容库代替):输出列类型不在 M 兼容 JDBC 映射表安全集合里的,"
             "值渲染成 [B@… (2026-11-25 现场:布尔列就是这样),见 grmp_mock/mjdbc.py")
    parser.add_argument("--dbname-missing", choices=("reject", "postgres"), default="reject",
                        help="appbusiness 的脚本没带 dbName 时:按行方实测报「数据库[]在目标高斯实例中不存在」(默认,11-11 现场)"
                             "或连实例默认库(postgres,旧假设)")
    parser.add_argument("--dbname-on-postgres", choices=("ignore", "reject"), default="ignore",
                        help="postgres 的脚本带了 dbName 时:忽略或报错。行方未答复前默认忽略")
    # 2026-09-18 中间件加固:给了 --appkey 就在 auth 之外校验 Appkey / Timestamp / Signature
    parser.add_argument("--appkey", default="", help="登记的调用方应用名;给了即开启签名校验")
    parser.add_argument("--sm2-public-key", default="", help="该 Appkey 的 SM2 公钥:hex(X‖Y)或 @文件(PEM)")
    parser.add_argument("--sign-user-id", default=None, help="SM2 签名的 userId,默认国标 1234567812345678;OpenSSL 默认是空串")
    parser.add_argument("--sign-timestamp", default="ms", choices=("ms", "s"))
    parser.add_argument("--sign-format", default="raw", choices=("raw", "der"))
    parser.add_argument("--sign-encoding", default="hex", choices=("hex", "base64"))
    parser.add_argument("--sign-payload", default="{path}+{timestamp}", help="签名原文模板,只认 {path} 与 {timestamp}")
    parser.add_argument("--sign-window", type=int, default=signature.DEFAULT_WINDOW_SECONDS, help="Timestamp 允许偏差(秒)")
    # 2026-12-01 评测用的测试开关:现场「中间件对该实例所有 / 部分脚本都回 HTTP 400」
    parser.add_argument("--fail-all", action="store_true",
                        help="所有 SQL 脚本都回 HTTP 400「agent诊断脚本执行失败」,不执行(接口一照常,登录能过;"
                             "管控 API 不受影响,用 --fail-api)")
    parser.add_argument("--fail-script", action="append", default=[], metavar="模式",
                        help="脚本名命中该模式(fnmatch,如 'health.xact*')的回 HTTP 400「agent诊断脚本执行失败」;可重复"
                             "(只管 SQL 脚本)")
    parser.add_argument("--access-log", default="", metavar="文件",
                        help="逐次调用记一行 JSON(接口、dataIp、脚本名、状态、成败),不记参数取值与结果集")
    parser.add_argument("--bind", default=BIND_HOST, metavar="地址",
                        help="监听地址,默认 127.0.0.1。只在隔离的容器网络里当 sidecar 时才改(如 0.0.0.0)")
    _add_replay_args(parser)
    _add_api_args(parser)
    wl_setup.add_args(parser)
    parser.add_argument("--access-log-params", action="store_true",
                        help="访问日志另记参数取值(只在回放评测里开:那里没有真实业务数据)")
    parser.add_argument(
        "--no-require-signature", action="store_true",
        help="过渡期(2026-09-20,密钥审批未下来):只校验 Appkey 与 Timestamp,不验签。此时不需要 --sm2-public-key")
    return parser


def _add_replay_args(parser: argparse.ArgumentParser) -> None:
    # 2026-12-07 回放题:不起数据库,按世界剧本回放(见 replay/)
    parser.add_argument("--backend", choices=("sql", "replay"), default="sql",
                        help="执行后端:sql 连真库执行(默认);replay 不连库,按世界剧本在场景时刻投影出结果")
    parser.add_argument("--world", default="", metavar="目录", help="replay:本题世界剧本目录(含 world.yaml)")
    parser.add_argument("--world-base", default="", metavar="目录", help="replay:统一环境(_base/world.yaml),本题叠在它上面")
    parser.add_argument("--anchor-file", default="", metavar="文件",
                        help="replay:提问时刻 T 的锚点写到这里(已存在则沿用,mock 重启不换 T 与显示偏移)")
    parser.add_argument("--no-latency", action="store_true", help="replay:不模拟调用耗时(单测、一致性检查用)")
    # 2026-12-09 场景时钟对齐题面钟点:显示钟点 = 真实时刻 + Δ(当天 question_clock − 启动时刻,取整到 15 分钟)
    parser.add_argument("--scene-clock", choices=("question", "real"), default="question",
                        help="replay:question(默认)显示钟点对齐到当天的题面钟点 question_clock;real 显示真实钟点")


def _add_api_args(parser: argparse.ArgumentParser) -> None:
    # 2026-12-11 管控 API 条目(v1.7.0 巡检镜像):失败注入与时延,覆盖「平台报错 / 超时」两类诚实测试
    parser.add_argument("--fail-api", action="append", default=[], metavar="模式",
                        help="管控 API 名命中该模式(fnmatch,如 'api.tpops.*')的回平台报错「%s:HTTP <状态码> "
                             "<error_code> <error_msg>」(HTTP 200 + status=failed);可重复。SQL 的 --fail-all / "
                             "--fail-script 对 API 不生效" % api_platform.PLATFORM_PREFIX)
    parser.add_argument("--fail-api-status", type=int, default=api_platform.DEFAULT_FAIL_STATUS, metavar="状态码",
                        help="--fail-api 回的平台状态码(400–599,默认 %(default)s)")
    parser.add_argument("--fail-api-code", default="", metavar="错误码",
                        help="--fail-api 回的 error_code;不给按状态码取华为云错误码表里的写法(如 500 → DBS.280005)")
    parser.add_argument("--fail-api-msg", default="", metavar="文字", help="--fail-api 回的 error_msg;不给按状态码取默认")
    parser.add_argument("--api-latency", type=float, default=0.0, metavar="秒",
                        help="给每次管控 API 调用加固定时延(测客户端超时);加上之后到了登记的 limits.timeout_s 就回"
                             "「%s(<秒>s)」" % api_platform.TIMEOUT_PREFIX)
    parser.add_argument("--project-id", default="", metavar="ID",
                        help="GRMP 托管的项目 ID(32 位小写十六进制,拼进平台请求路径)。不给:回放按世界种子生成,"
                             "连真库用固定种子生成")
    parser.add_argument("--api-fixtures", default="", metavar="目录",
                        help="本地联调:管控 API 回 <目录>/<api 名>.json 的静态响应体(照登记的 keep/drop 过滤);"
                             "目录里没有的接口照常(回放走投影器,连真库回 HTTP 501)")


def api_options(args, backend=None) -> api_invoke.ApiOptions:
    """按命令行开关建管控 API 的选项。开关取值不对抛 ValueError(由 main 打印并退出 2)。"""
    project = platform_ids.check_project_id(args.project_id) if args.project_id else \
        api_invoke.default_project_id(backend)
    fixtures = pathlib.Path(args.api_fixtures).expanduser() if args.api_fixtures else None
    if fixtures is not None and not fixtures.is_dir():
        raise ValueError("--api-fixtures 目录不存在:%s" % fixtures)
    return api_invoke.ApiOptions(project_id=project, fail_patterns=tuple(p for p in args.fail_api if p),
                                 fail_status=args.fail_api_status, fail_code=args.fail_api_code,
                                 fail_msg=args.fail_api_msg, latency_s=args.api_latency, fixtures_dir=fixtures)


def _announce_api(options: api_invoke.ApiOptions) -> None:
    if options.fail_patterns:
        err = options.injected_error()
        print("测试开关:命中 %s 的管控 API 一律回「%s」" % (", ".join(options.fail_patterns), err.message()),
              file=sys.stderr, flush=True)
    if options.latency_s > 0:
        print("测试开关:管控 API 每次调用加 %.1f 秒时延(到登记的 timeout_s 回超时)" % options.latency_s,
              file=sys.stderr, flush=True)
    if options.fixtures_dir is not None:
        print("管控 API 静态响应:%s" % options.fixtures_dir, file=sys.stderr, flush=True)


def main(argv: Sequence[str] = None) -> int:
    args = build_parser().parse_args(argv)

    policy = None
    if args.appkey:
        if not args.sm2_public_key and not args.no_require_signature:
            print("开启签名校验(--appkey)必须同时给 --sm2-public-key;"
                  "若中间件当前只校验 Appkey 与 Timestamp,加 --no-require-signature", file=sys.stderr)
            return 2
        policy = signature.policy_from_args(
            args.appkey, args.sm2_public_key, args.sign_user_id, args.sign_timestamp,
            args.sign_format, args.sign_encoding, args.sign_payload, args.sign_window,
            require_signature=not args.no_require_signature)

    token = os.environ.get("GRMP_AUTH_TOKEN")
    if not token:
        print(
            "缺少 GRMP_AUTH_TOKEN 环境变量。令牌不写进代码与配置文件，"
            "启动前请先设置。",
            file=sys.stderr,
        )
        return 2

    settings = Settings(
        bool_style=args.bool_style,
        null_text=args.null_text,
        string_param_policy=args.string_param_policy,
    )
    store = ScriptStore(pathlib.Path(args.db).expanduser())
    backend = None
    if args.backend == "replay":
        backend = _replay_backend(args)
        if backend is None:
            return 2
        imap = inst.InstanceMap(backend.instance_map())
    else:
        imap = inst.load(pathlib.Path(args.instances).expanduser())
    try:
        api = api_options(args, backend)
    except ValueError as exc:
        print("管控 API 开关有问题:%s" % exc, file=sys.stderr)
        return 2
    whitelist = _whitelist(args, store, backend)
    if whitelist is None:
        return 2
    app = App(
        store=store,
        instances=imap,
        token=token,
        settings=settings,
        max_result_rows=args.max_result_rows,
        statement_timeout=args.statement_timeout,
        standby=args.standby,
        signature=policy,
        single_statement=args.bank_like or args.reject_multi_statement,
        opaque_errors=args.bank_like,
        dbname_missing=args.dbname_missing,
        dbname_on_postgres=args.dbname_on_postgres,
        open_db=mjdbc.wrap(_default_open_db) if args.m_jdbc else None,
        fail_scripts=("*",) if args.fail_all else tuple(args.fail_script),
        access_log=alog.AccessLog(pathlib.Path(args.access_log).expanduser()) if args.access_log else None,
        backend=backend,
        log_params=args.access_log_params,
        api=api,
        whitelist=whitelist,
    )
    _announce_api(api)
    if args.fail_all or args.fail_script:
        print("测试开关:%s 的脚本一律回 HTTP 400「%s」" % (
            "全部" if args.fail_all else "命中 %s" % ", ".join(args.fail_script), "agent诊断脚本执行失败"),
            file=sys.stderr, flush=True)
    if args.access_log:
        print("访问日志:%s" % pathlib.Path(args.access_log).expanduser(), file=sys.stderr, flush=True)
    if args.m_jdbc:
        print("M 兼容取值模拟:开启(B / M 兼容库上,不安全类型的列渲染成 [B@…)", file=sys.stderr, flush=True)
    if policy is not None:
        print("签名校验:开启(Appkey=%s, userId=%r, %s/%s/%s, 窗口 ±%ds)" % (
            policy.appkey, policy.user_id.decode("utf-8"), policy.timestamp_unit, policy.signature_format,
            policy.signature_encoding, policy.window_seconds), file=sys.stderr, flush=True)

    # 走 stderr 且立刻 flush：横幅是安全警告，重定向到文件时 stdout 会被
    # 块缓冲，进程若被 kill 掉，警告就一个字都不会落盘 —— 等于没有。
    print(
        banner(
            settings, store, imap, args.port,
            args.max_result_rows, args.statement_timeout, app.list_path, args.bind, whitelist,
        ),
        file=sys.stderr,
        flush=True,
    )
    httpd = serve(app, args.port, host=args.bind)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
    return 0


def _whitelist(args, store: ScriptStore, backend) -> "wl_catalog.Whitelist":
    """白名单取数(v1.7.1)的开关 + 回放世界的 whitelist 一节 → 对外白名单;写错时打印原因、返回 None(退出码 2)。"""
    world_raw = backend.model.doc.section("whitelist") if backend is not None else None
    world_dir = pathlib.Path(args.world) if args.world else None
    try:
        options = wl_setup.build(args, store, world_raw, world_dir)
    except ValueError as exc:
        print("白名单开关有问题:%s" % exc, file=sys.stderr)
        return None
    return wl_catalog.Whitelist(store, options)


def _replay_backend(args):
    """按 --world / --world-base / --anchor-file 建回放后端;世界文件有问题时打印原因、返回 None。"""
    import time

    from grmp_middleware.grmp_mock.replay import clock as rclock
    from grmp_middleware.grmp_mock.replay.backend import ReplayBackend
    from grmp_middleware.grmp_mock.replay.state import WorldModel
    from grmp_middleware.grmp_mock.replay.world import WorldError, question_clock_of

    if not args.world:
        print("--backend replay 必须给 --world(本题世界剧本目录)", file=sys.stderr)
        return None
    world_dir = pathlib.Path(args.world)
    base_dir = pathlib.Path(args.world_base) if args.world_base else None
    anchor_path = pathlib.Path(args.anchor_file) if args.anchor_file else None
    try:
        qc = question_clock_of(world_dir, base_dir)
        clk = rclock.clock_for(rclock.read_anchor(anchor_path) if anchor_path else None, time.time(),
                               qc if getattr(args, "scene_clock", "question") == "question" else None)
        model = WorldModel.load(world_dir, base_dir, ref=clk.local(0))
    except (WorldError, ValueError, KeyError) as exc:
        print("世界剧本有问题:%s" % exc, file=sys.stderr)
        return None
    if anchor_path is not None:
        rclock.write_anchor(anchor_path, clk, question_clock=model.doc.question_clock)
    print("回放:世界已载入(实例 %d 个,SQL %d 条),T = %s(题面钟点 %s,显示偏移 %+d 分钟)" % (
        len(model.doc.instances), len(model.workload.sqls), clk.local(0).strftime("%Y-%m-%d %H:%M:%S"),
        model.doc.question_clock or "-", round(clk.display_offset / 60)), file=sys.stderr, flush=True)
    return ReplayBackend(model, clk, latency=not args.no_latency)


if __name__ == "__main__":
    raise SystemExit(main())
