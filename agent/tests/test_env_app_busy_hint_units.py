"""登录摘要「按应用汇总的连接」:活跃连接像故障现象时,给那个应用补一句先跑首诊 / 锁等待的提示。

盲测里模型只跑了登录,就按这一行答了「谁占了连接」(空闲最多的那个应用),漏掉了另一个应用成百条活跃连接
其实全在等锁。连接逼近上限、或某个应用同时活跃成百条,是故障现象,要先看它们在等什么。钉住:
  1. 某个应用同时活跃达到 BUSY_ACTIVE_ABNORMAL 条时,不论上限,在它后面补提示;只是空闲多的应用不补;
  2. 全部连接达到可用上限(max_connections − sysadmin_reserved_connections)的 BUSY_NEAR_LIMIT_PCT% 以上、
     且某个应用活跃达到 BUSY_ACTIVE_NEAR_LIMIT 条时也补,并写明已到上限的多少;没到上限时同样的活跃数不补;
  3. 排在展示上限之后、但满足条件的应用照样列出并带提示,不藏进「另有 N 个应用」;
  4. 登录摘要从参数层取上限传进来;取不到 max_connections 时只按第 1 条判断;
  5. 阈值是常量;login 的 SKILL.md 写明这种情况不能只凭这一行作答,要先跑首诊。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.env_profile import apps, parsers, schema  # noqa: E402

TOTALS = "按应用汇总的连接"
HINT = "【注意：同时活跃"
ABN, NEAR, PCT = apps.BUSY_ACTIVE_ABNORMAL, apps.BUSY_ACTIVE_NEAR_LIMIT, apps.BUSY_NEAR_LIMIT_PCT


def _row(app, ip, state, cnt):
    return {"datname": "appdb", "usename": "app", "app_name": app, "client_ip": ip, "state": state,
            "conn_cnt": str(cnt), "max_xact_sec": "0", "oldest_conn_sec": "600", "newest_conn_sec": "60",
            "max_idle_sec": "30" if state == "idle" else "0"}


def _rows(busy_active, idle_cnt=0, extra_apps=0):
    rows = [_row("svc-busy", "192.0.2.10", "active", busy_active), _row("svc-busy", "192.0.2.10", "idle", 2)]
    if idle_cnt:
        rows.append(_row("svc-idle", "192.0.2.20", "idle", idle_cnt))
    rows += [_row("svc-x%02d" % i, "192.0.2.%d" % (30 + i), "idle", busy_active + 10 + 5 * (extra_apps - i))
             for i in range(extra_apps)]           # 都比 svc-busy 多,把它挤到后面
    return apps.parse_app_rows(rows)


def _line(text):
    return next(ln for ln in text.splitlines() if TOTALS in ln)


def _segment(line, app):
    """这一行里某个应用的那一段(到下一个应用之前)。"""
    start = line.index(app + " 共")
    nxt = [line.index("；svc-", start + 1)] if "；svc-" in line[start + 1:] else []
    return line[start:nxt[0]] if nxt else line[start:]


# ---------------------------------------------------------------- 1. 活跃数明显异常
def test_an_app_with_hundreds_of_active_connections_gets_the_hint_without_a_limit():
    line = _line(apps.summary_line(_rows(ABN, idle_cnt=ABN * 3)))
    busy = _segment(line, "svc-busy")
    assert HINT in busy and "同时活跃 %d 条，多半在等锁或卡在慢 SQL" % ABN in busy
    assert "gaussdb-diagnose triage" in busy and "gaussdb-lockwait" in busy and "不能只凭这一行作答" in busy
    assert HINT not in _segment(line, "svc-idle")
    assert line.count(HINT) == 1


def test_just_below_the_abnormal_threshold_without_a_limit_no_hint():
    assert HINT not in _line(apps.summary_line(_rows(ABN - 1, idle_cnt=ABN)))


# ---------------------------------------------------------------- 2. 逼近上限
def test_near_the_limit_a_busy_app_gets_the_hint_with_the_usage():
    rows = _rows(NEAR, idle_cnt=400)
    total = NEAR + 2 + 400
    limit = int(total * 100 / PCT)                     # 全部连接正好在上限的 PCT% 以上
    line = _line(apps.summary_line(rows, conn_limit=limit))
    busy = _segment(line, "svc-busy")
    pct = 100.0 * total / limit
    assert "同时活跃 %d 条，全部连接 %d 条已到可用上限 %d 的 %.0f%%" % (NEAR, total, limit, pct) in busy
    assert HINT not in _segment(line, "svc-idle")


def test_same_activity_far_from_the_limit_gives_no_hint():
    rows = _rows(NEAR, idle_cnt=400)
    assert HINT not in _line(apps.summary_line(rows, conn_limit=(NEAR + 402) * 4))


def test_near_the_limit_but_few_active_gives_no_hint():
    rows = _rows(NEAR - 1, idle_cnt=400)
    assert HINT not in _line(apps.summary_line(rows, conn_limit=NEAR + 401))


def test_busy_hint_unit():
    g = {"states": {"active": ABN}}
    assert apps.busy_hint(g, ABN, None).startswith(HINT)
    assert apps.busy_hint({"states": {"idle": ABN * 5}}, ABN * 5, ABN * 5) == ""
    assert apps.busy_hint({"states": {}}, 0, 0) == ""
    assert "已到可用上限" in apps.busy_hint({"states": {"active": NEAR}}, 90, 100)
    assert apps.busy_hint({"states": {"active": NEAR}}, 79, 100) == ""


# ---------------------------------------------------------------- 3. 排在后面也不藏
def test_a_busy_app_beyond_the_display_limit_is_still_listed():
    rows = _rows(ABN, extra_apps=apps.TOP_APPS + 2)
    groups = apps.by_app(rows)
    assert [g["app_name"] for g in groups].index("svc-busy") >= apps.TOP_APPS     # 按条数排在展示上限之后
    line = _line(apps.summary_line(rows))
    assert HINT in _segment(line, "svc-busy")
    assert "另有 2 个应用" in line                                             # 被挤出的是两个普通应用


# ---------------------------------------------------------------- 4. 登录摘要从参数层取上限
def _profile(params):
    layer = schema.ConfigLayer(apps=_rows(NEAR, idle_cnt=400))
    return schema.EnvProfile(instance_key="k", config_layer=layer,
                             param_layer=schema.ParamLayer(groups={"conn": params}))


def test_login_summary_uses_max_connections_minus_reserved():
    total = NEAR + 402
    text = parsers.format_login_summary(_profile({"max_connections": str(total + 3),
                                                  "sysadmin_reserved_connections": "3"}))
    assert "已到可用上限 %d 的 100%%" % total in _line(text)


def test_login_summary_without_max_connections_falls_back_to_the_absolute_rule():
    assert HINT not in _line(parsers.format_login_summary(_profile({})))


def test_client_conn_limit_rules():
    limit = parsers._client_conn_limit
    assert limit(schema.ParamLayer(groups={"c": {"max_connections": "1000", "sysadmin_reserved_connections": "3"}})) == 997
    assert limit(schema.ParamLayer(groups={"c": {"max_connections": "200"}})) == 200
    assert limit(schema.ParamLayer(groups={"c": {"max_connections": "abc"}})) is None
    assert limit(schema.ParamLayer()) is None
    assert limit(schema.ParamLayer(groups={"c": {"max_connections": "5", "sysadmin_reserved_connections": "9"}})) == 5


# ---------------------------------------------------------------- 5. 常量与技能说明
def test_thresholds_are_constants_and_consistent():
    assert 0 < NEAR < ABN and 0 < PCT < 100


def test_login_skill_says_not_to_answer_from_this_line_alone():
    text = (_ROOT / "skills" / "gaussdb-login" / "SKILL.md").read_text(encoding="utf-8")
    para = next(p for p in text.split("\n\n") if p.startswith("摘要里的「按应用汇总的连接」"))
    assert "「谁占的」按这一行数" in para
    assert "不能只凭这一行作答" in para and "先跑首诊" in para and "gaussdb-diagnose triage" in para
    assert "锁等待、慢 SQL" in para and "只建不关" in para
    assert "时按这一行答" not in para
