"""再次诊断时认出按申请登记的白名单条目(common/wl/catalog.from_proposal、match.proposed_note,v1.7.3 rc5)。

闭环:第一次诊断拟出申请 SQL,登记语句里的名字是「ext.<来源>_<指纹前 6 位>」;人按登记语句加进白名单后,
再次诊断同类问题时这条就是为这个缺口拟的 SQL。检索里与别的条目同分时排前面、标「此前按申请登记」,
它能执行且覆盖时「下一步」先说执行它、按申请时写的判读方法下结论。名字不是这个形态的条目照旧。
SQL 与名字都是合成输入。
"""
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT / "tests"))

from common.grmp.client import Operation  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, propose, render, settings, sqlparse  # noqa: E402

SQL = ("SELECT query, count(*) AS sessions, max(now() - state_change) AS idle_for FROM pg_stat_activity "
       "WHERE state = 'idle in transaction' GROUP BY query ORDER BY 2 DESC LIMIT 50")
FP = sqlparse.fingerprint(SQL)
PROPOSED = cat.proposed_script_name("pg_stat_activity", FP)


def _cat(*ops):
    return cat.build([Operation(i, n, "SQL", body) for i, n, body in ops], settings.load({}), local={}, owners={})


def test_proposed_name_round_trips():
    assert PROPOSED == "ext.pg_stat_activity_" + FP[:6]
    assert cat.from_proposal(PROPOSED)
    assert not cat.from_proposal("查看会话") and not cat.from_proposal("ext.pg_stat_activity") \
        and not cat.from_proposal("ext.pg_stat_activity_XYZ123")


def test_propose_record_uses_the_same_name():
    parsed = sqlparse.parse(SQL)
    assert propose.slug_of(parsed) == "pg_stat_activity"
    rec = propose._new_record(propose.ProposalInput(sql=SQL, purpose="p", gap="m", decides="j", impact="i"),
                              FP, "postgres", parsed, {}, settings.load({}))
    assert rec["script_name"] == PROPOSED


def test_registered_proposal_ranks_first_on_a_tie_and_leads_the_next_step():
    catalog = _cat(("9001", "zz 同正文的本行条目", SQL), ("9002", PROPOSED, SQL))
    res = match.search_full(catalog.entries, "事务中空闲会话按语句归并的个数", SQL)
    first = res.candidates[0]
    assert first.entry.id == "9002" and first.to_dict()["from_proposal"] is True
    note = match.proposed_note(res.candidates)
    assert note.startswith("#9002 是此前按申请登记的条目")
    text = "\n".join(render.candidate(first.to_dict()))
    assert render.PROPOSED_TEXT in text


def test_ordinary_entries_get_no_note():
    catalog = _cat(("9001", "查看事务中空闲会话", SQL))
    res = match.search_full(catalog.entries, "事务中空闲会话按语句归并的个数", SQL)
    assert match.proposed_note(res.candidates) == ""
    assert render.PROPOSED_TEXT not in "\n".join(render.candidate(res.candidates[0].to_dict()))


def test_action_prefers_checked_proposal_and_respects_inspect_permissions():
    catalog = _cat(("9002", PROPOSED, SQL))
    res = match.search_full(catalog.entries, "事务中空闲会话按语句归并的个数", SQL)
    action = match.search_action(res.candidates, "空闲事务", True, settings.load({}), {"run_left": 2, "propose_left": 1})
    assert "show --id 9002" in action and "run --id 9002" in action and "propose" not in action
    no = settings.load({"GSDB_WL_MODE": "search"})
    assert "run --id" not in match.search_action(res.candidates, "", True, no, {"run_left": 0})
    assert "propose" in match.search_action([], "缺列", True, settings.load({}), {"propose_left": 1})
    assert "propose" not in match.search_action([], "缺列", True, settings.load({}), {"propose_left": 0})
