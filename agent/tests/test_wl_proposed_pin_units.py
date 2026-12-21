"""按申请登记的条目:search 固定列出、执行次数用完时 propose 不退回(v1.7.3 rc9)。

曾经:能执行、与草稿共用数据来源的登记条目没进检索前几名,执行次数都用在了别的条目上;propose 时才被退回、
叫先执行它,可这时已经执行不了。
现在:
  · search:这类登记条目排不进前几名时追加在候选后面,说明里写「此前按申请登记，先执行看够不够」;
    只共用 pg_class 这类常见目录、不是按申请登记的、已在前几名里的不追加;
  · propose:本问题执行次数已用完(runs_left=0)时,相关登记条目不再退回,输出 ext_note、回包多一行提示;
    还有次数(或不知道次数)时照旧退回。
对象名、SQL 都是合成输入。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.grmp.client import Operation, OperationParam  # noqa: E402
from common.wl import catalog as cat  # noqa: E402
from common.wl import match, propose, propose_ext, render, settings, sqlparse  # noqa: E402
from common.wl.propose_check import ProposedParam  # noqa: E402

S = settings.load({"GSDB_WL_USER_ID": "999999999"})
LIMIT = ProposedParam("limit", "Integer", "返回行数上限", "50")
DRAFT = ("SELECT c.relname AS table_name, t.tgname AS trigger_name FROM pg_trigger t JOIN pg_class c "
         "ON c.oid = t.tgrelid WHERE NOT t.tgisinternal LIMIT {{limit}}")
EXT_TRG = ("SELECT k.conname AS object_name, t.tgname AS trigger_name FROM pg_constraint k "
           "JOIN pg_trigger t ON t.tgrelid = k.conrelid LIMIT {{limit}}")
EXT_CLS = "SELECT c.relname AS table_name, c.reltuples AS row_est FROM pg_class c LIMIT {{limit}}"
FK_ENTRY = ("SELECT k.conname, c.relname AS child_table, a.attname AS fk_column FROM pg_constraint k "
            "JOIN pg_class p ON p.oid = k.confrelid JOIN pg_namespace pn ON pn.oid = p.relnamespace "
            "JOIN pg_class c ON c.oid = k.conrelid JOIN pg_attribute a ON a.attrelid = k.conrelid "
            "WHERE k.contype = 'f' AND pn.nspname = '{{schema_name}}' AND p.relname = '{{table_name}}' LIMIT 200")


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))


def _op(op_id, name, sql):
    return Operation(op_id, name, "SQL", sql,
                     params=tuple(OperationParam(n, "String", True, "") for n in sqlparse.placeholders(sql)))


def _entries(*ops):
    return cat.build(list(ops), S, local={}, owners={}).entries


def _search(entries, top=1):
    return match.search_full(entries, "看各表上的触发器", DRAFT, top)


# ---------------------------------------------------------------- search 固定列出
def test_proposed_entry_sharing_a_source_is_appended_with_the_note():
    entries = _entries(_op("101", "diag.trigger_list", DRAFT), _op("8021", "ext.pg_constraint_a1b2c3", EXT_TRG))
    cands = _search(entries).candidates
    assert [c.entry.id for c in cands] == ["101", "8021"]
    pinned = cands[-1]
    assert pinned.reason.startswith("此前按申请登记，先执行看够不够（与草稿共用数据来源 pg_trigger）")
    assert pinned.to_dict()["from_proposal"] is True


def test_entry_already_listed_is_not_repeated():
    entries = _entries(_op("101", "diag.trigger_list", DRAFT), _op("8021", "ext.pg_constraint_a1b2c3", EXT_TRG))
    ids = [c.entry.id for c in _search(entries, top=5).candidates]
    assert ids.count("8021") == 1


def test_sharing_only_a_common_catalog_is_not_enough():
    entries = _entries(_op("101", "diag.trigger_list", DRAFT), _op("8022", "ext.pg_class_d4e5f6", EXT_CLS))
    assert [c.entry.id for c in _search(entries).candidates] == ["101"]


def test_entries_not_registered_by_proposal_are_not_pinned():
    entries = _entries(_op("101", "diag.trigger_list", DRAFT), _op("102", "diag.constraint_triggers", EXT_TRG))
    assert [c.entry.id for c in _search(entries).candidates] == ["101"]


def test_at_most_two_entries_are_pinned():
    ops = [_op("101", "diag.trigger_list", DRAFT)] + [
        _op(str(8031 + i), "ext.pg_trigger_%06x" % (0xabc000 + i), EXT_TRG.replace("LIMIT", "AND %d = %d LIMIT" % (i, i)))
        for i in range(3)]
    cands = _search(_entries(*ops)).candidates
    assert len([c for c in cands if c.entry.from_proposal]) == match.MAX_PINNED == 2


# ---------------------------------------------------------------- propose:执行次数用完时不退回
def _fk_inp(session="s1"):
    return propose.ProposalInput(
        sql=DRAFT, params=(LIMIT,), instance="10.0.0.1", session=session,
        purpose="shop 模式下各表的用户触发器（table_name、trigger_name）",
        gap="批量删除 shop.t_member 很慢，还不知道表上有没有逐行触发器",
        decides="table_name 是触发器所在的表；trigger_name 有值说明这张表删除时会逐行执行触发器，没有行则排除触发器方向",
        impact="能确认或排除逐行触发器这一方向")


def _fk_catalog():
    return cat.build([_op("8001", "ext.reg0_abc120", FK_ENTRY)], S, local={}, owners={})


@pytest.mark.parametrize("runs_left", [None, 2])
def test_with_runs_left_the_related_entry_still_holds_the_proposal(runs_left):
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.submit(_fk_inp(), S, _fk_catalog(), runs_left=runs_left)
    assert caught.value.error == propose_ext.ERROR


def test_without_runs_left_the_proposal_is_registered_with_a_note():
    out = propose.submit(_fk_inp(), S, _fk_catalog(), runs_left=0)
    assert out["status"] == "new"
    assert out["ext_note"].startswith("白名单里有此前按申请登记、与这条申请相关的条目 #8001（ext.reg0_abc120）")
    assert "本问题执行次数已用完" in out["ext_note"]
    text = render.propose(out)
    assert "- 提示：" + out["ext_note"] in text
    assert out["ext_note"] not in out["answer_block"]


def test_without_runs_left_and_no_related_entry_there_is_no_note():
    catalog = cat.build([_op("8001", "ext.reg0_abc120", EXT_CLS)], S, local={}, owners={})
    out = propose.submit(_fk_inp(), S, catalog, runs_left=0)
    assert "ext_note" not in out and "- 提示：白名单里有此前按申请登记" not in render.propose(out)
