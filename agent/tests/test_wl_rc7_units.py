"""L0 · v1.7.2 rc7:白名单检索、记账与对象核对的修正。

  · 草稿能解析、但「要什么」点名的列不在草稿的数据来源里:按列字典找到它所属的视图加配(列提示写明),
    配上的条目只算覆盖点名的列;同名但不予执行的条目不排在它前面;
  · 按现象检索:「下一步」按相关视图逐个交代,排第一的视图有可执行条目就执行它,读不到的视图给申请草稿;
    只靠现象配上的候选不叫人「先用技能」,登录、应急类条目更不作「先用」的对象;
  · 正文未知、按名称看可能覆盖的不予执行条目(may_cover):写明不予执行、预填申请的「现在缺什么」,带台账时记进台账;
  · 记账:SQL 文本类的格放宽到 160 字,读数写在语句前面(record 回显截短时读数还在),整行仍有上限;
  · 对象核对:白名单取数记的「列=值」对象拆开后再配;
  · 列字典带审计类函数的输出列(不当作现象相关视图);数据来源不在字典里时申请写法标「列名未核对」;
  · 申请:以真实库上的执行计划预检为准 —— 预检报列不存在才退回(结合列字典提示可能写错);预检没做成时
    本地列字典里查不到的列写进预检说明、不退回;这类列不当作已覆盖;放行开关只改说明的写法并留痕;
  · 计数类列名(cnt、conns…)的读数能支撑「N 个」;
  · 按现象检索:主库、备库这类角色词只作上下文,有复制语义的词时才配复制类视图;
    单独的「延迟」按耗时配,和复制语义的词或备库一类的角色词同句才是复制延迟(两份清单同一来源);
  · 按现象检索:只有主视图(点名的、与第一名几乎并列的、同一概念上覆盖更全的)读不到才给申请写法,
    后面的视图读不到只作交代;
  · 预检报错里「列不存在」的识别:中间件的参数、请求字段不存在不算;中文列名、「列名」写法、引号里带空格都认;
  · 产品代码的注释用占位写法,不写具体对象名;
  · 按名称看可能覆盖的不予执行条目:申请预填句、台账、素材、兜底都写成「按名称看可能取得到(正文未知、未核实)」,
    和已核实能取到的分开。
"""
import dataclasses
import pathlib
import re
import sys
from types import SimpleNamespace

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))

from common.evidence import grounding, load_ledger, lock_scope, save_ledger, skillrec, wl_proposals  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.skillrecord import whitelist as wlrec  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import cmds, match, settings, symptoms, syscols  # noqa: E402
from common.wl.localdefs import LocalDef  # noqa: E402
from test_wl_cli_units import Client, Runner, _run, env  # noqa: E402,F401  (env 是 pytest 夹具)


def _cat(*ops, local=None, owners=None):
    return cat.build([Operation(i, n, "SQL", body) for i, n, body in ops], settings.load({}), local=local or {},
                     owners=owners or {})


def _by_id(cands):
    return {c.entry.id: c for c in cands}


# ---------------------------------------------------------------- 「要什么」点名、草稿里没有的列

DB_INFO = ("56", "查看数据库相关信息 1", "SELECT datname, datconnlimit FROM pg_database")
DB_TRAP = ("57", "查看数据库相关信息 1", "SELECT datname, datconnlimit, pg_terminate_backend(1) AS t FROM pg_database")
ROLES = ("158", "查看角色", "SELECT rolname, rolconnlimit FROM pg_roles")
LIMIT_NEED = "报错账号与所在库的连接上限 rolconnlimit、datconnlimit 与当前连接数"
LIMIT_DRAFT = ("SELECT r.rolname, r.rolconnlimit, count(a.pid) FROM pg_roles r JOIN pg_stat_activity a "
               "ON a.usename = r.rolname GROUP BY 1, 2")


def test_a_named_column_outside_the_draft_brings_in_the_entry_of_its_view():
    catalog = _cat(DB_INFO, DB_TRAP, ROLES)
    res = match.search_full(catalog.entries, LIMIT_NEED, LIMIT_DRAFT)
    assert "「要什么」里的列 datconnlimit 属于 pg_database，已按 pg_database 加配" in res.notes
    got = _by_id(res.candidates)
    assert got["56"].verdict == match.PARTIAL and not got["56"].covered
    assert got["56"].how.startswith("只覆盖「要什么」里点名的列 datconnlimit（pg_database）")
    step = match.next_step(res.candidates, match.uncovered_sources(catalog.entries, res.draft), True, LIMIT_NEED)
    assert step.startswith("#56（查看数据库相关信息 1）只部分覆盖") and "datconnlimit：先执行它取这几列" in step


def test_a_same_named_entry_that_will_not_run_does_not_rank_ahead():
    res = match.search_full(_cat(DB_TRAP, DB_INFO, ROLES).entries, LIMIT_NEED, LIMIT_DRAFT)
    ids = [c.entry.id for c in res.candidates]
    assert ids.index("56") < ids.index("57")
    trap = _by_id(res.candidates)["57"]
    assert trap.verdict == match.NOT_RUNNABLE and not trap.covered and not trap.may_cover


def test_no_extra_draft_when_the_column_is_in_the_draft_or_the_source_is_unknown():
    from common.wl import sqlparse
    with_col = sqlparse.parse("SELECT datname, datconnlimit FROM pg_database")
    assert match.need_column_drafts(with_col, "各库的连接上限 datconnlimit") == ([], [])
    unknown = sqlparse.parse("SELECT a, b FROM app_audit_log")
    assert match.need_column_drafts(unknown, LIMIT_NEED) == ([], [])


# ---------------------------------------------------------------- 按现象检索

ACTIVITY = ("8001", "adhoc.activity", "SELECT * FROM pg_stat_activity")
DATABASE = ("8004", "adhoc.database", "SELECT * FROM pg_stat_database")
CONFLICTS = ("601", "查看备库冲突", "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts")
WIDE_NEED = "备库上长查询报表被中断，统计数据库恢复冲突恢复取消计数和取消语句数，recovery conflict cancel 次数，以及会话等待事件"
STANDBY_NEED = "备库上查询被取消 canceling statement due to conflict with recovery"


def _symptom(catalog, need):
    res = match.search_full(catalog.entries, need, "")
    assert res.by_symptom
    rel = match.related_readers(catalog.entries, res.related, need)
    unc = match.uncovered_related(catalog.entries, res.related)
    return res, rel, unc


def test_the_second_related_view_without_an_entry_gives_a_proposal():
    res, rel, unc = _symptom(_cat(ACTIVITY, DATABASE), WIDE_NEED)
    views = [v for v, _ids, _primary in rel]
    assert views[0] == "pg_stat_activity" and "pg_stat_database_conflicts" in views[1:]
    assert "pg_stat_database_conflicts" in unc and "pg_stat_activity" not in unc
    step = match.next_step(res.candidates, unc, False, WIDE_NEED, rel)
    assert "视图 pg_stat_activity：条目 #8001 可读，用它执行" in step
    assert "视图 pg_stat_database_conflicts：白名单里没有能读它的条目" in step and "先用" not in step
    assert match.wants_proposal(res.candidates, unc, False, WIDE_NEED, rel)


