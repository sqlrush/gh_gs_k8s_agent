"""登录表格里的「登录时数据库时间」(1.7.2 rc7,gaussdb-login login._db_clock_rows)。

模型常拿容器的 date 换算首诊时段,容器的时区和钟可能与库差好几个小时。登录表格给出登录那一刻的库钟点:
按建档时测得的库钟偏移推算,带上库时区;档案里没有测得的偏移时不出这一行(不拿本机时间冒充库时刻)。
两种模式的表格同样有这一行,紧跟在数据库版本、登录账号后面。
  · 标签写明是「登录时」的值:会话复用时它已过时,不能当「现在」换算时段;
  · diagnose SKILL.md 的时间指引写明时段以首诊自己按库钟取到的此刻为准,不拿登录表格那一行换算。
"""
import datetime as dt
import importlib.util
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-login" / "scripts"
sys.path.insert(0, str(_ROOT))

from common.config import Connection  # noqa: E402
from common.env_profile.schema import DbClock, EnvProfile, VersionLayer  # noqa: E402


def _load():
    spec = importlib.util.spec_from_file_location("login_db_clock_under_test", _SCRIPTS / "login.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


login = _load()
FIXED_UTC = dt.datetime(2026, 12, 17, 2, 53, 7)
ROW = "登录时数据库时间"
DIAGNOSE_SKILL = _ROOT / "skills" / "gaussdb-diagnose" / "SKILL.md"


def _profile(offset_min=480, zone="PRC"):
    return EnvProfile(version_layer=VersionLayer(db_timezone=zone),
                      db_clock=DbClock(offset_min=offset_min, measured_utc="2026-12-17T02:00:00Z"))


def _row(out, key):
    return next((line for line in out.splitlines() if line.startswith("| %s |" % key)), "")


def _fixed_clock(monkeypatch):
    monkeypatch.setattr(login.dbclock, "utc_now", lambda: FIXED_UTC)


def test_the_row_carries_the_db_clock_and_its_time_zone(monkeypatch):
    _fixed_clock(monkeypatch)
    assert login._db_clock_rows(_profile()) == [[ROW, "2026-12-17 10:53:07（库时区 PRC）"]]
    assert login._db_clock_rows(_profile(zone="")) == [[ROW, "2026-12-17 10:53:07（库时区）"]]


def test_the_label_says_it_is_the_login_time_value():
    """会话复用时登录那一刻的库钟点已过时:标签要看得出是「登录时」的值,不叫「此刻」「现在」。"""
    assert login.DB_CLOCK_ROW == ROW
    assert "登录时" in ROW and "此刻" not in ROW and "现在" not in ROW


def test_the_diagnose_time_guide_puts_the_triage_clock_first():
    """时间指引:时段以首诊自己按库钟取到的此刻为准;登录表格那一行只是登录时的值,不拿它当「现在」换算。"""
    text = DIAGNOSE_SKILL.read_text(encoding="utf-8")
    assert "时段以首诊自己取到的库时间为准" in text and "首诊每次运行都按库钟重算此刻" in text
    assert "「%s」只是登录那一刻的值" % ROW in text and "不要拿它当「现在」换算" in text
    assert "「数据库此刻」" not in text, "不再把登录表格那一行说成库此刻"


def test_no_row_without_a_measured_offset():
    assert login._db_clock_rows(None) == []
    assert login._db_clock_rows(_profile(offset_min=None)) == [], "没测到偏移:不拿本机时间冒充库时刻"


def test_both_login_tables_show_the_row_after_the_basics(monkeypatch):
    _fixed_clock(monkeypatch)
    facts = login.sessinfo.Facts(version="openGauss 5.0.0 build a07d57c3", account="diag", role="主库")
    direct = Connection(name="og5", type="opengauss", host="127.0.0.1", port=5433, database="appdb",
                        user="diag", driver="psycopg2", app="core")
    out = login._describe(direct, "连接正常", "/tmp/s.yaml", facts.role, facts=facts, profile=_profile())
    assert _row(out, ROW) == "| 登录时数据库时间 | 2026-12-17 10:53:07（库时区 PRC） |"
    lines = out.splitlines()
    assert lines.index(_row(out, "登录账号")) + 1 == lines.index(_row(out, ROW))
    api = Connection(name="10-0-0-9-postgres", type="gaussdb", host="h", port=1, database="postgres",
                     user="grmp", driver="grmp", data_ip="10.0.0.9", app="api")
    out = login._describe(api, "连接正常", "/tmp/s.yaml", facts.role, facts=facts, names=[], profile=_profile())
    assert re.search(r"^\| 登录时数据库时间 \| 2026-12-17 10:53:07（库时区 PRC） \|$", out, re.M)


def test_tables_without_a_profile_are_unchanged():
    facts = login.sessinfo.Facts(version="openGauss 5.0.0 build a07d57c3", account="diag", role="主库")
    direct = Connection(name="og5", type="opengauss", host="127.0.0.1", port=5433, database="appdb",
                        user="diag", driver="psycopg2", app="core")
    out = login._describe(direct, "连接正常", "/tmp/s.yaml", facts.role, facts=facts)
    assert ROW not in out
