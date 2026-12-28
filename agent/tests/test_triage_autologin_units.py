"""首诊自带登录(v1.7.7,common/triage/autologin.py;diagnose.py triage --alias / --ip --database)。

登录照旧由 gaussdb-login 的 login.py 做(子进程);这里只核对参数怎么拼、句柄怎么取、别名没登记时怎样落到默认实例、
登录输出怎样截短。login.py 的输出样本取自本机回放(eval/harbor/bin/replay_smoke.py)里的原样输出,只截了前后。"""
import subprocess
from types import SimpleNamespace

import pytest

from common.config import InstanceAlias
from common.triage import autologin

ALIASES = [InstanceAlias("db-primary", "10.0.0.9", "coredb", "主库(默认实例)"),
           InstanceAlias("db-standby1", "10.0.0.10", "coredb", "备库 1")]
LOGIN_OUT = """# 已登录

**会话句柄：`pk6973qqfmaz`**（10.0.0.9 / coredb）

本对话的数据库命令带 `--session pk6973qqfmaz`（或环境变量 `GSDB_SESSION=pk6973qqfmaz`），换一个对话要重新登录。本地知识库用 `kb.py show <条目编号>` 或 `kb.py query --q <问题>`，这两条命令无需会话参数。

| 项 | 值 |
|---|---|
| 模式 | api（GRMP 中间件） |
| 实例 IP（dataIp） | 10.0.0.9 |
| 要诊断的库 | coredb（已直连：中间件按 dbName 切库） |
| 兼容模式 | A（Oracle 兼容） |
| 验证 | 中间件应答正常，白名单 197 条脚本 |
| 主备 | 主库（in_recovery=false） |

> **已切到业务库「coredb」**：表、索引、执行计划、统计信息、存储过程都在「coredb」上取。

会话已写入 `/data/gsdb_home/sessions/pk6973qqfmaz.yaml`。

## 这个库的 SQL 白名单（197 条）

按能力域分布：change(3)、config(2)、diag(9)。

## 环境档案摘要（实时建档）

- **实例画像**：10-0-0-9-coredb｜GaussDB 505.2.1.SPC0800，A 兼容，主库（64C/512GB，WDR 192 快照）
- **按应用汇总的连接**（登录时采样；全部 411 条）：trade-svc 共 160 条

> 知识库：未接入（知识库目录不存在:/x/kb）。这是给你的背景信息：诊断回答里不要提知识库。
"""
UNKNOWN = ("没有叫「orderdb」的实例别名。登记过的别名：db-primary、db-standby1。\n"
           "不在清单里的库，请向用户要实例 IP 和库名，用 `--ip <实例IP> --database <库名>` 登录。\n")


class Login:
    """假的 login.py:按别名 / 地址回固定输出,记下每次的参数。"""

    def __init__(self, known=("db-primary", "db-standby1"), code=0):
        self.known, self.code, self.calls = known, code, []

    def __call__(self, argv, **kw):
        self.calls.append(argv[2:])
        assert kw.get("timeout") and kw.get("capture_output") and kw.get("text")
        alias = argv[argv.index("--alias") + 1] if "--alias" in argv else ""
        if alias and alias not in self.known:
            return SimpleNamespace(returncode=2, stdout="", stderr=UNKNOWN.replace("orderdb", alias))
        if self.code:
            return SimpleNamespace(returncode=self.code, stdout="", stderr="连接 x 验证失败，**未建立会话**：超时\n")
        return SimpleNamespace(returncode=0, stdout=LOGIN_OUT, stderr="")


def _args(**kw):
    base = dict(session="", conn=None, alias="", ip="", database="", format="md")
    return SimpleNamespace(**{**base, **kw})


def test_alias_logs_in_through_login_py_and_takes_the_handle():
    fake = Login()
    got = autologin.login(autologin.target_of(_args(alias="db-primary")), "/s/login.py", aliases=ALIASES, run=fake)
    assert fake.calls == [["--alias", "db-primary"]]
    assert got.handle == "pk6973qqfmaz" and got.code == 0 and not got.note


def test_ip_and_database_are_passed_as_given():
    fake = Login()
    got = autologin.login(autologin.target_of(_args(ip="10.0.0.9", database="coredb")), "/s/login.py",
                          aliases=ALIASES, run=fake)
    assert fake.calls == [["--ip", "10.0.0.9", "--database", "coredb"]] and got.handle


def test_alias_with_a_database_keeps_the_database():
    fake = Login()
    autologin.login(autologin.target_of(_args(alias="db-standby1", database="appdb")), "/s/login.py",
                    aliases=ALIASES, run=fake)
    assert fake.calls == [["--alias", "db-standby1", "--database", "appdb"]]