def test_cli_drafts_the_proposal_on_the_first_view_nobody_reads(env):
    env["runner"] = Runner(Client([Operation(*ACTIVITY[:2], "SQL", ACTIVITY[2]),
                                   Operation(*DATABASE[:2], "SQL", DATABASE[2])]))
    code, out, _t, _e = _run(["search", "--need", WIDE_NEED, "--format", "json"])
    assert code == 0 and "pg_stat_database_conflicts" in out["uncovered_sources"]
    assert "FROM pg_stat_database_conflicts" in out["propose_template"]
    assert "下面有按它拟的草稿" in out["next"]


def test_the_top_view_with_a_runnable_entry_is_still_executed():
    res, rel, unc = _symptom(_cat(CONFLICTS, ACTIVITY), STANDBY_NEED)
    assert rel[0] == ("pg_stat_database_conflicts", ("601",), True)
    step = match.next_step(res.candidates, unc, False, STANDBY_NEED, rel)
    assert step.startswith("与现象最相关的视图有可执行条目，先执行它；")
    assert "视图 pg_stat_database_conflicts：条目 #601 可读，用它执行（run --id 601" in step


def test_primary_views_are_named_ones_or_near_ties_of_the_first():
    assert match.PRIMARY_RATIO == 0.95
    assert match.primary_views(symptoms.related_views(WIDE_NEED), WIDE_NEED) == (
        "pg_stat_activity", "pg_stat_database_conflicts")                  # 两者几乎并列,第三名差得多
    assert match.primary_views(symptoms.related_views(STANDBY_NEED), STANDBY_NEED) == ("pg_stat_database_conflicts",)
    rel = (symptoms.RelatedView("pg_stat_bgwriter", 10.0, ()), symptoms.RelatedView("pg_stat_replication", 5.0, ()))
    assert match.primary_views(rel, "") == ("pg_stat_bgwriter",)
    assert match.primary_views(rel, "顺带看 pg_stat_replication 的 sent_lsn") == ("pg_stat_bgwriter", "pg_stat_replication")
    assert match.primary_views((), "pg_stat_replication") == ()


def test_secondary_views_nobody_reads_do_not_ask_for_a_proposal():
    res, rel, unc = _symptom(_cat(CONFLICTS), STANDBY_NEED)
    assert rel[0] == ("pg_stat_database_conflicts", ("601",), True) and [p for _v, _i, p in rel[1:]] == [False, False]
    assert unc and "pg_stat_database_conflicts" not in unc and match.proposal_views(rel) == []
    step = match.next_step(res.candidates, unc, False, STANDBY_NEED, rel)
    assert "视图 %s：白名单里没有能读它的条目；它和现象的关联比前面的视图弱，前面的数据够下结论就不用为它申请" % unc[0] in step
    assert "propose" not in step
    assert not match.wants_proposal(res.candidates, unc, False, STANDBY_NEED, rel)


def test_cli_gives_no_template_when_only_secondary_views_are_unread(env):
    env["runner"] = Runner(Client([Operation(*CONFLICTS[:2], "SQL", CONFLICTS[2])]))
    code, out, _t, _e = _run(["search", "--need", STANDBY_NEED, "--format", "json"])
    assert code == 0 and out["uncovered_sources"] and "pg_stat_database_conflicts" not in out["uncovered_sources"]
    assert out["propose_template"] == "" and out["propose_notes"] == []


def test_cli_drafts_the_unread_top_view_and_leaves_secondary_ones_out(env):
    env["runner"] = Runner(Client([Operation(*ACTIVITY[:2], "SQL", ACTIVITY[2])]))
    code, out, _t, _e = _run(["search", "--need", STANDBY_NEED, "--format", "json"])
    assert code == 0 and "FROM pg_stat_database_conflicts" in out["propose_template"]
    assert "pg_stat_replication" not in out["propose_template"]
    assert "视图 pg_stat_database_conflicts：白名单里没有能读它的条目，这项数据会改变结论就 propose（下面有按它拟的草稿）" \
        in out["next"]
    assert "视图 pg_stat_replication：白名单里没有能读它的条目；它和现象的关联比前面的视图弱" in out["next"]


LAG_NEEDS = ("主备延迟很大", "复制延迟", "备库延迟高")
CATCHUP = ("8101", "adhoc.catchup", "SELECT * FROM pg_get_senders_catchup_time")


@pytest.mark.parametrize("need", LAG_NEEDS)
def test_a_broader_view_on_the_same_concept_is_primary(need):
    rel = symptoms.related_views(need)
    assert rel[0].view == "pg_get_senders_catchup_time" and rel[1].view == "pg_stat_replication"
    assert rel[1].score < match.PRIMARY_RATIO * rel[0].score                      # 不是几乎并列
    assert symptoms.covers_more("pg_stat_replication", rel[0].view, need)          # 同一概念上命中的词根更多
    assert not symptoms.covers_more(rel[0].view, "pg_stat_replication", need)
    assert not symptoms.covers_more("pg_replication_slots", rel[0].view, need)     # 同一概念、命中的不比第一名多
    assert match.primary_views(rel, need) == ("pg_get_senders_catchup_time", "pg_stat_replication")


@pytest.mark.parametrize("need, primary", [
    (STANDBY_NEED, ("pg_stat_database_conflicts",)),                   # 不同概念:复制视图仍不算
    ("会话等待事件很多 wait event", ("pg_stat_activity",)),               # 同一概念、覆盖不比第一名多
    ("锁等待 lock wait timeout", ("pg_locks",)),
    ("同步备机延迟", ("pg_stat_replication",)),
])
def test_views_that_are_not_broader_stay_secondary(need, primary):
    assert match.primary_views(symptoms.related_views(need), need) == primary


def test_a_broader_view_still_needs_a_fair_score(monkeypatch):
    assert match.BROADER_RATIO == 0.75
    monkeypatch.setattr(symptoms, "covers_more", lambda view, top, need, path=None: True)
    rel = (symptoms.RelatedView("top_view", 10.0, ()), symptoms.RelatedView("low_view", 7.4, ()),
           symptoms.RelatedView("fair_view", 7.6, ()))
    assert match.primary_views(rel, "") == ("top_view", "fair_view")


def test_cli_drafts_the_broader_view_when_only_the_top_one_is_readable(env):
    env["runner"] = Runner(Client([Operation(*CATCHUP[:2], "SQL", CATCHUP[2])]))
    code, out, _t, _e = _run(["search", "--need", "主备延迟很大", "--format", "json"])
    assert code == 0 and "FROM pg_stat_replication" in out["propose_template"]
    assert "视图 pg_stat_replication：白名单里没有能读它的条目，这项数据会改变结论就 propose（下面有按它拟的草稿）" in out["next"]


