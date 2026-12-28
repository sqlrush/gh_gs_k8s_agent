"""L0 · v1.7.2 rc7:白名单申请的说明核对,与潜在根因「还差什么」里点名、却没申请的读不到数据。

  · 申请检查:输出里有按原因拆开的分项计数族(cumulative.CAUSE_SPLITS)时,「现在缺什么」要写明要分清哪几项
    (点名至少两项分项,写出「是…还是…」「区分」「对比」这类意思);族没登记时不查;
  · 申请检查:带 --ledger 时,台账里「未取数」的变更类型不能在四项说明里写成「没有变更」;取到了的照常写;
    没给台账、台账读不了时不在这里退回;
  · 申请写法:「现在缺什么」「对结论的影响」的提示句;
  · 检索带 --ledger:没有条目能读的视图记进台账(按族去重);记不上只写日志,检索结果与 ledger_error 不变;
  · 「还差什么」里的点名:视图名、只属于一族视图的列名,或带有登记分项族术语的「按原因拆开的分项计数」这类说法;
  · render:潜在根因的「还差什么」点名了检索已确认读不到、还没申请的视图时先拦一次(退出码 3,不出写作素材、
    不计修正次数);同一族只拦一次;已确证、已申请、申请次数用完、没点名、没记成读不到时不拦。

样例用后台写、复制槽这类视图,分项族在用例里注入,不依赖产品里登记了哪一族。
"""
import importlib.util
import io
import json
import pathlib
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(AGENT / "tests"))

from common import cumulative  # noqa: E402
from common.evidence import load_ledger, save_ledger  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.grmp.client import Operation  # noqa: E402
from common.wl import budget, cmds, propose, propose_check, sqlparse  # noqa: E402
from common.wl import missing_hold as wl_missing  # noqa: E402
from test_wl_cli_units import Client, Runner, _run, env  # noqa: E402,F401  (env 是 pytest 夹具)

