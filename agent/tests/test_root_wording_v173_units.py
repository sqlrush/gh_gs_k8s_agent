"""确证根因的标题、应用视角与机理不必逐字(root_wording,v1.7.3 rc10)。

守这几条:
  · 确证根因的标题不是原文,但数字与对象都出自所引实测、没有说反时保留,不再整句清空;
    数字核对不了的照旧清空,并列进「未作为写作依据」;
  · 正反核对:实测只以否定出现的说法写成肯定、实测肯定的写成否定、「由 A 升至 B」方向或先后说反,都不放行;
    别的对象的否定、读数开头的取数说明、「（依据：…）」括注不算实测的正反;
  · 机理按「。；」分句核,留下过关的分句,只把没过的分句列出;承接被删分句的那句一并不留;
    一句都没过的照旧整栏清空;
  · 潜在根因照旧逐字。
样例的语句号、函数名、槽名、时刻与数值都是虚构的。
"""
from common.evidence import root_wording
from common.evidence.corrections import Material
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import ConfirmCheck, RootCause

FUNC = EvidenceItem("E1", "sqltune.plan", "此刻（现做的估算，未执行），计划条件里的自定义函数：s.f_demo、4711 的 易变性 = 不是 "
                    "immutable（依据：immutable 函数在生成计划时会被折叠成常量）", metric="易变性", value="不是 immutable",
                    objects=("s.f_demo", "4711"))
EARLY = EvidenceItem("E2", "record:gaussdb-topsql span --by time", "评估时段 2030-03-01 08:00:00 – 2030-03-01 10:00:00，"
                     "Top SQL（时段增量）：4711 的 avg_ms（平均耗时(毫秒)）= 31.5", metric="avg_ms", value=31.5,
                     objects=("4711",), ts="2030-03-01 10:00:00")
LATE = EvidenceItem("E3", "record:gaussdb-topsql span --by time", "评估时段 2030-03-02 08:00:00 – 2030-03-02 10:00:00，"
                    "Top SQL（时段增量）：4711 的 avg_ms（平均耗时(毫秒)）= 87.2", metric="avg_ms", value=87.2,
                    objects=("4711",), ts="2030-03-02 10:00:00")
SLOT = EvidenceItem("E4", "gaussdb-health", "复制槽 slot_demo 的回收落后量 = 5000（这个槽不活跃，挡住回收下限）",
                    metric="回收落后量", value=5000, objects=("slot_demo",))
OTHER = EvidenceItem("E5", "gaussdb-health", "复制槽 slot_other 的回收落后量 = 12（按读数不是挡住回收下限的那个）",
                     metric="回收落后量", value=12, objects=("slot_other",))
ITEMS = (FUNC, EARLY, LATE, SLOT, OTHER)
REASON = "所引来源未证实该表述"


def _material():
    ledger = EvidenceLedger(ledger_id="L-1", instance_key="demo", env_summary="", eval_window={}, started_at=0.0,
                            items=ITEMS, query_text="语句 4711 最近变慢了")
    return Material(ledger, None, "", "")


def _root(title, mechanism="", ids=("E1", "E2", "E3")):
    return RootCause(title=title, app_view="", db_mechanism=mechanism, primary_object="4711", evidence_ids=ids,
                     confirm_check=ConfirmCheck(exists_ids=ids[:1], time_match_ids=ids, magnitude_ids=ids[-1:],
                                                chain_closed_ids=ids[:1]))


def _project(rc, potential=False):
    m = _material()
    return m.root(rc, 0, "", {}, potential=potential), m.changes


def test_title_in_own_words_is_kept_when_numbers_and_objects_are_measured():
    title = "语句 4711 的过滤条件调用不是 immutable 的函数 s.f_demo，单次耗时由 31.5ms 升至 87.2ms"
    got, changes = _project(_root(title))
    assert got.title == title and not [c for c in changes if c.field.endswith(".title")]


def test_title_with_an_unmeasured_number_is_still_dropped():
    title = "语句 4711 的过滤条件调用函数 s.f_demo，单次耗时升至 95.0ms"
    got, changes = _project(_root(title))
    assert got.title == ""
    assert [(c.field, c.original, c.reason) for c in changes] == [("root_causes[0].title", title, REASON)]