def _skill_catalog():
    local = {"login.account_privs": LocalDef("login.account_privs", "SELECT roleid, member FROM pg_auth_members",
                                             "login"),
             "emergency.sessions": LocalDef("emergency.sessions", "SELECT pid, usename, state FROM pg_stat_activity",
                                            "emergency"),
             "wait.sessions": LocalDef("wait.sessions", "SELECT pid, wait_event, state FROM pg_stat_activity",
                                       "wait")}
    owners = {"login.account_privs": "gaussdb-login", "emergency.sessions": "gaussdb-emergency",
              "wait.sessions": "gaussdb-waitevent"}
    ops = [("%d" % (130 + i), name, sql.sql) for i, (name, sql) in enumerate(local.items())]
    return _cat(*ops, local=local, owners=owners)


def test_login_and_emergency_entries_are_never_skill_first():
    entries = {e.name: e for e in _skill_catalog().entries}
    assert entries["wait.sessions"].runnable and match.skill_first(entries["wait.sessions"])
    assert not match.skill_first(entries["login.account_privs"])
    assert not match.skill_first(entries["emergency.sessions"])
    res = match.search_full(list(entries.values()), "当前会话", "SELECT pid, usename, state FROM pg_stat_activity")
    assert all(c.verdict != match.USE_SKILL for c in res.candidates if c.entry.name.startswith(("login.", "emergency.")))


def test_a_symptom_search_never_says_use_a_skill_first():
    catalog = _skill_catalog()
    res, rel, unc = _symptom(catalog, "会话等待事件很多 wait event")
    step = match.next_step(res.candidates, unc, False, "会话等待事件很多 wait event", rel)
    assert "先用" not in step and "按与现象相关的视图逐个看" in step


# ---------------------------------------------------------------- 正文未知、可能覆盖的不予执行条目

UNKNOWN = ("601", "查看备库冲突", None)
UNKNOWN_ACTION = ("602", "终止备库冲突会话", None)
CONFL_NEED, CONFL_DRAFT = "备库冲突取消次数", "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts"


def test_an_unknown_body_entry_named_like_the_data_is_a_possible_cover():
    res = match.search_full(_cat(UNKNOWN, UNKNOWN_ACTION, ACTIVITY).entries, CONFL_NEED, CONFL_DRAFT)
    got = _by_id(res.candidates)
    shown = got["601"].to_dict()["summary"]
    assert shown["sources"] == [] and shown["columns"] == []           # 清单里的真实形状:来源、输出列都不知道
    assert got["601"].verdict == match.NOT_RUNNABLE and not got["601"].covered and got["601"].may_cover
    assert not got["602"].may_cover                                     # 名称是动作:属于禁止的类别
    step = match.next_step(res.candidates, [], True, CONFL_NEED)
    assert step.startswith("回答里要写明：白名单里有条目 #601（查看备库冲突）按名称看可能取得到这项数据（正文未知、未核实），"
                           "但因「")
    gap = match.proposal_gap(match.blocked_cover(res.candidates))
    assert gap.startswith("白名单条目 #601（查看备库冲突）按名称看可能取得到这项数据（正文未知、未核实），不予执行：")
    assert gap.endswith("。")
    assert gap + cmds.GAP_HINT in cmds.propose_template(CONFL_DRAFT, gap)
    assert cmds.template_notes(CONFL_DRAFT, gap) == [cmds.GAP_KEPT_NOTE]
    assert wl_proposals.blocked_of([c.to_dict() for c in res.candidates]) == [
        {"id": "601", "name": "查看备库冲突", "reason": got["601"].entry.reason, "basis": wl_proposals.BY_NAME}]


def test_a_verified_cover_keeps_the_plain_wording():
    res = match.search_full(_cat(("604", "查看冲突统计", None)).entries, CONFL_NEED, CONFL_DRAFT)
    verified = dataclasses.replace(res.candidates[0], covered=True, may_cover=False)
    assert match.proposal_gap(verified).startswith("白名单条目 #604（查看冲突统计）不予执行：")
    assert "未核实" not in match.proposal_gap(verified)
    assert "#604（查看冲突统计）可取这项数据，但因「" in match.next_step([verified], [], True, CONFL_NEED)
    assert "basis" not in wl_proposals.blocked_of([verified.to_dict()])[0]


BLOCKED_SEEN = {"id": "701", "name": "查看冲突分项", "reason": "清单里这条的正文不完整（疑似被截断），判不了是否只读，不执行"}
BLOCKED_GUESS = {"id": "702", "name": "查看备库冲突", "reason": "清单不返回这条的正文，内容未知，不执行",
                 "basis": wl_proposals.BY_NAME}


def test_guessed_and_verified_blocked_entries_are_written_apart():
    both = dataclasses.replace(_ledger(), wl_blocked=(BLOCKED_SEEN, BLOCKED_GUESS))
    section = wl_proposals.blocked_section(both).split("\n")
    assert section == [wl_proposals.BLOCKED_TITLE,
                       "- 条目 #701（查看冲突分项）：不予执行，原因「%s」" % BLOCKED_SEEN["reason"].rstrip("。"),
                       wl_proposals.BY_NAME_TITLE,
                       "- 条目 #702（查看备库冲突）：按名称看可能取得到，正文未知、未核实；不予执行，原因「%s」"
                       % BLOCKED_GUESS["reason"]]
    sentence = wl_proposals.blocked_sentence(both).split("\n")
    assert sentence[0] == wl_proposals.BLOCKED_FALLBACK and sentence[2] == wl_proposals.BY_NAME_FALLBACK
    for part in ("「能取到所需数据」一节", "「按名称看可能取得到」一节", "不写成能取到"):
        assert part in wl_proposals.BLOCKED_RULE
    assert "能取到所需数据" in wl_proposals.BLOCKED_TITLE and "按名称看可能取得到" in wl_proposals.BY_NAME_TITLE


def test_only_guessed_entries_never_claim_the_data_is_available():
    guessed = dataclasses.replace(_ledger(), wl_blocked=(BLOCKED_GUESS,))
    text = wl_proposals.blocked_section(guessed) + "\n" + "\n".join(wl_proposals.fallback_lines(guessed))
    assert wl_proposals.BY_NAME_TITLE in text and wl_proposals.BY_NAME_FALLBACK in text
    assert wl_proposals.BLOCKED_TITLE not in text and wl_proposals.BLOCKED_FALLBACK not in text
    assert "能取到这项数据" not in text and "能取到所需数据" not in text


def test_old_ledger_entries_without_a_basis_count_as_verified():
    old = dataclasses.replace(_ledger(), wl_blocked=(BLOCKED_SEEN,))
    assert wl_proposals.blocked_section(old).startswith(wl_proposals.BLOCKED_TITLE)
    assert wl_proposals.BY_NAME_TITLE not in wl_proposals.blocked_section(old)


