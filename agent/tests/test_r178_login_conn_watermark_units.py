"""首诊自带登录的登录段保留连接水位(v1.7.8,common/triage/autologin.py compact)。

1.7.7 的首诊自带登录把 login.py 的输出截成「# 已登录」那一段,「环境档案摘要」整节丢掉:登录时采样的
「全部 892 条」(按应用汇总的连接)和「连接上限 997」(行为预期)都不在首诊回包里。问的是连接不够、拿不到连接时,
模型看不到全部连接已到可用上限的多少,要么再跑一次 login.py --status,要么答不出连接水位。
现在登录段末尾补一行「全部连接 N 条，占可用上限 M 条」(带采样时刻的口径),其余摘要照旧不进登录段。
环境档案摘要用真实的生成函数(parsers.format_login_summary)按现场的连接分布生成;首诊命令按 SKILL.md 的
原样写法(diagnose.py triage --alias <别名> --query-stdin)执行,login.py 换成回放同样格式输出的假函数。
"""
import io
import json
from types import SimpleNamespace

from common.config import Connection
from common.env_profile import apps, expectations, parsers, schema
from common.triage import autologin
from test_triage_autologin_cli_units import _env

QUESTION = "贷款系统的接口这会儿特别慢，好多请求超时，应用那边说拿不到数据库连接"
HEAD = """# 已登录

**会话句柄：`%s`**（10.0.0.9 / coredb）

本对话的数据库命令带 `--session %s`（或环境变量 `GSDB_SESSION=%s`），换一个对话要重新登录。

| 项 | 值 |
|---|---|
| 实例 IP（dataIp） | 10.0.0.9 |
| 要诊断的库 | coredb（已直连：中间件按 dbName 切库） |

会话已写入 `/data/gsdb_home/sessions/%s.yaml`。

## 这个库的 SQL 白名单（197 条）

按能力域分布：change(3)、config(2)、diag(9)。
"""
KB = "\n> 知识库：未接入（知识库目录不存在:/x/kb）。这是给你的背景信息：诊断回答里不要提知识库。\n"
FIELD = {"max_connections": "1000", "sysadmin_reserved_connections": "3"}


def _row(app, ip, state, cnt):
    return {"datname": "coredb", "usename": "app", "app_name": app, "client_ip": ip, "state": state,
            "conn_cnt": str(cnt), "max_xact_sec": "0", "oldest_conn_sec": "600", "newest_conn_sec": "60",
            "max_idle_sec": "30" if state == "idle" else "0"}


def _summary(params=FIELD, *, rows=None, from_cache=False):
    """现场的连接分布:loan-svc 活跃 244、空闲 600,另有 48 条,全部 892 条。"""
    rows = rows if rows is not None else [_row("loan-svc", "192.0.2.10", "active", 244),
                                          _row("loan-svc", "192.0.2.10", "idle", 600),
                                          _row("batch", "192.0.2.20", "idle", 48)]
    layer = schema.ParamLayer(groups={"conn": dict(params)})
    profile = schema.EnvProfile(
        instance_key="k", built_at="2026-12-25T10:00:00", config_layer=schema.ConfigLayer(apps=apps.parse_app_rows(rows)),
        param_layer=layer, expectations=schema.BehaviorExpectation(
            conn_queue_threshold=expectations._derive_conn_threshold(layer)))
    return parsers.format_login_summary(profile, from_cache=from_cache)


def _login_out(handle, summary):
    return HEAD % ((handle,) * 4) + summary + KB


def test_field_summary_has_the_total_and_the_limit_but_the_old_banner_dropped_them():
    summary = _summary()
    assert "全部 892 条" in summary and "连接上限 997" in summary, summary
    banner = autologin.compact(_login_out("pk6973qqfmaz", summary), "pk6973qqfmaz")
    assert "全部连接 892 条，占可用上限 997 条（89%）" in banner, banner


