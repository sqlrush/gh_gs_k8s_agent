"""存储过程里执行内容由入参决定的动态 SQL:找出入参与候选取值,报告里请用户提供(2026-11-30 口径)。"""
import importlib
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_DIR = str(_ROOT / "skills" / "gaussdb-proctune" / "scripts")
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, _DIR)

import dyncall  # noqa: E402
import procanalyze as pa  # noqa: E402

# proctune.py 的同级模块(evidence / verify / render …)与 sqltune 的同名:临时换进来、用完换回,不污染别的测试文件
_SIBLINGS = ("proctune", "evidence", "verify", "render", "cost", "hypoindex", "sqlfetch", "sysprocs")


@pytest.fixture()
def proctune():
    saved = {k: sys.modules.pop(k) for k in _SIBLINGS if k in sys.modules}
    sys.path.insert(0, _DIR)
    try:
        yield importlib.import_module("proctune")
    finally:
        for k in _SIBLINGS:
            sys.modules.pop(k, None)
        sys.modules.update(saved)
        sys.path.remove(_DIR)

ARGS = "in_interface_name varchar, in_job_seq numeric, in_job_param varchar, OUT oi_flag int, OUT os_msg varchar"
SCHEDULER = """DECLARE
  v_sql varchar2(4000);
  v_call varchar2(4000);
  ctx int;
BEGIN
  UPDATE cidp_job_list SET session_id = 1 WHERE job_seq = in_job_seq;
  COMMIT;
  IF in_interface_name = 'proc_load_bill' OR in_interface_name IN ('proc_sync_acct', 'proc_report') THEN
    NULL;
  END IF;
  v_call := in_interface_name || '(' || in_job_param || ')';
  v_sql := 'call ' || v_call;
  ctx := dbe_sql.register_context();
  dbe_sql.sql_set_sql(ctx, v_sql, 1);
  EXECUTE IMMEDIATE 'truncate table tmp_x';
END"""


def _args():
    return pa.parse_args(ARGS)


def test_a_dynamic_call_built_from_parameters_is_found_with_the_values_seen_in_the_source():
    found = dyncall.sites(SCHEDULER, _args())
    assert len(found) == 1, "纯字符串常量的 EXECUTE 不算(执行什么是固定的)"
    s = found[0]
    assert s.how == "DBE_SQL" and s.line == 14
    assert s.params == ("in_interface_name", "in_job_param"), "顺着 v_sql → v_call 往回追到入参"
    assert s.candidates == ("'proc_load_bill'", "'proc_sync_acct'", "'proc_report'")


def test_execute_using_a_parameter_is_found_too():
    body = "BEGIN\n  v_sql := 'select * from t where a = ' || in_a;\n  EXECUTE v_sql INTO r;\nEND"
    found = dyncall.sites(body, pa.parse_args("in_a varchar"))
    assert [(f.how, f.params) for f in found] == [("EXECUTE", ("in_a",))]


def test_the_section_asks_the_user_which_value_and_is_empty_without_dynamic_sql():
    text = dyncall.ask_section(dyncall.sites(SCHEDULER, _args()))
    assert text.startswith("\n## 需要用户提供的信息") and "第 14 行(DBE_SQL)" in text
    assert "`in_interface_name`、`in_job_param` 平时传哪些值、哪一个最慢" in text and "'proc_load_bill'" in text
    assert dyncall.ask_section(()) == ""
    assert dyncall.sites("BEGIN\n  EXECUTE IMMEDIATE 'analyze t';\nEND", ()) == ()


def test_the_collect_report_carries_the_question_after_the_runtime_attribution(proctune):
    d = pa.analyze("gmag", "proc_program_file_interface", "plpgsql", SCHEDULER, ARGS)
    pe = proctune.ProcEvidence(proc=d, structure=pa.scan_structure(d.body), embedded=[], runtime_note="n/a",
                               gucs=[], dynamic=dyncall.sites(d.body, d.args))
    out = proctune.proc_collect_report(pe)
    assert out.index("## 需要用户提供的信息") > out.index("## Runtime Attribution")
    assert '"ask_user"' in proctune._collect_json(pe)


def test_dispatcher_summary_keeps_the_actual_question_and_full_source_separately(
        proctune, monkeypatch, tmp_path, capsys):
    import json
    body = ("--" + "长源码" * 900 + "\nBEGIN\n"
            "IF route IN ('refresh', 'archive') THEN EXECUTE 'CALL ops.' || route; END IF; END")
    proc = pa.analyze("ops", "dispatch", "plpgsql", body, "route text")
    pe = proctune.ProcEvidence(proc, pa.scan_structure(proc.body), [], "", [], dyncall.sites(proc.body, proc.args))
    monkeypatch.setattr(proctune.access, "for_conn", lambda *a, **kw: object())
    monkeypatch.setattr(proctune, "proc_collect", lambda *a: pe)
    monkeypatch.setattr(proctune.compat, "report_line", lambda *a: "")
    monkeypatch.setattr(proctune.output_split.gconfig, "state_dir", lambda: tmp_path)
    assert proctune.main(["collect", "ops.dispatch", "--summary"]) == 0
    out = capsys.readouterr().out
    assert "`route` 平时传哪些值、哪一个最慢？" in out and "'refresh'、'archive'" in out
    assert len(out.encode()) <= 2048 and "长源码" not in out
    detail = json.loads(next(tmp_path.rglob("*.json")).read_text())
    # 落盘的全文里源码完整(源码清单逐行带行号,见 common/proc_runtime_md.numbered_source)
    full = proctune.proc_runtime_md.numbered_source(body)
    assert full in detail["markdown"] and detail["dispatch_plan"]["mode"] == "single"