def test_no_possible_cover_when_a_runnable_entry_covers_the_draft():
    readable = ("603", "查看冲突统计", "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts")
    res = match.search_full(_cat(UNKNOWN, readable).entries, CONFL_NEED, CONFL_DRAFT)
    assert not any(c.may_cover for c in res.candidates)
    assert match.next_step(res.candidates, [], True, CONFL_NEED) == match._EXECUTE
    assert match.proposal_gap(match.blocked_cover(res.candidates)) == ""


def test_a_possible_cover_needs_the_first_place_or_a_fair_score():
    res = match.search_full(_cat(UNKNOWN).entries, CONFL_NEED, CONFL_DRAFT)
    plain = dataclasses.replace(res.candidates[0], may_cover=False, score=match.MAYBE_SCORE - 0.1)
    assert match.mark_possible([plain], False)[0].may_cover                 # 排第一
    other = dataclasses.replace(plain, entry=dataclasses.replace(plain.entry, id="699"))
    assert not match.mark_possible([other, plain], False)[1].may_cover     # 不排第一、得分也低
    assert not match.mark_possible([plain], True)[0].may_cover             # 已有能取到的可执行候选


def _ledger():
    item = EvidenceItem(id="E1", source="triage.replication", summary="回放延迟 14:05 起升高到 35 秒",
                        category="replication", metric="replay_lag_s", value=35, objects=("实例",))
    return EvidenceLedger(ledger_id="20261217-140500-abcdefabcdef", instance_key="inst__db", env_summary="测试实例",
                          items=(item,))


def test_cli_search_with_ledger_records_the_possible_cover(env, tmp_path):
    env["runner"] = Runner(Client([Operation(*UNKNOWN[:2], "SQL", None)]))
    path = str(save_ledger(_ledger()))
    code, out, _t, _e = _run(["search", "--need", CONFL_NEED, "--sql", CONFL_DRAFT, "--ledger", path,
                              "--format", "json"])
    assert code == 0 and "ledger_error" not in out
    assert [(b["id"], b.get("basis")) for b in load_ledger(path).wl_blocked] == [("601", wl_proposals.BY_NAME)]
    assert "白名单条目 #601（查看备库冲突）按名称看可能取得到这项数据（正文未知、未核实），不予执行：" in out["propose_template"]
    assert out["propose_notes"] == [cmds.GAP_KEPT_NOTE]
    code, _o, text, _e = _run(["search", "--need", CONFL_NEED, "--sql", CONFL_DRAFT])
    assert code == 0 and cmds.GAP_KEPT_NOTE in text


# ---------------------------------------------------------------- 记账:SQL 文本类的格

STMT = "UPDATE trade.t_order SET status = $1, refund_flag = $2 WHERE order_id = $3 AND tenant_id = $4"
TOP_SQL = {"entry": {"id": "8012", "name": "adhoc.statement", "origin": "adhoc"}, "params": {},
           "raw_rows": 1, "truncated": False, "local_sql": None,
           "columns": ["unique_sql_id", "query_head", "n"], "rows": [["3381920577", STMT, "81"]],
           "row_count": 1, "fetched_at": "2026-12-17 10:20:05"}


def test_sql_text_cells_are_recognised_by_column_name_or_leading_keyword():
    assert wlrec._sql_text("query_head", STMT) and wlrec._sql_text("语句", "select 1")
    assert wlrec._sql_text("note", "WITH x AS (SELECT 1) SELECT * FROM x")
    assert not wlrec._sql_text("unique_sql_id", "3381920577") and not wlrec._sql_text("query_id", 42)
    assert not wlrec._sql_text("query_start", "2026-12-17 10:00:01") and not wlrec._sql_text("detail", "auth failed")


def test_sql_text_is_kept_to_160_and_the_reading_survives_the_echo():
    count = next(i for i in wlrec.convert(TOP_SQL) if i["metric"] == "n")
    assert count["value"] == 81 and "refund_flag = $2" in count["objects"][0]
    echo = skillrec._clip(count["summary"])
    assert "unique_sql_id=3381920577 的 n = 81" in echo and "refund_flag" in echo
    long_sql = "SELECT " + ", ".join("col_%02d" % i for i in range(60)) + " FROM t"
    assert len(wlrec._cell("query", long_sql)) == wlrec.SQL_CELL_MAX + 1          # 160 字加省略号
    assert len(wlrec._cell("detail", "x" * 100)) == wlrec.CELL_MAX + 1             # 其余仍 40 字


def test_the_whole_row_is_still_capped():
    cols = ["query_%d" % i for i in range(4)]
    row = {c: "SELECT " + "a" * 150 for c in cols}
    assert len(wlrec._row_text(cols, row)) <= wlrec.ROW_MAX + 1


# ---------------------------------------------------------------- 对象核对:「列=值」对象拆开再配

def test_object_names_split_column_value_objects():
    names = lock_scope.object_names(("sessionid=139870152384256，pid=139870152384256，usename=rpt_user",))
    assert names[0].startswith("sessionid=") and {"pid=139870152384256", "139870152384256", "rpt_user"} <= set(names)
    state = lock_scope.object_names(("usename=ord_user，state=idle in transaction，query=SELECT 1",))
    assert "ord_user" in state and "idle in transaction" not in state and "SELECT 1" not in state
    assert lock_scope.object_names(("public.t_order", "实例")) == ("public.t_order", "实例")
    assert "abc…" not in lock_scope.object_names(("application_name=abc…",))


def _wl_row(eid, objects):
    return EvidenceItem(id=eid, source="record:gaussdb-whitelist run", summary="条目 #8001：%s 的 n = 3" % objects,
                        category="白名单条目 #8001 adhoc.activity", metric="n", value=3, objects=(objects,))


def test_the_root_object_is_found_in_a_whitelist_row():
    report = _wl_row("E3", "usename=rpt_user，application_name=report-svc，datname=coredb")
    order = _wl_row("E4", "usename=ord_user，application_name=order-svc，datname=coredb")
    root = SimpleNamespace(primary_object="report-svc", title="报表查询占满连接")
    assert grounding.supports_root_object(root, [report]) and not grounding.supports_root_object(root, [order])
    by_pid = SimpleNamespace(primary_object="会话 139870152384256", title="长事务持锁")
    holder = _wl_row("E5", "sessionid=139870152384256，pid=139870152384256，usename=rpt_user")
    assert grounding.supports_root_object(by_pid, [holder])


# ---------------------------------------------------------------- 列字典:审计函数、未核对的数据来源

def test_audit_functions_are_in_the_dictionary_but_not_related_views():
    dic = syscols.load()
    assert {"pg_query_audit", "login_audit_messages", "login_audit_messages_pid"} <= set(dic.functions)
    assert {"time", "type", "result", "username", "database", "detail_info"} <= set(dic.columns_of("pg_query_audit"))
    assert "backendid" in dic.columns_of("login_audit_messages_pid")
    related = symptoms.related_views("审计日志里登录失败的记录 login audit pg_query_audit detail_info")
    assert related and not any(v.view in dic.functions for v in related)


