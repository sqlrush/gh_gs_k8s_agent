"""空闲连接大户:几乎全空闲、闲置很久、最晚一条刚建立时,写明「疑似连接泄漏」(1.6.1-r2)。

原先这条只写「应用 X 占着 N 个空闲连接…；空闲连接还在新增（连接取走后没有归还或连接池上限过大）」:应用名和「没有归还」
隔着分号,「上限过大」又和「没有归还」并列,读的人两头都写,产品从没下过泄漏的判断。连接池正常复用时,手里有几百条
空闲连接就不会再新建;还在新建,说明空闲连接在应用侧借出未还。钉住:
  1. 条件都满足(空闲占该应用连接 ≥ LEAK_IDLE_SHARE、最晚一条 < FRESH_CONN_S、最早一条 ≥ LEAK_OLDEST_S、空闲最长
     ≥ LEAK_IDLE_S):以应用名开头,同一小句里写「疑似连接泄漏（取走的连接没有归还）」,并说明池上限过大不是还在新建的原因;
  2. 缺任意一条(空闲最长只有几分钟 = 池在轮流复用),或旧白名单没有时间列:原措辞一字不改;
  3. 判定阈值是常量,边界值按「≥ / <」取;
  4. 疑似泄漏时候选标题以应用名开头、写「取走的连接没有归还」(是摘要开头的原文,不带「疑似」,当已确证根因提交时
     证据门不退回),P0 处置写「请 X 的负责人修复连接泄漏」;不成立时标题与处置一字不改。
"""
import re
import types

import pytest

from common.triage import conn_mix

CLAUSE = re.compile(r"[^。！？；\n]+")


def _row(app="app-a", state="idle", n=300, oldest=7200, newest=20, idle=7000):
    return {"datname": "db1", "usename": "u", "app_name": app, "client_ip": "10.0.0.1", "state": state,
            "conn_cnt": n, "max_xact_sec": 0, "oldest_conn_sec": oldest, "newest_conn_sec": newest, "max_idle_sec": idle}


def _idle(rows, limit=None):
    """limit 缺省取此刻客户端连接数(使用率 100%):空闲连接大户只在逼近上限时才记(见 test_triage_conn_near_limit_units)。"""
    facts = conn_mix.evidence(rows, limit or str(sum(r["conn_cnt"] for r in rows)))
    return next(f for f in facts if f["source"] == conn_mix.IDLE_SOURCE)


def _same_clause(text, *words):
    return any(all(w in clause for w in words) for clause in CLAUSE.findall(text))


def test_all_three_conditions_name_the_app_and_the_leak_in_one_clause():
    rows = [_row(n=290), _row(state="active", n=5, oldest=7200, newest=20, idle=0), _row("app-b", "active", 100)]
    fact = _idle(rows)
    summary = fact["summary"]
    assert summary.startswith(conn_mix.LEAK_HEAD % "app-a" + "；它（数据库账号 u）占着 290 个空闲连接（该应用共 295 个连接；")
    assert _same_clause(summary, "app-a", "疑似连接泄漏", "没有归还")
    assert summary.endswith("；" + conn_mix.LEAK_TAIL)
    assert "空闲连接最早一条已连 2.0 小时、最晚一条 20 秒前建立" in summary
    assert "空闲连接还在新增" not in summary and "没有归还或连接池上限过大" not in summary
    assert (fact["objects"], fact["value"], fact["metric"]) == (("app-a", "u"), 290, conn_mix.IDLE_METRIC)  # 账号跟在后面(rc9)


def _old_wording(fact, name="app-a"):
    return fact["summary"].startswith("应用 %s（数据库账号 u）占着 " % name) and "疑似连接泄漏" not in fact["summary"]


@pytest.mark.parametrize("rows, growing", [
    ([_row(n=280), _row(state="active", n=20, oldest=7200, newest=20, idle=0)], True),   # 空闲只占 93.3%
    ([_row(newest=conn_mix.FRESH_CONN_S)], False),                                         # 最晚一条不算刚建立
    ([_row(oldest=conn_mix.LEAK_OLDEST_S - 1)], True),                                     # 最早一条不到 1 小时
    ([_row(oldest=500000, idle=300)], True),                       # 空闲最长才几分钟:池在轮流复用,不是借出未还
])
def test_missing_any_condition_keeps_the_original_wording(rows, growing):
    fact = _idle(rows)
    assert _old_wording(fact)
    assert ("空闲连接还在新增（连接取走后没有归还或连接池上限过大）" in fact["summary"]) is growing


