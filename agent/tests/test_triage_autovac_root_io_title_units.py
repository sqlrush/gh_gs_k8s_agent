"""自动清理根候选的标题:同时全速读写挤占磁盘读写时写两种机制(1.6.1-r2 复核)。

缘由(评测复核):阻塞链根部是自动清理、同一份首诊里活跃会话过半在等读写、自动清理的限速间隔实际为 0 时,
候选标题原来只写「持锁阻塞后续请求」;模型自己写出全速读写挤占磁盘读写的机制,会被证据门判成「所引来源未证实」。
现在:候选证据组里同时有「等读写过半」的等待分布和「限速实际为 0」的限速参数时,标题写两种机制;缺任一条保持原标题。
不新增根因,证据组不变;标题变长多出的字节补进首诊摘要预算,不挤掉证据行。会话号、表名、应用名都是虚构的,不连库。
"""
import json
import types

from common import lockholder
from common.evidence.ledger import from_triage_pack
from common.evidence.submission import prepare_submission
from common.triage import pack, session_mix, summary, vacuum_root
from test_triage_autovac_root_target_units import COST_ROWS
from test_triage_autovac_root_units import QUESTION, Runner, _rows

IO_TITLE = vacuum_root.IO_TITLES[lockholder.WRAPAROUND]


def _io_sessions(n, status="wait io"):
    return [dict(sessionid=str(100 + i), pid=str(100 + i), state="active", block_sessionid="0", client_connection="1",
                 app_name="app-c", query_sample="SELECT 1", query_sec="1.0", wait_status=status) for i in range(n)]


def _scene(io=4, cost=COST_ROWS):
    rows = _rows()
    rows["emergency.snapshot_capture"] = rows["emergency.snapshot_capture"] + _io_sessions(io)
    if cost is not None:
        rows[vacuum_root.SETTINGS_SOURCE] = cost
    return rows


def _triage(tmp_path, rows):
    return pack.collect_triage(Runner(rows), query_text=QUESTION, kb_dir=tmp_path / "none", detail_dir=tmp_path)


def _template(result):
    return json.loads(summary.render_triage_stdout(result, "/tmp/ledger.json").rstrip("\n").split("\n")[-2])


def _submit(result, judgment):
    return prepare_submission(from_triage_pack(result, query_text=QUESTION), judgment)


def test_io_majority_and_unthrottled_cleanup_name_both_mechanisms(tmp_path):
    result = _triage(tmp_path, _scene())
    cause, = result.candidate_causes
    assert cause["title"] == IO_TITLE
    by_id = {e.id: e for e in result.evidence}
    sources = {by_id[i].source for i in cause["evidence_ids"]}
    assert {session_mix.WAIT_SOURCE, vacuum_root.SETTINGS_SOURCE} <= sources        # 两条依据都在证据组里


def test_copied_template_with_both_mechanisms_passes_the_gate(tmp_path):
    result = _triage(tmp_path, _scene())
    template = _template(result)
    assert template["root_causes"][0]["db_mechanism"] == IO_TITLE
    checked = _submit(result, template)
    assert checked.result.ok, checked.result.violations
    assert checked.judgment.root_causes[0].db_mechanism == IO_TITLE


def test_each_clause_of_the_title_is_accepted_as_mechanism(tmp_path):
    result = _triage(tmp_path, _scene())
    for clause in IO_TITLE.split("，")[1:]:                  # 单独引用后两句,不因前句的「不限速」被当成否定
        judgment = dict(_template(result))
        judgment["root_causes"] = [dict(judgment["root_causes"][0], db_mechanism=clause)]
        checked = _submit(result, judgment)
        assert checked.result.ok, checked.result.violations
        assert checked.judgment.root_causes[0].db_mechanism == clause


def test_title_stays_lock_only_without_both_readings(tmp_path):
    plain = vacuum_root.TITLES[lockholder.WRAPAROUND]
    minority = _triage(tmp_path / "a", _scene(io=1))                                  # 等读写不过半
    paced = _triage(tmp_path / "b", _scene(cost=[dict(name="autovacuum_vacuum_cost_delay", setting="20")]))
    unread = _triage(tmp_path / "c", _scene(cost=None))                               # 没取到限速参数
    for result in (minority, paced, unread):
        cause, = result.candidate_causes
        assert cause["title"] == plain


def _row(source, metric="", value=None, summary_text=""):
    return types.SimpleNamespace(source=source, metric=metric, value=value, summary=summary_text)


def test_title_rule_reads_the_counts_not_the_words():
    mix = "同次会话采样中活跃前台会话 %d 个，按等待状态：%s"
    io_half = _row(session_mix.WAIT_SOURCE, value=10, summary_text=mix % (10, "wait io 6 个（app-c 6 个）"))
    io_exact_half = _row(session_mix.WAIT_SOURCE, value=10, summary_text=mix % (10, "wait io 5 个（app-c 5 个）"))
    io_second = _row(session_mix.WAIT_SOURCE, value=10,
                     summary_text=mix % (10, "在 CPU 上（无等待） 7 个（app-c 7 个）；wait io 3 个（app-c 3 个）"))
    zero = _row(vacuum_root.SETTINGS_SOURCE, vacuum_root.COST_METRIC, 0)
    paced = _row(vacuum_root.SETTINGS_SOURCE, vacuum_root.COST_METRIC, 20)
    for cleanup in (lockholder.WRAPAROUND, lockholder.AUTOVACUUM):
        assert vacuum_root.title(cleanup, [io_half, zero]) == vacuum_root.IO_TITLES[cleanup]
        assert vacuum_root.title(cleanup) == vacuum_root.TITLES[cleanup]
        for context in ([io_exact_half, zero], [io_second, zero], [io_half, paced], [io_half], [zero]):
            assert vacuum_root.title(cleanup, context) == vacuum_root.TITLES[cleanup]
    assert vacuum_root.title("", [io_half, zero]) == ""


def test_summary_budget_covers_the_longer_title(tmp_path):
    """标题在候选行与判断模板里各出现一次:多出的字节补进摘要预算,证据行不被挤掉;原标题预算不变。"""
    widened = vacuum_root.widened_bytes(IO_TITLE)
    assert widened == len(IO_TITLE.encode()) - len(vacuum_root.TITLES[lockholder.WRAPAROUND].encode()) > 0
    assert vacuum_root.widened_bytes(vacuum_root.TITLES[lockholder.WRAPAROUND]) == 0
    assert vacuum_root.widened_bytes("") == 0
    both = _triage(tmp_path / "a", _scene())
    plain = _triage(tmp_path / "b", _scene(io=1))
    assert summary.stdout_budget(both) - summary.stdout_budget(plain) == 2 * widened
    out = summary.render_triage_stdout(both, "/tmp/ledger.json")
    assert out.count(IO_TITLE) == 2
