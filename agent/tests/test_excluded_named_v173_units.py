"""写作素材 · 「正文禁提」放行判断点了名、或与所引读数同一对象同一时刻的实测(common/evidence/excluded_named.py,v1.7.3 rc8)。

机制:
  1. 根因文字或提交者转述的关键事实点了名、台账里又有实测条目的对象,不进禁提(素材不能一边转述一边禁提);
  2. 时间线事件的对象与时刻(到分钟)已出现在同一条所引读数里的(同一次统计收集的两份记录),不进禁提;
  3. 判断与所引读数都没出现过的对象、同一对象别的时刻的事件,照旧列进禁提。
样例是通用假名字与虚构数值。
"""
from common.evidence import excluded_named, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.schema import StructuredJudgment


def _item(eid, summary, objects=(), value=1.0, metric="m", category="c", source="record:gaussdb-x"):
    return EvidenceItem.from_dict({"id": eid, "source": source, "kind": "measured", "category": category,
                                   "metric": metric, "summary": summary, "value": value, "objects": list(objects)})


def _ledger(*items, timeline=()):
    return EvidenceLedger(ledger_id="L", instance_key="k", env_summary="", query_text="今天比昨天慢", items=items,
                          timeline=tuple(timeline))


def _judgment(*eids, facts=(), title="语句 1001 单次耗时上涨", missing=""):
    root = {"title": title, "primary_object": "1001", "evidence_ids": list(eids)}
    if missing:
        root["missing"] = missing
    return StructuredJudgment.from_dict({"status": "potential", "root_causes": [root], "facts": list(facts)})


ROOT = _item("E1", "语句 1001 平均耗时 2.1ms → 5.3ms", objects=("1001",))
PARAM = _item("E2", "快照区间内参数变化：demo_track_level 的 新值 = all（旧值=top）", objects=("demo_track_level",),
              value="all", metric="新值")
OTHER = _item("E3", "语句 2002 CPU 时间 12.5 秒", objects=("2002",))
ANALYZE = _item("E4", "统计收集时刻：s1.t_job 的 最近一次自动 ANALYZE = 2026-01-02 01:46:51", objects=("s1.t_job", "1001"),
                value="2026-01-02 01:46:51", metric="最近一次自动 ANALYZE", category="统计收集时刻")


def _event(ts, table):
    return {"ts": ts, "source": "change.recent_stats", "category": "stats", "summary": "统计/回收更新: %s" % table,
            "objects": [table], "evidence_id": ""}


def test_object_named_in_relayed_facts_is_not_excluded():
    judgment = _judgment("E1", facts=["近 24 小时唯一参数变化为 demo_track_level top→all"])
    lines = renderer._excluded_brief(_ledger(ROOT, PARAM, OTHER), judgment, {"E1"}, [])
    assert not any("demo_track_level" in ln for ln in lines)
    assert "- 2002" in lines                                   # 判断没点名的对象照旧禁提


def test_object_named_in_root_missing_is_not_excluded():
    judgment = _judgment("E1", missing="还要核对 demo_track_level 改成 all 之后的统计开销")
    lines = renderer._excluded_brief(_ledger(ROOT, PARAM, OTHER), judgment, {"E1"}, [])
    assert not any("demo_track_level" in ln for ln in lines) and "- 2002" in lines


def test_without_any_mention_the_param_stays_excluded():
    lines = renderer._excluded_brief(_ledger(ROOT, PARAM, OTHER), _judgment("E1"), {"E1"}, [])
    assert "- demo_track_level" in lines


def test_event_echoed_by_a_cited_reading_is_released():
    same = _event("2026-01-02 01:46:51+08:00", "s1.t_job")
    later = _event("2026-01-02 09:12:00+08:00", "s1.t_job")           # 同一张表、别的时刻:不是同一件事
    unrelated = _event("2026-01-02 01:46:51+08:00", "s2.t_far")       # 同一时刻、别的表
    ledger = _ledger(ROOT, ANALYZE, timeline=(same, later, unrelated))
    related, other = renderer._partition_timeline(
        ledger, {"E1"}, released=lambda e: excluded_named.released_event(e, [ROOT, ANALYZE], ""))
    assert related == []
    assert other == ["2026-01-02 09:12:00+08:00 统计/回收更新: s1.t_job",
                     "2026-01-02 01:46:51+08:00 统计/回收更新: s2.t_far"]


def test_event_named_by_the_judgment_is_released_only_with_its_moment():
    event = _event("2026-01-02 09:12:00+08:00", "s1.t_job")
    said = excluded_named.judgment_text(_judgment("E1", facts=["s1.t_job 最近 autoanalyze 2026-01-02 09:12:00"]))
    assert excluded_named.released_event(event, [ROOT], said)
    assert not excluded_named.released_event(event, [ROOT], "")
    # 判断只点了对象、没点这个时刻:根因表上别的时刻的事件照旧禁提
    other_time = excluded_named.judgment_text(_judgment("E1", title="s1.t_job 持锁阻塞写入"))
    assert not excluded_named.released_event(event, [ROOT], other_time)


def test_render_material_drops_the_echoed_event_from_the_exclusion_list():
    judgment = _judgment("E1", "E4")
    ledger = _ledger(ROOT, ANALYZE, OTHER, timeline=(_event("2026-01-02 01:46:51+08:00", "s1.t_job"),
                                                     _event("2026-01-02 03:00:00+08:00", "s2.t_far")))
    _lines, excluded, _rules = renderer._render_confirmed_brief(ledger, judgment)
    text = "\n".join(excluded)
    assert "s1.t_job" not in text and "s2.t_far" in text and "2002" in text


def test_named_needs_a_whole_name_and_skips_very_short_ones():
    assert excluded_named.named("s1.t_job", "统计 s1.t_job 刚收集过")
    assert not excluded_named.named("s1.t_job", "统计 s1.t_job2 刚收集过")
    assert not excluded_named.named("库", "核心库")
    assert not excluded_named.named("t_job", "s1.t_job")            # 前面接点号:是别的限定名的一部分


def test_judgment_text_tolerates_stand_ins_without_fields():
    class _Bare:
        pass
    assert excluded_named.judgment_text(_Bare()) == ""