def test_the_watermark_line_keeps_the_sampling_label_and_nothing_else_from_the_summary():
    banner = autologin.compact(_login_out("pk6973qqfmaz", _summary()), "pk6973qqfmaz")
    line = next(x for x in banner.split("\n") if "全部连接 892 条" in x)
    assert line == "- **连接水位**（登录时采样）：全部连接 892 条，占可用上限 997 条（89%）", line
    assert banner.index(line) < banner.index("> 知识库：") < banner.index("login.py --status"), banner
    for dropped in ("## 环境档案摘要", "按应用汇总的连接", "loan-svc", "行为预期", "会话已写入"):
        assert dropped not in banner, dropped
    assert len(banner.encode()) < 1200


def test_a_cached_snapshot_says_it_is_not_now():
    banner = autologin.compact(_login_out("h1", _summary(from_cache=True)), "h1")
    line = next(x for x in banner.split("\n") if "全部连接 892 条" in x)
    assert "不是此刻" in line and "登录时采样" not in line, line


def test_without_max_connections_only_the_total_is_given():
    banner = autologin.compact(_login_out("h1", _summary({})), "h1")
    assert "全部连接 892 条，可用上限没有取到" in banner and "占可用上限" not in banner, banner


def test_with_the_thread_pool_the_limit_is_max_connections_minus_the_reserved_ones():
    params = dict(FIELD, enable_thread_pool="on", thread_pool_attr="256,2,(nobind)")
    summary = _summary(params)
    assert "线程池 256 个工作线程" in summary, summary
    banner = autologin.compact(_login_out("h1", summary), "h1")
    assert "全部连接 892 条，占可用上限 997 条（89%）" in banner, "池大小限制的是同时执行的会话数,不是连接数"
    quiet = [_row("loan-svc", "192.0.2.10", "active", 20), _row("loan-svc", "192.0.2.10", "idle", 824),
             _row("batch", "192.0.2.20", "idle", 48)]
    banner = autologin.compact(_login_out("h1", _summary(params, rows=quiet)), "h1")
    assert "全部连接 892 条，占 max_connections（1000）的 89%" in banner, "摘要里只有 max_connections 时照写,不冒充可用上限"


def test_no_line_without_the_connection_summary():
    banner = autologin.compact(_login_out("h1", _summary(rows=[])), "h1")
    assert "连接水位" not in banner and "全部连接" not in banner, banner
    assert "连接水位" not in autologin.compact(HEAD % (("h1",) * 4) + KB, "h1")


def test_triage_with_alias_shows_the_watermark_in_the_login_section(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法:diagnose.py triage --alias <别名> --query-stdin(没有会话时自带登录)。"""
    from common import session
    real = autologin.login                  # _env 会把它换成回固定短输出的版本,先留下原函数
    cli, _logins = _env(tmp_path, monkeypatch)

    def fake_login(argv, **_kw):
        handle = session.save(Connection(name="api", type="gaussdb", host="grmp", port=5432, database="coredb",
                                         user="u", driver="grmp", data_ip="10.0.0.9"))
        return SimpleNamespace(returncode=0, stdout=_login_out(handle, _summary()), stderr="")

    monkeypatch.setattr(cli.tautologin, "login",
                        lambda target, script, **kw: real(target, script, **{**kw, "run": fake_login}))
    monkeypatch.setattr("sys.stdin", io.StringIO(QUESTION + "\n"))
    code = cli.main(["triage", "--alias", "db-primary", "--query-stdin"])
    body, _, clock = capsys.readouterr().out.rpartition("GSDB_TRIAGE_CLOCK ")
    handle = json.loads(clock)["session"]
    assert code == 0 and body.startswith("# 已登录\n\n**会话句柄：`%s`**" % handle), body[:300]
    login_part = body.split(autologin.STATUS_HINT % handle)[0]
    assert "- **连接水位**（登录时采样）：全部连接 892 条，占可用上限 997 条（89%）" in login_part, login_part
