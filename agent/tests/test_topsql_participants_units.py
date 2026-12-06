"""SQL ID 相同仍须核对累计来源，旧基线与单侧参与方只产生可证观察。"""
import json
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "skills/gaussdb-topsql/scripts"))
import delta


def sample(at, groups, *, legacy=False):
    record = {"unique_sql_id": "42", "query": "select * from orders", "calls": sum(m[2] for m in groups),
              "total_sec": sum(m[3] for m in groups) / 1e6, "rows": 0}
    if not legacy:
        record["participant_counters"] = json.dumps(groups)
    return delta.from_rows(at, [record])


def member(node, user, calls, seconds):
    return [node, user, calls, round(seconds * 1e6), 0, 0, 0]


@pytest.mark.parametrize("different", [("n", "other"), ("other", "u")])
def test_equal_statement_id_with_a_different_source_has_no_window_delta(different):
    before = sample("t1", [member("n", "u", 10, 3)])
    after = sample("t2", [member(*different, 13, 4.5)])
    result = delta.diff(before, after, 60)
    obs, = result.endpoint_observations
    assert not result.rows and (obs.window_status, obs.end_calls, obs.end_total_sec) == ("participants_changed", 13, 4.5)
    assert obs.paired_calls is None


def test_partially_matched_sources_keep_only_the_comparable_groups_measured():
    before = sample("t1", [member("n", "u", 10, 3)])
    after = sample("t2", [member("n", "u", 13, 4.5), member("other", "u", 100, 20)])
    result = delta.diff(before, after, 60)
    obs, = result.endpoint_observations
    assert not result.rows and (obs.end_calls, obs.end_total_sec) == (113, 24.5)
    assert (obs.paired_participants, obs.paired_calls, obs.paired_total_sec) == (1, 3, 1.5)


def test_one_source_regression_is_visible_even_if_the_aggregate_increases():
    before = sample("t1", [member("a", "u", 10, 3), member("b", "u", 5, 1)])
    after = sample("t2", [member("a", "u", 21, 7.5), member("b", "u", 2, .3)])
    result = delta.diff(before, after, 60)
    obs, = result.endpoint_observations
    assert result.reset and not result.rows and obs.window_status == "counter_decreased"
    assert (obs.paired_calls, obs.paired_total_sec) == (11, 4.5)


def test_stable_sources_keep_measured_deltas_after_saving_the_baseline(tmp_path):
    before = sample("t1", [member("b", "u", 5, 1), member("a", "u", 10, 3)])
    after = sample("t2", [member("a", "u", 13, 4.5), member("b", "u", 7, 1.3)])
    path = tmp_path / "baseline.json"
    assert delta.save_baseline(path, before)
    baseline, _ = delta.load_baseline(path)
    row, = delta.diff(baseline, after, 60).rows
    assert (row.calls, row.total_sec, row.rows, row.is_new) == (5, 1.8, 0, False)


def test_legacy_whitelist_and_cached_totals_keep_end_observations(tmp_path):
    before = sample("t1", [member("n", "u", 10, 3)], legacy=True)
    after = sample("t2", [member("n", "u", 13, 4.5)])
    path = tmp_path / "baseline.json"
    assert delta.save_baseline(path, before)
    baseline, _ = delta.load_baseline(path)
    for end in (after, sample("t2", [member("n", "u", 13, 4.5)], legacy=True)):
        result = delta.diff(baseline, end, 60)
        obs, = result.endpoint_observations
        assert not result.rows and obs.window_status == "participant_scope_unknown"
        assert (obs.end_calls, obs.end_total_sec) == (13, 4.5)