LEDGER_ID = "20261217-150000-abcdefabcdef"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    for key in ("GSDB_WL_BUDGET", "GSDB_SESSION"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


# ---------------------------------------------------------------- 申请检查:「现在缺什么」写明要分清的分项

SPLIT_SQL = "SELECT buffers_checkpoint, buffers_clean, buffers_backend FROM pg_stat_bgwriter"
SPLIT_PURPOSE = "后台写各类刷脏页次数 buffers_checkpoint、buffers_clean、buffers_backend"
SPLIT_DECIDES = "buffers_backend 远大于 buffers_clean、buffers_checkpoint → 后端进程自己刷脏页为主；反之 → 后台写跟得上"
SPLIT_IMPACT = "能确认或排除后端进程自己刷脏页导致写入抖动"


@pytest.fixture
def split_family(monkeypatch):
    monkeypatch.setattr(cumulative, "CAUSE_SPLITS", ("buffers_",))


def _explain(gap):
    return propose_check.explanation_problems(SPLIT_PURPOSE, gap, SPLIT_DECIDES, SPLIT_IMPACT,
                                              sqlparse.parse(SPLIT_SQL))


@pytest.mark.parametrize("gap", ["缺后台写这类计数，只有 buffers_alloc 合计，下不了结论",
                                 "还缺 buffers_backend 一项，分不清是谁在刷脏页"])
def test_a_gap_without_the_parts_to_separate_is_rejected(split_family, gap):
    (problem,) = _explain(gap)
    assert problem.startswith("--gap（现在缺什么）要写清要分清哪几种情况")
    assert "分不清是 checkpoint 还是 clean" in problem and "buffers_backend" in problem


@pytest.mark.parametrize("gap", ["还分不清写入是 checkpoint 刷出的还是 backend 自己刷的，分不清就下不了结论",
                                 "分不清脏页是检查点刷的还是后端进程自己刷的，下不了结论",
                                 "缺 buffers_backend 与 buffers_clean 的对比，看不出谁在刷脏页"])
def test_a_gap_naming_two_parts_to_separate_passes(split_family, gap):
    assert _explain(gap) == []


def test_an_unregistered_family_is_not_checked():
    assert "buffers_" not in cumulative.CAUSE_SPLITS
    assert _explain("缺后台写这类计数，只有 buffers_alloc 合计，下不了结论") == []


# ---------------------------------------------------------------- 申请检查:没取到的变更不写成「没有变更」

CHANGES_PART = "近 24 小时：DDL 0 项 ｜ 统计/回收更新 0 表 ｜ GUC 参数变化未取数"
CHANGES_FULL = "近 24 小时：DDL 0 项 ｜ 统计/回收更新 0 表 ｜ GUC 参数变化 0 项"
GAP_TAIL = "，还分不清写入抖动是 checkpoint 刷出的还是 backend 自己刷的"


def _changes_ledger(summary):
    item = EvidenceItem(id="E1", source="triage.changes", summary=summary, category="changes", metric="ddl_count",
                        value=0, objects=("实例",))
    return EvidenceLedger(ledger_id=LEDGER_ID, instance_key="inst__db", env_summary="测试实例", items=(item,))


def _input(gap, ledger=""):
    return propose.ProposalInput(sql=SPLIT_SQL, purpose=SPLIT_PURPOSE, gap=gap, decides=SPLIT_DECIDES,
                                 impact=SPLIT_IMPACT, ledger=ledger)


@pytest.mark.parametrize("claim", ["无 DDL/GUC 变更", "参数没有改动过", "GUC 参数变化 0 项", "未发现参数被调整"])
def test_an_unfetched_change_type_written_as_none_is_rejected(home, claim):
    path = str(save_ledger(_changes_ledger(CHANGES_PART)))
    (problem,) = propose.ledger_problems(_input(claim + GAP_TAIL, path))
    assert problem.startswith("--gap（现在缺什么） 写成了没有GUC 参数变化，但本问题台账里GUC 参数变化未取数")
    assert "「GUC 参数变化本次未核对」" in problem


@pytest.mark.parametrize("claim", ["无 DDL 变更", "GUC 参数变化本次未核对", "当前无超时配置", "统计信息没有更新"])
def test_fetched_types_and_honest_wording_pass(home, claim):
    path = str(save_ledger(_changes_ledger(CHANGES_PART)))
    assert propose.ledger_problems(_input(claim + GAP_TAIL, path)) == []


def test_all_types_fetched_or_no_ledger_means_no_check(home, tmp_path):
    path = str(save_ledger(_changes_ledger(CHANGES_FULL)))
    assert propose.ledger_problems(_input("无 DDL/GUC 变更" + GAP_TAIL, path)) == []
    assert propose.ledger_problems(_input("无 DDL/GUC 变更" + GAP_TAIL)) == []
    assert propose.ledger_problems(_input("无 DDL/GUC 变更" + GAP_TAIL, str(tmp_path / "missing.json"))) == []


def test_the_check_rejects_before_anything_is_spent(home):
    path = str(save_ledger(_changes_ledger(CHANGES_PART)))
    with pytest.raises(propose.ProposalRejected) as info:
        propose.check(_input("参数没有改动过" + GAP_TAIL, path), propose.WlSettings())
    assert any("GUC 参数变化未取数" in p for p in info.value.problems)


# ---------------------------------------------------------------- 申请写法的提示句

def test_the_template_asks_for_the_parts_and_what_stays_uncertain():
    body = cmds.propose_template("SELECT buffers_clean, buffers_backend FROM pg_stat_bgwriter")
    assert cmds.GAP_HINT in body and cmds.IMPACT_HINT in body
    assert "要分清哪几种可能" in cmds.GAP_HINT and "本次未核对" in cmds.GAP_HINT
    assert "还有什么不能确定" in cmds.IMPACT_HINT


# ---------------------------------------------------------------- 点名的视图、读不到的视图

def test_named_views_and_columns_are_read_by_family():
    got = wl_missing.named_in("缺 dbe_perf.global_replication_slots 的 restart_lsn；另外 pg_stat_bgwriter 也没读")
    assert got == {"replication_slots": ["restart_lsn"], "stat_bgwriter": []}
    assert wl_missing.named_in("缺 buffers_backend、buffers_clean；datname 不算") == {
        "stat_bgwriter": ["buffers_backend", "buffers_clean"]}
    assert wl_missing.named_in("还缺后台写进程的分项计数，分不清谁在刷脏页") == {}


def test_unreadable_views_merge_by_family_with_a_cap():
    assert wl_missing.merged_views(["pg_replication_slots"], ["DBE_PERF.global_replication_slots",
                                                              "PG_STAT_BGWRITER", ""]) == \
        ("pg_replication_slots", "pg_stat_bgwriter")
    views, _cols = wl_missing._dictionary()
    assert len(wl_missing.merged_views((), sorted(views))) == wl_missing.MAX_UNREADABLE


# ---------------------------------------------------------------- 要不要拦

BGW_MISSING = "还缺 pg_stat_bgwriter 的 buffers_backend、buffers_clean 分项，分不清是后端进程自己刷脏页还是后台写清理"


def _wl_item(eid, metric, value):
    summary = "此刻（检查于 2026-12-17 15:00:04），条目 #8002：实例 的 %s = %s（整行：%s=%s，实例）" % (
        metric, value, metric, value)
    return EvidenceItem(id=eid, source="record:gaussdb-whitelist run", category="条目 #8002", metric=metric,
                        value=value, summary=summary, objects=("实例",), ts="2026-12-17 15:00:04")


def _a_ledger(**kw):
    base = EvidenceLedger(ledger_id=LEDGER_ID, instance_key="inst__db", env_summary="测试实例",
                          items=(_wl_item("E1", "buffers_alloc", 91234),), query_text="这几天写入一阵一阵变慢",
                          started_at=time.time(), wl_unreadable=("pg_stat_bgwriter",))
    return replace(base, **kw)


def _judgment(missing=BGW_MISSING, status="potential"):
    return SimpleNamespace(status=status, root_causes=[SimpleNamespace(missing=missing)])


def test_a_named_unreadable_view_without_a_proposal_is_pending():
    assert wl_missing.pending(_a_ledger(), _judgment()) == [("pg_stat_bgwriter", ["buffers_backend", "buffers_clean"])]
    other_name = _judgment("还缺 dbe_perf.global_bgwriter_stat 的数据")
    assert wl_missing.pending(_a_ledger(), other_name) == [("pg_stat_bgwriter", [])]


@pytest.mark.parametrize("ledger_kw, missing", [
    ({"wl_unreadable": ()}, BGW_MISSING),                                             # 检索没确认读不到
    ({"wl_unreadable": ("pg_replication_slots",)}, BGW_MISSING),                     # 读不到的是别的族
    ({"wl_proposals": ({"sql": "SELECT buffers_backend FROM pg_stat_bgwriter"},)}, BGW_MISSING),   # 已申请
    ({"wl_held": ("dbe_perf.global_bgwriter_stat",)}, BGW_MISSING),                  # 这一族已提醒过
    ({}, "还缺后台写进程的分项计数，分不清谁在刷脏页"),                                  # 没点名
])
def test_nothing_is_pending(ledger_kw, missing):
    assert wl_missing.pending(_a_ledger(**ledger_kw), _judgment(missing)) == []


def test_a_confirmed_judgment_is_not_checked():
    assert wl_missing.pending(_a_ledger(), _judgment(status="confirmed")) == []


GENERIC_MISSING = "还缺按触发原因拆开的检查点次数，分不清是定时触发还是被写满逼出来的"


def test_a_generic_phrase_for_a_registered_split_family_names_its_view(monkeypatch):
    monkeypatch.setattr(cumulative, "CAUSE_SPLITS", ("checkpoints_",))
    assert wl_missing.split_named_in(GENERIC_MISSING) == {"stat_bgwriter": []}
    assert wl_missing.pending(_a_ledger(), _judgment(GENERIC_MISSING)) == [("pg_stat_bgwriter", [])]
    assert wl_missing.split_named_in("还缺检查点次数") == {}, "没有拆开、分项、按原因这类意思"
    assert wl_missing.split_named_in("还缺按类型拆开的复制槽计数") == {}, "族前缀的术语没出现"


TRIAGE_MISSING = "还差按冲突类型拆开的库级冲突计数"     # 首诊摘要引导模型写进 missing 的原话


def test_the_phrase_the_triage_summary_asks_for_is_recognised():
    """首诊摘要让模型在 missing 里写的原话,要能认成登记分项族所在的视图;按族去重后检索记下的读不到也对得上。"""
    expected = {fam for prefix in cumulative.CAUSE_SPLITS for fam in wl_missing._split_views(prefix)}
    assert expected and set(wl_missing.split_named_in(TRIAGE_MISSING)) == expected
    assert wl_missing.split_named_in("还差冲突计数") == {}, "没有拆开、按类型这类意思"
    views, _cols = wl_missing._dictionary()
    unreadable = sorted(v for v, fam in views.items() if fam in expected)[0]
    ledger = _a_ledger(wl_unreadable=(unreadable,))
    assert wl_missing.pending(ledger, _judgment(TRIAGE_MISSING)) == [(unreadable, [])]


def test_a_generic_phrase_for_an_unregistered_family_names_nothing():
    assert "checkpoints_" not in cumulative.CAUSE_SPLITS
    assert wl_missing.split_named_in(GENERIC_MISSING) == {}
    assert wl_missing.pending(_a_ledger(), _judgment(GENERIC_MISSING)) == []


def test_hold_fires_once_per_family_and_records_it(home):
    path = str(save_ledger(_a_ledger()))
    text = wl_missing.hold(path, load_ledger(path), _judgment(), session="")
    assert text.startswith(wl_missing.HOLD_TITLE % 2)
    assert "- 视图 pg_stat_bgwriter（点名的列 buffers_backend、buffers_clean）" in text
    assert wl_missing.HOLD_RULE in text and "gaussdb-whitelist/scripts/whitelist.py propose" in text
    assert "FROM pg_stat_bgwriter" in text and cmds.GAP_HINT in text
    assert load_ledger(path).wl_held == ("pg_stat_bgwriter",)
    assert wl_missing.hold(path, load_ledger(path), _judgment(), session="") == ""


def test_no_hold_when_no_proposal_is_left(home, monkeypatch):
    path = str(save_ledger(_a_ledger()))
    monkeypatch.setenv("GSDB_WL_BUDGET", "3,4,0")
    assert wl_missing.hold(path, load_ledger(path), _judgment(), session="") == ""
    monkeypatch.delenv("GSDB_WL_BUDGET")
    used = ({"sql": "SELECT slot_name FROM pg_replication_slots"}, {"sql": "SELECT datname FROM pg_database"})
    path = str(save_ledger(_a_ledger(wl_proposals=used)))
    assert wl_missing.hold(path, load_ledger(path), _judgment(), session="") == ""
    assert load_ledger(path).wl_held == ()


def test_a_session_counts_proposals_from_the_budget_file(home, monkeypatch):
    seen = []
    monkeypatch.setattr(budget, "load", lambda handle, ledger, limits: seen.append((handle, ledger)) or
                        SimpleNamespace(remaining=lambda kind: 1))
    path = str(save_ledger(_a_ledger()))
    assert wl_missing.hold(path, load_ledger(path), _judgment(), session="abcd2345").startswith(
        wl_missing.HOLD_TITLE % 1)
    assert seen == [("abcd2345", path)]


def test_no_hold_when_the_reminder_cannot_be_recorded(home, tmp_path):
    ledger = _a_ledger()
    assert wl_missing.hold(str(tmp_path / "gone.json"), ledger, _judgment(), session="") == ""


def test_the_new_ledger_fields_round_trip_and_stay_off_disk_when_empty(home):
    plain = _a_ledger(wl_unreadable=())
    assert "wl_unreadable" not in plain.to_dict() and "wl_held" not in plain.to_dict()
    full = _a_ledger(wl_held=("pg_stat_bgwriter",))
    back = EvidenceLedger.from_dict(json.loads(json.dumps(full.to_dict())))
    assert back.wl_unreadable == ("pg_stat_bgwriter",) and back.wl_held == ("pg_stat_bgwriter",)


# ---------------------------------------------------------------- 检索带 --ledger:记下读不到的视图

BGW_DRAFT = "SELECT buffers_backend, buffers_clean FROM pg_stat_bgwriter"


def _plain_ledger():
    return EvidenceLedger(ledger_id=LEDGER_ID, instance_key="inst__db", env_summary="测试实例",
                          items=(_wl_item("E1", "buffers_alloc", 91234),))


def test_search_records_a_draft_source_no_entry_reads(env):  # noqa: F811
    path = str(save_ledger(_plain_ledger()))
    code, out, _t, _e = _run(["search", "--need", "后台写各类刷脏页次数", "--sql", BGW_DRAFT, "--ledger", path,
                              "--format", "json"])
    assert code == 0 and "ledger_error" not in out and "pg_stat_bgwriter" in out["uncovered_sources"]
    assert "pg_stat_bgwriter" in load_ledger(path).wl_unreadable


def test_search_by_symptom_records_a_related_view_without_readers(env):  # noqa: F811
    path = str(save_ledger(_plain_ledger()))
    code, out, _t, _e = _run(["search", "--need", "复制槽堆积 WAL 不回收", "--ledger", path, "--format", "json"])
    assert code == 0 and "ledger_error" not in out
    assert "pg_replication_slots" in load_ledger(path).wl_unreadable


def test_search_does_not_record_a_view_an_entry_reads(env):  # noqa: F811
    env["runner"] = Runner(Client([Operation("8002", "后台写统计", "SQL", BGW_DRAFT)]))
    path = str(save_ledger(_plain_ledger()))
    code, _o, _t, _e = _run(["search", "--need", "后台写各类刷脏页次数", "--sql", BGW_DRAFT, "--ledger", path,
                             "--format", "json"])
    assert code == 0 and "pg_stat_bgwriter" not in load_ledger(path).wl_unreadable


def test_search_records_runnable_hits_for_probe_first(env):  # noqa: F811
    """v1.7.7 P2:检索带 --ledger 时命中的可执行条目记进台账(render 据此核对能查未查的缺口)。"""
    env["runner"] = Runner(Client([Operation("8002", "后台写统计", "SQL", BGW_DRAFT)]))
    path = str(save_ledger(_plain_ledger()))
    code, _o, _t, _e = _run(["search", "--need", "后台写各类刷脏页次数", "--sql", BGW_DRAFT, "--ledger", path,
                             "--format", "json"])
    found = load_ledger(path).wl_found
    assert code == 0 and [f["id"] for f in found] == ["8002"] and found[0]["need"] == "后台写各类刷脏页次数"


def test_search_without_a_usable_ledger_keeps_its_result(env, tmp_path):  # noqa: F811
    path = str(save_ledger(_plain_ledger()))
    before = pathlib.Path(path).read_bytes()
    assert _run(["search", "--need", "后台写各类刷脏页次数", "--sql", BGW_DRAFT, "--format", "json"])[0] == 0
    assert pathlib.Path(path).read_bytes() == before, "不带 --ledger 不碰台账"
    code, out, _t, _e = _run(["search", "--need", "后台写各类刷脏页次数", "--sql", BGW_DRAFT,
                              "--ledger", str(tmp_path / "gone.json"), "--format", "json"])
    assert code == 0 and "ledger_error" not in out and out["uncovered_sources"]


# ---------------------------------------------------------------- render:先拦一次,原样重交放行

def _diagnose():
    script = AGENT / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_wl_missing", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _potential(missing=BGW_MISSING):
    return {"status": "potential", "actions": [], "root_causes": [{
        "title": "后端进程自己刷脏页导致写入抖动", "primary_object": "实例", "evidence_ids": ["E1"],
        "missing": missing}]}


def _render(mod, path, raw, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(raw, ensure_ascii=False)))
    code = mod.main(["render", "--ledger", str(path), "--judgment", "-"])
    return code, capsys.readouterr().out


@pytest.fixture
def render_env(home, monkeypatch):
    monkeypatch.setenv("GSDB_KB_DIR", str(home / "kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    return _diagnose()


def test_render_holds_once_then_lets_the_same_judgment_through(render_env, monkeypatch, capsys):
    path = save_ledger(_a_ledger())
    code, out = _render(render_env, path, _potential(), monkeypatch, capsys)
    assert code == 3 and out.startswith(wl_missing.HOLD_TITLE % 2) and "pg_stat_bgwriter" in out
    after = load_ledger(str(path))
    assert after.retry_count == 0 and after.wl_held == ("pg_stat_bgwriter",)
    code, out = _render(render_env, path, _potential(), monkeypatch, capsys)
    assert code == 0 and out.strip() and wl_missing.HOLD_TITLE[:10] not in out


def test_render_does_not_hold_when_missing_names_no_unreadable_view(render_env, monkeypatch, capsys):
    path = save_ledger(_a_ledger())
    code, out = _render(render_env, path, _potential("还缺后台写进程的分项计数，分不清谁在刷脏页"), monkeypatch, capsys)
    assert code == 0 and out.strip() and wl_missing.HOLD_TITLE[:10] not in out
    assert load_ledger(str(path)).wl_held == ()