def test_a_wrong_column_on_an_audit_function_gets_a_hint():
    draft = "SELECT time, username, detail_text FROM pg_query_audit('2026-12-17 00:00:00', '2026-12-17 10:00:00')"
    res = match.search_full(_cat(DB_INFO).entries, "审计里失败的登录", draft)
    assert any("列 detail_text 不在 pg_query_audit 里" in n and "可能写错" in n for n in res.notes)


@pytest.mark.parametrize("draft, unknown", [
    ("SELECT a, b FROM app_audit_log LIMIT 10", "app_audit_log"),
    ("SELECT time, username FROM pg_query_audit('a', 'b') LIMIT 10", ""),
    ("SELECT datname FROM pg_database LIMIT 10", ""),
])
def test_sources_outside_the_dictionary_mark_the_template_unchecked(draft, unknown):
    notes = cmds.template_notes(draft, "")
    assert notes == ([cmds.UNCHECKED_NOTE % unknown] if unknown else [])


# ---------------------------------------------------------------- 可能覆盖的两条排除口径

@pytest.mark.parametrize("code, kept", [(cat.NO_BODY, True), (cat.TRUNCATED, True), (cat.WRITE, False),
                                        (cat.DOUBTFUL, False), (cat.EXPLAIN, False), (cat.NON_SQL, False)])
def test_only_unknown_or_incomplete_bodies_can_be_a_possible_cover(code, kept):
    assert match.MAYBE_REASONS == (cat.NO_BODY, cat.TRUNCATED)
    first = match.search_full(_cat(UNKNOWN).entries, CONFL_NEED, CONFL_DRAFT).candidates[0]
    shaped = dataclasses.replace(first, may_cover=False, entry=dataclasses.replace(first.entry, reason_code=code))
    assert match.mark_possible([shaped], False)[0].may_cover is kept


@pytest.mark.parametrize("name, action", [
    ("终止备库冲突会话", True), ("清理空闲连接", True), ("kill idle sessions", True), ("Reset 统计计数", True),
    ("查看可终止的会话", False), ("查询被取消的语句数", False), ("统计重置次数", False), ("备库冲突统计", False),
])
def test_action_names_are_excluded_unless_they_read(name, action):
    assert set(match.READ_LEADS) == {"查看", "查询", "获取", "统计"} and "terminate" in match.ACTION_WORDS
    assert match.action_name(name) is action
    res = match.search_full(_cat(("611", name, None)).entries, name, "")            # 按名称配上,排第一
    assert res.candidates and res.candidates[0].may_cover is (not action)


# ---------------------------------------------------------------- 对象核对:类别词与「列=值」的值

@pytest.mark.parametrize("text, anchors", [
    ("coredb 库", ("coredb 库", "coredb")), ("数据库 coredb", ("数据库 coredb", "coredb")),
    ("order-svc 应用", ("order-svc 应用", "order-svc")), ("账号「rpt_user」", ("账号「rpt_user」", "rpt_user")),
    ("库", ("库",)), ("a 表", ("a 表",)), ("订单库", ("订单库",)), ("coredb", ("coredb",)),
    ("coredb 库的连接", ("coredb 库的连接",)),
])
def test_anchor_names_drop_kind_words_only_when_a_real_name_is_left(text, anchors):
    assert "库" in grounding.OBJECT_KIND_WORDS and grounding.ANCHOR_MIN_CHARS == 2
    assert grounding.anchor_names(text) == anchors


@pytest.mark.parametrize("primary, objects, ok", [
    ("coredb 库", "datname=coredb", True),
    ("coredb", "datname=coredb", True),
    ("coredb 库", "datname=coredb2", False),          # 值相近但不同
    ("coredb2 库", "datname=coredb", False),
    ("库", "datname=coredb", False),                  # 去掉类别词后为空:不放宽
    ("db 库", "datname=coredb", False),               # 不按子串配
    ("order-svc 应用", "usename=ord_user，application_name=order-svc", True),
    ("order-svc 应用", "usename=ord_user，application_name=order-svc2", False),
])
def test_kind_words_and_column_values_in_object_checks(primary, objects, ok):
    row = _wl_row("E6", objects)
    root = SimpleNamespace(primary_object=primary, title="连接数到顶")
    assert grounding.supports_root_object(root, [row]) is ok


_SAMPLE_OBJECTS = ("ord_user", "order-svc", "coredb", "rpt_user", "pay-svc", "app_user")    # 本文件测试数据里的对象名


@pytest.mark.parametrize("path", ["common/evidence/lock_scope.py", "common/evidence/grounding.py",
                                  "common/evidence/grounding_claims.py", "common/evidence/wl_proposals.py",
                                  "common/skillrecord/whitelist.py", "common/wl/match.py", "common/wl/propose.py",
                                  "common/wl/propose_check.py", "common/wl/symptoms.py", "common/wl/terms.py"])
def test_product_comments_use_placeholders_not_sample_object_names(path):
    text = (AGENT / path).read_text(encoding="utf-8")
    assert not [name for name in _SAMPLE_OBJECTS if name in text], path


def test_object_values_give_values_without_column_names():
    objs = ("usename=ord_user，application_name=order-svc，state=idle in transaction", "实例")
    assert grounding.object_values(objs) == ("ord_user", "order-svc")
    assert grounding.object_values(("public.t_order",)) == ()


# ---------------------------------------------------------------- 申请:列字典里查不到的列

INDEX_ENTRY = ("71", "索引属性", "SELECT indexrelid, indrelid, indisunique, indisvalid FROM pg_index")


def _proposal(sql, **kw):
    from common.wl import propose
    return propose.ProposalInput(sql=sql, purpose="索引是否有效（indisvalid、indisunique）",
                                 gap="还不知道这几个索引是否已失效", instance="10.0.0.1", session="s1",
                                 decides="indisvalid 为 false 的就是失效索引；indbogus_col、rolconnlimit 照列名对照",
                                 impact="确认失效索引后处置对象随之确定", **kw)


@pytest.fixture
def wl_home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    return settings.load({"GSDB_WL_USER_ID": "999999999"})


def _rejected(inp, s, catalog, client=None):
    from common.wl import propose
    with pytest.raises(propose.ProposalRejected) as exc:
        propose.submit(inp, s, catalog, client)
    return exc.value


GAUSS_ONLY = ("top_xid", "current_xid", "lwtid", "global_sessionid", "wait_event")   # 现场 pg_stat_activity 有、字典里没有
EXPLAIN_OP = Operation("3", "explain.plan_text", "SQL", "EXPLAIN (ANALYZE false, FORMAT TEXT) {{sql}}",
                       params=(OperationParam("dbName", "String", False, ""), OperationParam("sql", "String", True, "")))


def _activity(cols, **kw):
    from common.wl import propose
    return propose.ProposalInput(sql="SELECT pid, %s FROM pg_stat_activity LIMIT 50" % ", ".join(cols),
                                 purpose="各会话的事务号与等待事件（%s）" % "、".join(cols),
                                 gap="还不知道长时间等待的会话卡在哪个事务、等什么",
                                 decides="%s 相同的会话属于同一事务，按它把等待的会话归到持有者上（%s 逐列对照）" % (cols[0], "、".join(cols)),
                                 impact="确认持有者后处置对象随之确定", instance="10.0.0.1", session="s1", **kw)