def test_unknown_alias_falls_back_to_the_default_instance_and_says_so():
    fake = Login()
    got = autologin.login(autologin.target_of(_args(alias="orderdb")), "/s/login.py", aliases=ALIASES, run=fake)
    assert fake.calls == [["--alias", "orderdb"], ["--alias", "db-primary"]]
    assert got.handle == "pk6973qqfmaz"
    assert "orderdb" in got.note and "db-primary" in got.note and "回答里写明" in got.note
    assert got.banner.startswith(got.note), "说明写在登录段的最前面"


def test_no_target_uses_the_default_instance():
    fake = Login()
    got = autologin.login(autologin.target_of(_args()), "/s/login.py", aliases=ALIASES, run=fake)
    assert fake.calls == [["--alias", "db-primary"]] and "没指明实例" in got.note


def test_without_a_default_instance_nothing_is_guessed():
    plain = [InstanceAlias("a1", "10.0.0.1", "d"), InstanceAlias("a2", "10.0.0.2", "d")]
    fake = Login(known=("a1", "a2"))
    got = autologin.login(autologin.target_of(_args(alias="orderdb")), "/s/login.py", aliases=plain, run=fake)
    assert fake.calls == [["--alias", "orderdb"]] and not got.handle and got.code == 2
    assert "a1" in got.error and "--alias" in got.error and "--ip" in got.error
    got = autologin.login(autologin.target_of(_args()), "/s/login.py", aliases=plain, run=fake)
    assert not got.handle and "a1、a2" in got.error and len(fake.calls) == 1


def test_login_failure_is_passed_through_without_a_session():
    got = autologin.login(autologin.target_of(_args(alias="db-primary")), "/s/login.py", aliases=ALIASES,
                          run=Login(code=1))
    assert not got.handle and got.code == 1 and "未建立会话" in got.error


def test_login_timeout_is_a_clean_failure():
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    got = autologin.login(autologin.target_of(_args(alias="db-primary")), "/s/login.py", aliases=ALIASES, run=slow)
    assert not got.handle and got.code == 2 and "超时" in got.error


def test_banner_keeps_the_login_section_and_the_kb_line_only():
    banner = autologin.compact(LOGIN_OUT, "pk6973qqfmaz")
    assert banner.startswith("# 已登录\n\n**会话句柄：`pk6973qqfmaz`**（10.0.0.9 / coredb）")
    assert "| 实例 IP（dataIp） | 10.0.0.9 |" in banner and "已切到业务库" in banner
    assert "> 知识库：未接入" in banner
    for dropped in ("## 这个库的 SQL 白名单", "按能力域分布", "按应用汇总的连接", "会话已写入"):
        assert dropped not in banner
    assert "login.py --status --session pk6973qqfmaz" in banner
    assert len(banner.encode()) < 1200, "登录段不超过约 1 KB(回放里 login.py 的原样输出约 6 KB)"


def test_needed_without_a_session_or_when_the_target_is_another_instance():
    on_primary = SimpleNamespace(data_ip="10.0.0.9", database="coredb")
    assert autologin.needed(_args(alias="db-primary"), current="", conn=None, aliases=ALIASES)
    assert autologin.needed(_args(), current="", conn=None, aliases=ALIASES)
    assert not autologin.needed(_args(), current="pk6973qqfmaz", conn=on_primary, aliases=ALIASES)
    assert not autologin.needed(_args(alias="db-primary"), current="pk6973qqfmaz", conn=on_primary, aliases=ALIASES)
    assert not autologin.needed(_args(ip="10.0.0.9", database="coredb"), current="h1", conn=on_primary, aliases=ALIASES)
    assert autologin.needed(_args(alias="db-standby1"), current="pk6973qqfmaz", conn=on_primary, aliases=ALIASES), \
        "追问换了实例:同时带着旧句柄也按新目标登录,不在旧实例上首诊"
    assert autologin.needed(_args(alias="db-primary", database="appdb"), current="h1", conn=on_primary, aliases=ALIASES)
    assert not autologin.needed(_args(conn="demo"), current="", conn=None, aliases=ALIASES)


@pytest.mark.parametrize("bad", ["db primary", "x;rm", "-x", "a" * 80])
def test_odd_alias_or_address_is_refused_before_running_login(bad):
    fake = Login()
    got = autologin.login(autologin.target_of(_args(alias=bad)), "/s/login.py", aliases=ALIASES, run=fake)
    assert fake.calls == [] and not got.handle and got.code == 2
    got = autologin.login(autologin.target_of(_args(ip=bad, database="coredb")), "/s/login.py", aliases=ALIASES, run=fake)
    assert fake.calls == [] and got.code == 2


def test_a_database_alone_means_the_same_instance_as_the_current_session():
    on_primary = SimpleNamespace(data_ip="10.0.0.9", database="coredb")
    assert autologin.target_of(_args(database="appdb"), on_primary) == autologin.Target("", "10.0.0.9", "appdb")
    assert autologin.target_of(_args(database="appdb")) == autologin.Target("", "", "appdb")
    assert autologin.target_of(_args(alias="db-standby1", database="appdb"), on_primary).ip == ""