def test_flipped_statements_are_caught_even_when_numbers_and_objects_match():
    rows = (FUNC, EARLY, LATE)
    assert root_wording.flipped("函数 s.f_demo 是 immutable 函数", rows) == "immutable"
    assert root_wording.flipped("函数 s.f_demo 已声明 immutable", rows) == "immutable"
    assert root_wording.flipped("语句 4711 单次耗时由 87.2ms 降至 31.5ms", rows)       # 先后说反
    assert root_wording.flipped("语句 4711 单次耗时由 87.2ms 升至 31.5ms", rows)       # 方向自相矛盾
    assert root_wording.flipped("复制槽 slot_demo 正处于活跃状态", (SLOT,)) == "活跃"
    assert root_wording.flipped("复制槽 slot_demo 没有挡住回收下限", (SLOT,)) == "挡住"
    got, _ = _project(_root("语句 4711 的过滤条件调用 immutable 函数 s.f_demo，单次耗时由 31.5ms 升至 87.2ms"))
    assert got.title == ""


def test_the_same_facts_said_the_right_way_are_not_flagged():
    rows = (FUNC, EARLY, LATE)
    assert root_wording.flipped("函数 s.f_demo 不是 immutable", rows) == ""
    assert root_wording.flipped("函数 s.f_demo 未声明 immutable", rows) == ""
    assert root_wording.flipped("语句 4711 单次耗时由 31.5ms 升至 87.2ms", rows) == ""
    assert root_wording.flipped("复制槽 slot_demo 不活跃，挡住回收下限", (SLOT,)) == ""


def test_another_objects_negation_and_reading_notes_do_not_count():
    assert root_wording.flipped("复制槽 slot_demo 挡住回收下限", (SLOT, OTHER)) == ""        # 「不是挡住」说的是 slot_other
    assert root_wording.flipped("语句 4711 每次执行都对每一行调用 s.f_demo", (FUNC,)) == ""   # 「未执行」是取数说明


def test_mechanism_keeps_the_measured_clauses_and_lists_only_the_rest():
    mechanism = "语句 4711 的过滤条件对每一行调用 s.f_demo；单次耗时由 31.5ms 升至 87.2ms；调用量约 9999 万次。"
    got, changes = _project(_root("语句 4711 变慢", mechanism))
    assert got.db_mechanism == "语句 4711 的过滤条件对每一行调用 s.f_demo；单次耗时由 31.5ms 升至 87.2ms；"
    dropped = [c.original for c in changes if c.field == "root_causes[0].db_mechanism"]
    assert dropped == ["调用量约 9999 万次。"]


def test_a_clause_leaning_on_a_dropped_one_goes_with_it():
    mechanism = "语句 4711 的过滤条件对每一行调用 s.f_demo；调用量约 9999 万次；因此单次耗时上升。"
    got, changes = _project(_root("语句 4711 变慢", mechanism))
    assert got.db_mechanism == "语句 4711 的过滤条件对每一行调用 s.f_demo；"
    assert [c.original for c in changes if c.field.endswith("db_mechanism")] == ["调用量约 9999 万次；", "因此单次耗时上升。"]


def test_nothing_measured_keeps_the_old_whole_field_drop():
    mechanism = "调用量约 9999 万次；单次耗时升至 95.0ms。"
    got, changes = _project(_root("语句 4711 变慢", mechanism))
    assert got.db_mechanism == ""
    assert [c.original for c in changes if c.field.endswith("db_mechanism")] == [mechanism]


def test_potential_roots_still_need_the_verbatim_wording():
    mechanism = "语句 4711 的过滤条件对每一行调用 s.f_demo；单次耗时由 31.5ms 升至 87.2ms。"
    got, changes = _project(_root("语句 4711 变慢", mechanism), potential=True)
    assert got.db_mechanism == ""
    assert [c.original for c in changes if c.field.endswith("db_mechanism")] == [mechanism]