def _explain_catalog(*extra):
    ops = [Operation(i, n, "SQL", body) for i, n, body in extra] + [EXPLAIN_OP]
    return cat.build(ops, settings.load({}), local={"explain.plan_text": LocalDef("explain.plan_text", EXPLAIN_OP.cmd,
                                                                                  "explain")}, owners={})


class _Explain:
    """执行计划预检:SQL 里有 bad 这一列时按给定原话报错,其余生成计划。"""

    def __init__(self, bad="", error=""):
        self.bad, self.error, self.calls = bad, error, []

    def invoke_id(self, op_id, values=None):
        self.calls.append((op_id, dict(values or {})))
        if self.bad and self.bad in str((values or {}).get("sql", "")):
            raise RuntimeError(self.error or 'ERROR:  column "%s" does not exist' % self.bad)
        return [{"QUERY PLAN": "Seq Scan on pg_stat_activity"}]


def test_dictionary_label_names_the_product_version():
    assert syscols.load().label == "openGauss-lite 5.0.3"
    assert syscols.SysColumns({}, {}, "").label == syscols.UNKNOWN_PRODUCT


@pytest.mark.parametrize("col", GAUSS_ONLY)
def test_a_gauss_only_column_is_not_refused_when_the_precheck_cannot_run(wl_home, col):
    from common.wl import propose
    out = propose.submit(_activity([col]), wl_home, None)                     # 直连环境:未预检
    assert out["status"] == "new" and out["precheck"]["status"] == "skipped"
    assert out["precheck"]["unchecked_columns"] == [col] and "declared_columns" not in out["precheck"]
    assert ("本地列字典（openGauss-lite 5.0.3）里没找到列 %s，GaussDB 可能不同，请登记前核对" % col) in out["answer_block"]
    assert wl_proposals.entry_of(out)["unchecked_columns"] == [col]


def test_all_gauss_only_columns_are_listed_in_one_note(wl_home):
    from common.wl import propose
    out = propose.submit(_activity(list(GAUSS_ONLY)), wl_home, _explain_catalog(), _Explain(bad="pid", error="连接超时"))
    assert out["precheck"]["status"] == "failed" and out["precheck"]["unchecked_columns"] == list(GAUSS_ONLY)
    assert "执行计划校验未通过（连接超时）；本地列字典（openGauss-lite 5.0.3）里没找到列 %s" % "、".join(GAUSS_ONLY) \
        in out["answer_block"]


@pytest.mark.parametrize("col", GAUSS_ONLY)
def test_a_gauss_only_column_needs_no_note_when_the_precheck_passes(wl_home, col):
    from common.wl import propose
    client = _Explain()
    out = propose.submit(_activity([col]), wl_home, _explain_catalog(), client)
    assert out["status"] == "new" and out["precheck"]["status"] == "passed" and client.calls[0][0] == "3"
    assert not set(out["precheck"]) & {"unchecked_columns", "declared_columns", "column_dictionary"}
    assert "本地列字典" not in out["answer_block"] and "unchecked_columns" not in wl_proposals.entry_of(out)


@pytest.mark.parametrize("detail, col", [
    ('ERROR:  column "top_xid" does not exist\n  Position: 13', "top_xid"),
    ("ERROR: column a.wait_event does not exist", "wait_event"),
    ('接口调用失败: ERROR: column "top_xid" does not exist', "top_xid"),
    ('ERROR: column "x_col" of relation "t" does not exist', "x_col"),
    ('字段 "lwtid" 不存在', "lwtid"),
    ("列“current_xid”不存在", "current_xid"),
    ('列名 "lwtid" 不存在', "lwtid"),                               # 「列名」的写法
    ('column "姓名" does not exist', "姓名"),                        # 中文列名
    ("字段 t.姓名 不存在", "姓名"),
    ('ERROR: column "wait event" does not exist', "wait event"),    # 引号里带空格
    ('字段 "等待 事件" 不存在', "等待 事件"),
    ('数据库报错字段 "lwtid" 不存在', "lwtid"),
    ('参数字段 dbName 不存在；ERROR: column "lwtid" does not exist', "lwtid"),   # 跳过参数那一处,认后面的列
    ('relation "pg_rolez" does not exist', ""),
    ('column reference "pid" is ambiguous', ""),
    ("permission denied for relation pg_authid", ""),
    ('序列 "s1" 不存在', ""),
    ("", ""),
])
def test_missing_column_is_read_from_the_precheck_error(detail, col):
    from common.wl import propose_check
    assert propose_check.missing_column(detail) == col


@pytest.mark.parametrize("detail", [
    "接口调用失败：参数字段 dbName 不存在", "请求字段 sql 不存在", "调用失败：请求体中的字段 sql 不存在",
    "入参字段 limit 不存在", "报文字段 cmd 不存在", "the request column sql does not exist",
    "invalid argument column limit does not exist",
])
def test_parameter_or_request_fields_are_not_column_errors(detail):
    from common.wl import propose_check
    assert {"参数", "请求", "param", "request"} <= set(propose_check.PARAM_WORDS)
    assert propose_check.missing_column(detail) == ""


def test_a_middleware_field_error_does_not_refuse_the_proposal(wl_home):
    from common.wl import propose
    out = propose.submit(_proposal("SELECT indexrelid, indrelid, indisvalid FROM pg_index LIMIT 50"), wl_home,
                         _explain_catalog(), _Explain(bad="pg_index", error="接口调用失败：参数字段 dbName 不存在"))
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"
    assert "参数字段 dbName 不存在" in out["answer_block"]


@pytest.mark.parametrize("checked", [False, True])
def test_precheck_reporting_a_missing_column_refuses_with_a_dictionary_hint(wl_home, checked):
    from common.wl import proposals
    catalog = _explain_catalog(INDEX_ENTRY)
    moved = _rejected(_proposal("SELECT datname, rolconnlimit FROM pg_database LIMIT 50", columns_checked=checked),
                      wl_home, catalog, _Explain(bad="rolconnlimit"))
    assert moved.error == "执行计划预检报列不存在" and moved.redirect is None
    assert moved.problems == ('执行计划预检报列 rolconnlimit 不存在（ERROR: column "rolconnlimit" does not exist），改正后重新申请',
                              "列 rolconnlimit 不在 pg_database 的列里（本地列字典），属于视图 pg_roles，可能写错")
    odd = _rejected(_proposal("SELECT indexrelid, indrelid, indbogus_col FROM pg_index LIMIT 50", columns_checked=checked),
                    wl_home, catalog, _Explain(bad="indbogus_col", error='字段 "indbogus_col" 不存在'))
    assert odd.problems == ('执行计划预检报列 indbogus_col 不存在（字段 "indbogus_col" 不存在），改正后重新申请',)
    for problems in (moved.problems, odd.problems):                 # 退回信息里不提放行开关
        assert not any("columns" in p or "checked" in p or "声明" in p for p in problems)
    assert proposals.load_all() == []                               # 没有登记