def _g(conn=100, idle=95, oldest=9999, newest=1, idled=9999):
    return {"conn_cnt": conn, "idle_cnt": idle, "idle_oldest_sec": oldest, "idle_newest_sec": newest, "max_idle_sec": idled}


def test_boundaries_are_inclusive_where_the_rule_says_so():
    assert conn_mix.suspected_leak(_g(oldest=conn_mix.LEAK_OLDEST_S, newest=conn_mix.FRESH_CONN_S - 1,
                                      idled=conn_mix.LEAK_IDLE_S))
    assert not conn_mix.suspected_leak(_g(idle=94))
    assert not conn_mix.suspected_leak(_g(conn=0, idle=0))
    assert not conn_mix.suspected_leak(_g(idled=conn_mix.LEAK_IDLE_S - 1))


def test_old_whitelist_without_time_columns_keeps_the_original_wording():
    rows = [{k: v for k, v in _row(n=200).items() if not k.endswith("_conn_sec") and k != "max_idle_sec"}]
    fact = _idle(rows, "240")
    assert _old_wording(fact) and fact["summary"].endswith("导致连接数逼近上限") and "已连" not in fact["summary"]
    for missing in ("idle_oldest_sec", "idle_newest_sec", "max_idle_sec"):
        assert not conn_mix.suspected_leak({**_g(), missing: None})


def test_unset_app_name_is_named_the_same_way():
    fact = _idle([_row(app="")])
    assert fact["summary"].startswith(conn_mix.LEAK_HEAD % conn_mix.app_conns.UNSET_APP)


# ---------------------------------------------------------------- 候选标题与 P0 处置
from common.evidence.ledger import from_triage_pack  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402
from common.triage import pack, running_sql, summary  # noqa: E402
from common.triage.candidates import action_candidates  # noqa: E402

CONN_Q = "连接数快到上限了，是谁占的？"
NEAR_LIMIT_ENV = types.SimpleNamespace(param_layer={"max_connections": "400"})   # 两个用例都是 400 个连接,使用率 100%


class _Runner:
    def __init__(self, rows):
        self.rows = rows

    def run(self, name, values=None):
        return list(self.rows) if name == conn_mix.SCRIPT else []


def _template(tmp_path, monkeypatch, rows):
    monkeypatch.setattr(running_sql, "SAMPLE_INTERVAL_S", 0.0)
    result = pack.collect_triage(_Runner(rows), query_text=CONN_Q, env_profile=NEAR_LIMIT_ENV, kb_dir=tmp_path / "none",
                                 detail_dir=tmp_path)
    item = next(ev for ev in result.evidence if ev.source == conn_mix.IDLE_SOURCE)
    cause = next(c for c in result.candidate_causes if c["candidate_id"] == item.id)
    fix = next(c for c in action_candidates(result) if c["candidate_id"] == "A-%s-APP" % item.id)["action"]
    template = summary.build_judgment_template(result)
    submitted = prepare_submission(from_triage_pack(result, query_text=CONN_Q), template)
    return item, cause, fix, submitted


def test_a_suspected_leak_names_the_app_and_the_leak_in_the_title_and_the_p0_fix(tmp_path, monkeypatch):
    item, cause, fix, submitted = _template(tmp_path, monkeypatch, [_row(), _row("app-b", "active", 100)])
    assert cause["title"] == conn_mix.LEAK_TITLE % "app-a" and item.summary.startswith(cause["title"])   # 标题是摘要原文
    assert _same_clause(cause["title"], "app-a", "没有归还") and "疑似" not in cause["title"]   # 已确证根因不带未确证措辞
    assert (fix["priority"], fix["text"]) == ("P0", conn_mix.LEAK_FIX % "app-a 的负责人")
    assert _same_clause(fix["text"], "app-a", "连接泄漏")
    assert submitted.result.ok, submitted.result.violations
    root = submitted.judgment.confirmed_root_causes()[0]
    assert root.title == cause["title"]                                                      # 证据门没退回标题
    assert not [c for c in submitted.corrections if c.field.startswith("root_causes") and "未证实" in c.reason]


def test_without_a_suspected_leak_the_title_and_fix_are_unchanged(tmp_path, monkeypatch):
    rows = [_row(idle=300), _row("app-b", "active", 100)]                                    # 空闲最长才几分钟
    item, cause, fix, submitted = _template(tmp_path, monkeypatch, rows)
    assert not conn_mix.leak_named(item) and cause["title"] == conn_mix.IDLE_TITLE
    assert fix["text"].startswith("请app-a 的负责人核对连接池的上限与连接归还") and "连接泄漏" not in fix["text"]
    assert submitted.result.ok, submitted.result.violations