def test_other_precheck_failures_still_register(wl_home):
    from common.wl import propose
    out = propose.submit(_proposal("SELECT indexrelid, indrelid, indisvalid FROM pg_index LIMIT 50"), wl_home,
                         _explain_catalog(), _Explain(bad="pg_index", error="permission denied for relation pg_index"))
    assert out["status"] == "new" and out["precheck"]["status"] == "failed"
    assert not set(out["precheck"]) & {"unchecked_columns", "declared_columns"}       # 列都查得到:不另加说明


def test_a_checked_column_is_proposed_and_marked_as_declared(wl_home):
    from common.wl import propose
    inp = _proposal("SELECT indexrelid, indrelid, indbogus_col FROM pg_index LIMIT 50", columns_checked=True)
    assert propose.redirect_for(_cat(INDEX_ENTRY), inp) is None
    out = propose.submit(inp, wl_home, None)
    assert out["status"] == "new" and out["precheck"]["declared_columns"] == ["indbogus_col"]
    assert "unchecked_columns" not in out["precheck"]
    assert "列名由提交方声明（indbogus_col 不在本地列字典（openGauss-lite 5.0.3）里" in out["answer_block"]
    entry = wl_proposals.entry_of(out)
    assert entry["declared_columns"] == ["indbogus_col"] and entry["precheck"]["declared_columns"] == ["indbogus_col"]


def test_a_proposal_without_the_switch_declares_nothing(wl_home):
    from common.wl import propose
    out = propose.submit(_proposal("SELECT indexrelid, indrelid, indisvalid FROM pg_index LIMIT 50"), wl_home, None)
    assert not set(out["precheck"]) & {"unchecked_columns", "declared_columns"} and "本地列字典" not in out["answer_block"]
    assert "declared_columns" not in wl_proposals.entry_of(out)
    checked = _proposal("SELECT indexrelid, indrelid, indisvalid FROM pg_index LIMIT 49", columns_checked=True)
    assert "declared_columns" not in propose.submit(checked, wl_home, None)["precheck"]     # 列都查得到:没有要声明的
    odd = propose.submit(_proposal("SELECT indexrelid, indrelid, indbogus_col FROM pg_index LIMIT 48"), wl_home, None)
    assert odd["precheck"]["unchecked_columns"] == ["indbogus_col"] and "declared_columns" not in odd["precheck"]


def test_skill_doc_says_the_precheck_decides_and_limits_the_switch():
    doc = (AGENT / "skills" / "gaussdb-whitelist" / "SKILL.md").read_text(encoding="utf-8")
    for must in ("以预检（真实库上的 EXPLAIN）为准", "预检报「列不存在」时退回（不占申请次数）", "**不会**因此被退回",
                 "这一列在本轮技能输出或白名单结果里出现过，或者是 GaussDB", "列名由提交方声明", "它不放过预检报的「列不存在」"):
        assert must in doc, must
    assert "可能写错，改正后重新申请」" not in doc


def test_columns_that_exist_and_are_covered_still_redirect_to_run(wl_home):
    err = _rejected(_proposal("SELECT indexrelid, indrelid, indisvalid FROM pg_index LIMIT 50"), wl_home,
                    _cat(INDEX_ENTRY))
    assert err.redirect["id"] == "71" and "改用 run" in err.error


@pytest.mark.parametrize("sql", [
    "SELECT a, b FROM app_audit_log LIMIT 10",                                          # 来源不在字典里
    "SELECT relname, n_dead_tup AS dead FROM pg_stat_user_tables ORDER BY dead DESC LIMIT 10",
    "SELECT s.datname, s.n FROM (SELECT datname, count(*) AS n FROM pg_stat_activity GROUP BY datname) s",
    "SELECT time, username, result FROM pg_query_audit('{{b}}', '{{e}}') WHERE type = 'login_failed' LIMIT 10",
])
def test_no_dictionary_hint_without_a_reliable_dictionary_answer(sql):
    from common.wl import matchcols, propose_check, sqlparse
    parsed = sqlparse.parse(sql)
    assert matchcols.absent_columns(parsed, sql) == []
    assert propose_check.column_problems('column "zz" does not exist', sql, parsed) == [
        '执行计划预检报列 zz 不存在（column "zz" does not exist），改正后重新申请']
    assert propose_check.column_problems("连接超时", sql, parsed) == []


class _ExplainClient(Client):
    """CLI 用的白名单:带执行计划条目;SQL 里有 bad 这一列时预检报列不存在。"""

    def __init__(self, bad):
        super().__init__([EXPLAIN_OP])
        self.bad = bad

    def invoke_id(self, op_id, values=None):
        self.calls.append((op_id, dict(values or {})))
        if self.bad in str((values or {}).get("sql", "")):
            raise RuntimeError('ERROR:  column "%s" does not exist' % self.bad)
        return [{"QUERY PLAN": "Seq Scan on pg_authid"}]


def _told(col):
    from test_wl_cli_units import GOOD
    return ["--sql", "SELECT rolname, %s FROM pg_roles WHERE rolname = '{{role}}'" % col] + [
        v.replace("rolconnlimit", col) if i % 2 else v for i, v in enumerate(GOOD[2:])]


def test_the_cli_refusal_on_a_missing_column_takes_no_proposal_budget(env):
    from test_wl_cli_units import GOOD
    env["runner"] = Runner(_ExplainClient("rolconnlimit_x"))
    for _ in range(3):
        code, out, _t, _e = _run(["propose", "--format", "json"] + _told("rolconnlimit_x"))
        assert code == 3 and out["problems"][0].startswith("执行计划预检报列 rolconnlimit_x 不存在")
        assert not any("--columns-checked" in p for p in out["problems"])
    code, out, _t, _e = _run(["propose", "--format", "json"] + GOOD)
    assert code == 0 and out["precheck"]["status"] == "passed"


def test_cli_without_a_precheck_registers_and_notes_the_unknown_column(env, tmp_path):
    path = str(save_ledger(_ledger()))
    code, out, _t, _e = _run(["propose", "--format", "json", "--ledger", path] + _told("rolconnlimit_x"))
    assert code == 0 and out["precheck"]["unchecked_columns"] == ["rolconnlimit_x"]
    assert "里没找到列 rolconnlimit_x，GaussDB 可能不同，请登记前核对" in out["answer_block"]
    assert [p["unchecked_columns"] for p in load_ledger(path).wl_proposals] == [["rolconnlimit_x"]]


def test_cli_records_declared_columns_in_the_ledger(env, tmp_path):
    path = str(save_ledger(_ledger()))
    code, out, _t, _e = _run(["propose", "--format", "json", "--ledger", path, "--columns-checked"]
                             + _told("rolconnlimit_x"))
    assert code == 0 and out["precheck"]["declared_columns"] == ["rolconnlimit_x"]
    saved = load_ledger(path).wl_proposals
    assert [p["declared_columns"] for p in saved] == [["rolconnlimit_x"]]
    assert "列名由提交方声明（rolconnlimit_x" in out["answer_block"]


def test_columns_checked_in_json_must_be_a_boolean():
    from common.wl import propose_check
    fields, problems = propose_check.parse_json_input('{"sql": "SELECT 1", "columns_checked": true}')
    assert fields["columns_checked"] is True and problems == []
    _f, problems = propose_check.parse_json_input('{"sql": "SELECT 1", "columns_checked": "yes"}')
    assert problems == ["columns_checked 应是 true 或 false"]


# ---------------------------------------------------------------- 计数类列名的「个」单位

def _count_row(metric, value=91):
    return EvidenceItem(id="E3", source="record:gaussdb-whitelist run", category="白名单条目 #8001 adhoc.activity",
                        summary="条目 #8001：usename=rpt_user 的 %s = %s" % (metric, value), metric=metric,
                        value=value, objects=("usename=rpt_user",))


@pytest.mark.parametrize("metric", ["cnt", "sessions_cnt", "conns", "connections", "numbackends", "conn_count"])
def test_count_columns_ground_a_number_of_sessions(metric):
    from common.evidence import grounding_claims
    assert "cnt" in grounding_claims.COUNT_COLUMNS
    assert not grounding_claims.ungrounded_number("报表账号占用 91 个会话", [_count_row(metric)])


@pytest.mark.parametrize("metric", ["xact_sec", "bytes", "n", "cntx", "discnt"])
def test_other_columns_do_not_become_counts(metric):
    from common.evidence import grounding_claims
    assert grounding_claims.ungrounded_number("报表账号占用 91 个会话", [_count_row(metric)]) == "91 个"


# ---------------------------------------------------------------- 角色词只作上下文

_REPLICATION_VIEW = re.compile(r"sender|receiver|replication|redo|recovery|standby|catchup|wal_|xlog")


@pytest.mark.parametrize("need, kind", [
    ("主库 db01 CPU 突然打满", "cpu"), ("主库内存涨得很快", "memory"), ("主库 coredb 上锁等待很多", "lock"),
    ("备库 CPU 很高", "cpu"), ("主机 CPU 打满", "cpu"), ("从库 CPU 很高", "cpu"), ("备节点内存涨得很快", "memory"),
])
def test_role_words_alone_do_not_lead_to_replication_views(need, kind):
    from common.wl import terms
    assert {"主库", "备库"} <= set(terms.ROLE_TERMS) and {"复制", "同步", "回放", "日志传送"} <= set(
        terms.REPLICATION_CUES)
    roots = set(symptoms.roots_of(need))
    assert not roots & {"sender", "receiver", "primary", "standby", "replication", "replay"}
    first = symptoms.related_views(need)[0].view
    assert kind in first and not _REPLICATION_VIEW.search(first), first


def test_replication_words_still_lead_to_sender_views():
    first = symptoms.related_views("主库到备库的复制延迟越来越大")[0].view
    assert re.search(r"sender|replication", first), first
    assert "sender" in symptoms.roots_of("主库 wal 堆积")                      # 英文的复制语义词也算


def test_standby_replay_conflicts_still_lead_to_conflict_or_replay_views():
    top = [v.view for v in symptoms.related_views("备库回放冲突取消查询")[:3]]
    assert any("conflict" in v or "redo" in v or "replay" in v for v in top), top
    assert "standby" in symptoms.roots_of("备库上的报表查询经常被取消")            # 备库上的查询被取消:回放冲突的语义
    assert symptoms.context_roles("主库到备库的复制延迟") == frozenset()


_LAG_ROOTS = {"lag", "catchup", "delay", "sender", "receiver", "standby", "replication", "replay"}


@pytest.mark.parametrize("need", ["主库查询延迟高", "查询延迟高", "SQL 响应延迟很大", "主库 coredb 上的接口延迟变高"])
def test_a_lone_delay_word_means_latency_not_replication(need):
    from common.wl import terms
    assert "延迟" not in terms.REPLICATION_CUES and terms.LAG_TERM == "延迟"
    assert {"复制", "同步", "主备", "备库", "回放", "lag"} <= set(terms.LAG_CUES)
    assert not symptoms.lag_context(need)
    assert not set(symptoms.roots_of(need)) & _LAG_ROOTS and set(terms.LATENCY_ROOTS) <= set(symptoms.roots_of(need))
    top = [v.view for v in symptoms.related_views(need)[:3]]
    assert top and not any(_REPLICATION_VIEW.search(v) for v in top), top


@pytest.mark.parametrize("need", ["主备延迟大", "备库延迟大", "同步备机延迟", "回放延迟越来越大", "standby 延迟很大",
                                  "复制延迟 30 秒"])
def test_delay_with_replication_words_still_means_lag(need):
    assert symptoms.lag_context(need) or "主备延迟" in need or "复制延迟" in need or "回放延迟" in need
    assert set(symptoms.roots_of(need)) & {"lag", "catchup", "replay"}
    first = symptoms.related_views(need)[0].view
    assert _REPLICATION_VIEW.search(first) or "delay" in first, first


def test_lag_cues_come_from_one_source():
    from common.wl import terms
    assert terms.LAG_CUES == terms.REPLICATION_CUES + terms.STANDBY_ROLES               # 派生,不另列一份
    assert terms.ROLE_TERMS == terms.PRIMARY_ROLES + terms.STANDBY_ROLES
    assert {"主从", "容灾", "wal", "xlog"} <= set(terms.REPLICATION_CUES)
    assert {"从库", "备节点"} <= set(terms.STANDBY_ROLES)
    assert all(terms.TERMS[r] == terms.STANDBY_ROOTS for r in terms.STANDBY_ROLES)     # 角色词整词占位
    assert terms.TERMS[terms.LAG_TERM] == terms.TERMS["复制延迟"] == terms.REPLICATION_LAG_ROOTS


_SLOW_VIEW = re.compile(r"slow|elapse|statement")


@pytest.mark.parametrize("need", ["主从延迟很大", "从库延迟越来越大", "备节点延迟", "容灾延迟很大", "wal 延迟", "xlog 延迟大"])
def test_other_ways_of_saying_replication_lag(need):
    assert symptoms.lag_context(need)
    rel = symptoms.related_views(need)
    primary = match.primary_views(rel, need)
    assert primary and all(_REPLICATION_VIEW.search(v) or "slot" in v for v in primary), primary
    assert not any(_SLOW_VIEW.search(v.view) for v in rel[:3]), [v.view for v in rel[:3]]


def test_the_main_case_pair_for_delay():
    slow = [v.view for v in symptoms.related_views("主库查询延迟高")[:3]]
    assert any("slow_query" in v or "statement" in v for v in slow) and not any(_REPLICATION_VIEW.search(v) for v in slow)
    from common.wl import terms
    assert symptoms.context_roles("主库查询延迟高") == frozenset(terms.ROLE_TERMS)
    lag = symptoms.related_views("主备延迟大")[0].view
    assert re.search(r"catchup|replication", lag), lag
