"""白名单通用取数的实测记账(v1.7.1):diagnose.py record -- gaussdb-whitelist run …

  · 只放行 run(search / show / propose 不是实测);本地 SQL 用 --local-sql 参数或 --local-sql-stdin 输入块
    (record 只为这一个参数把收到的输入块转给技能,其余技能仍不读标准输入);
    --ledger 由 record 自己补成本轮台账(预算按问题计),命令里写了就拒;
  · run 的 JSON 转成条目:一条概况(编号、名称、来源、参数、原始 / 结果行数、截断、本地 SQL)+ 前几行逐列数值,
    来源记成 record:gaussdb-whitelist run;对象取标识列与文字列,客户端地址不进台账;条目里没有条目的 SQL 正文。
"""
import json
import pathlib
import subprocess

import pytest

from common import skillrecord
from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.skillrecord import whitelist as wlrec

RUN = {"entry": {"id": "601", "name": "备库冲突统计", "origin": "site"}, "params": {"db_name": "orders"},
       "exec_db": "postgres", "raw_rows": 3, "truncated": False,
       "local_sql": "SELECT datname, confl_snapshot, confl_lock FROM t WHERE confl_snapshot > 0",
       "columns": ["datname", "confl_snapshot", "confl_lock", "client_addr"],
       "rows": [["orders", "412", "3", "10.1.2.3"]], "row_count": 1, "saved_to": None,
       "fetched_at": "2026-12-16 14:20:05"}


def _cmd(*args):
    return skillrec.parse_command(["gaussdb-whitelist", *args], skillrecord.supported())


def test_only_run_is_recordable_and_local_sql_must_be_inline():
    assert "gaussdb-whitelist" in skillrecord.supported() and "gaussdb-whitelist" in skillrec.SKILLS
    cmd = _cmd("run", "--id", "601", "--local-sql", "SELECT * FROM t", "--param", "db_name=orders")
    assert cmd.label == "gaussdb-whitelist run"
    assert _cmd("run", "--id", "601", "--local-sql=SELECT 1 FROM t").args[-1] == "--local-sql=SELECT 1 FROM t"
    assert _cmd("run", "--id", "1", "--local-sql-stdin").args[-1] == "--local-sql-stdin", "输入块形式也放行(record 转发)"
    for bad, why in ((("search", "--need", "x"), "只放行子命令"), (("propose", "--sql", "SELECT 1"), "只放行子命令"),
                     (("run", "--id", "1", "--ledger", "/x.json"), "由 record 自己补"),
                     (("run", "--id", "1", "--format", "md"), "由 record 自己补")):
        with pytest.raises(skillrec.RecordUsageError) as exc:
            _cmd(*bad)
        assert why in str(exc.value), (bad, str(exc.value))


def test_record_appends_the_round_ledger_for_the_budget_only_for_whitelist():
    argv = skillrec.build_argv(_cmd("run", "--id", "601"), pathlib.Path("/skills"), "s1", "/state/evidence/k/L.json")
    assert argv[1] == "/skills/gaussdb-whitelist/scripts/whitelist.py"
    assert argv[2:] == ["run", "--id", "601", "--format", "json", "--ledger", "/state/evidence/k/L.json", "--session", "s1"]
    health = skillrec.parse_command(["gaussdb-health"], skillrecord.supported())
    assert "--ledger" not in skillrec.build_argv(health, pathlib.Path("/skills"), "s1", "/x.json")


def test_run_payload_becomes_an_overview_and_row_values():
    items = skillrecord.convert("gaussdb-whitelist", RUN)
    overview, *rows = items
    assert overview["metric"] == wlrec.OVERVIEW and overview["value"] == 1 and overview["objects"] == ["实例"]
    for text in ("白名单条目 #601 备库冲突统计", "本行白名单条目", "db_name=orders", "原始 3 行", "结果 1 行",
                 "本地再加工 SELECT datname", "此刻（检查于 2026-12-16 14:20:05）"):
        assert text in overview["summary"], text
    assert [(r["metric"], r["value"], r["objects"]) for r in rows] == [
        ("confl_snapshot", 412, ["datname=orders"]), ("confl_lock", 3, ["datname=orders"])]
    assert all(r["source"] == "gaussdb-whitelist run" and r["ts"] == "2026-12-16 14:20:05" for r in items)
    assert "10.1.2.3" not in json.dumps(items, ensure_ascii=False), "客户端地址不进台账"


def test_time_window_params_give_a_window_scope_and_truncation_is_noted():
    payload = dict(RUN, params={"begin_time": "2026-12-16 13:00:00", "end_time": "2026-12-16 14:00:00", "limit": "200"},
                   truncated=True, local_sql=None, entry={"id": "9", "name": "", "origin": "adhoc"})
    overview = skillrecord.convert("gaussdb-whitelist", payload)[0]
    assert overview["ts"] == "2026-12-16 14:00:00" and "13:00:00" in overview["summary"]
    assert "已截断" in overview["summary"] and "宽口径条目" in overview["summary"] and "本地再加工" not in overview["summary"]


def test_rows_beyond_the_first_five_are_details_and_dict_rows_work():
    rows = [{"name": "work_mem", "setting": str(i), "unit": "kB"} for i in range(8)]
    payload = dict(RUN, columns=[], rows=rows, row_count=8, local_sql=None)
    assert len(skillrecord.convert("gaussdb-whitelist", payload)) == 1 + 5
    assert len(skillrecord.convert("gaussdb-whitelist", payload, dims=["*"])) == 1 + 8
    text_only = dict(RUN, columns=["name", "state"], rows=[["slot_a", "active"]], row_count=1)
    _, row = skillrecord.convert("gaussdb-whitelist", text_only)
    assert row["metric"] == "行" and "state=active" in row["summary"]


@pytest.mark.parametrize("bad", [{"rows": []}, [], {"entry": {"name": "缺编号"}}])
def test_malformed_payloads_are_refused(bad):
    with pytest.raises(skillrecord.RecordError):
        skillrecord.convert("gaussdb-whitelist", bad)


def test_record_end_to_end_adds_numbered_items_with_the_record_source():
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例",
                            items=(EvidenceItem(id="E1", source="triage.replication", summary="回放延迟 35 秒"),))
    state, ran, out = {"ledger": ledger}, [], []

    class Proc:
        stdout, returncode, stderr = json.dumps(RUN), 0, ""

    def update(fn):
        state["ledger"] = fn(state["ledger"])

    rc = skillrec.cli(["--", "gaussdb-whitelist", "run", "--id", "601"], ledger=ledger, ledger_ref="/tmp/L1.json",
                      budget_s=120.0, update=update, skills_dir=pathlib.Path("/skills"), session="s1",
                      run=lambda cmd, **kw: ran.append(cmd) or Proc(), out=out.append, err=out.append)
    assert rc == 0 and "--ledger" in ran[0] and ran[0][ran[0].index("--ledger") + 1] == "/tmp/L1.json"
    added = state["ledger"].items[1:]
    assert [it.id for it in added] == ["E2", "E3", "E4"]
    assert {it.source for it in added} == {"record:gaussdb-whitelist run"} and all(it.kind == "measured" for it in added)
    assert "已记入台账 3 条（E2–E4），来源 gaussdb-whitelist run" in out[0]


def test_run_notes_reach_the_overview():
    payload = dict(RUN, notes=["结果 120 行,只列前 50 行,全部已存 CSV", ""])
    overview = skillrecord.convert("gaussdb-whitelist", payload)[0]
    assert "说明：结果 120 行,只列前 50 行,全部已存 CSV" in overview["summary"]



# ---------------------------------------------------------------- w3 真模型评测后的修正(v1.7.1)

def test_numeric_strings_become_numbers_without_changing_how_they_read():
    assert [wlrec._typed(v) for v in ("412", "-3", "0.5", "1.50", "007", "1e3", "abc", 7)] == [
        412, -3, 0.5, "1.50", "007", "1e3", "abc", 7]


def test_whitelist_readings_prove_magnitude_like_skill_readings():
    """证据门的量级核对认数字型读数:中间件按字符串返回的 412 记成数字后,与技能实测同等。"""
    from common.evidence import grounding
    from common.evidence.ledger import EvidenceItem as Item
    rows = skillrecord.convert("gaussdb-whitelist", RUN)
    snapshot = next(r for r in rows if r["metric"] == "confl_snapshot")
    assert grounding._size_proof(Item.from_dict(dict(snapshot, id="E2")))


def test_the_record_echo_keeps_key_columns_of_a_wide_row():
    """宽表(审计明细一类):回显截在 160 字以内时,账号、结果、次数这些关键列仍在里面(地址按红线不进台账)。"""
    wide = dict(RUN, entry={"id": "607", "name": "登录审计", "origin": "site"}, params={},
                columns=["username", "type", "result", "detail", "client_conninfo", "cnt"],
                rows=[["qry_user", "login_failed", "failed", "password authentication failed for user qry_user " * 3,
                       "gsql@10.31.16.99", "37"]], row_count=1, local_sql=None)
    _, count = skillrecord.convert("gaussdb-whitelist", wide)
    echo = skillrec._clip(count["summary"])
    for must in ("条目 #607", "username=qry_user", "type=login_failed", "result=failed", "cnt = 37"):
        assert must in echo, (must, echo)
    assert count["value"] == 37 and "10.31.16.99" not in count["summary"]



def test_a_skill_refusal_is_passed_through_instead_of_a_conversion_error():
    """技能非零退出、输出 {"error", "problems"}(如次数用完):原样转出原因,台账不变;不再报「转不成台账条目(缺 entry)」。"""
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例")
    err = []

    class Proc:
        stdout = json.dumps({"error": "本问题的白名单取数次数已用完", "problems": ["执行 4/4", "请基于现有证据作答"]})
        returncode, stderr = 3, ""

    def update(fn):
        raise AssertionError("拒绝时不该改台账")

    rc = skillrec.cli(["--", "gaussdb-whitelist", "run", "--id", "601"], ledger=ledger, ledger_ref="/tmp/L1.json",
                      budget_s=120.0, update=update, skills_dir=pathlib.Path("/skills"), session="s1",
                      run=lambda cmd, **kw: Proc(), out=err.append, err=err.append)
    assert rc == 3 and "本问题的白名单取数次数已用完" in err[0] and "执行 4/4" in err[0] and "缺 entry" not in err[0]
    assert skillrec.refusal_text(0, {"error": "x"}) == "" and skillrec.refusal_text(3, {"rows": []}) == ""



def _cli_with_stdin(args, stdin_text, ran):
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例")
    out = []

    class Proc:
        stdout, returncode, stderr = json.dumps(RUN), 0, ""

    def run(cmd, **kw):
        ran.append((cmd, kw))
        return Proc()

    rc = skillrec.cli(["--", "gaussdb-whitelist", "run", "--id", "601", *args], ledger=ledger, ledger_ref="/tmp/L1.json",
                      budget_s=120.0, update=lambda fn: fn(ledger), skills_dir=pathlib.Path("/skills"), session="s1",
                      run=run, out=out.append, err=out.append, stdin_reader=lambda: stdin_text)
    return rc, out


def test_record_forwards_the_local_sql_input_block_only_for_that_flag():
    ran = []
    rc, _ = _cli_with_stdin(["--local-sql-stdin"], "SELECT datname, count(*) FROM t GROUP BY 1\n", ran)
    assert rc == 0 and ran[0][1]["input"] == "SELECT datname, count(*) FROM t GROUP BY 1\n" and "stdin" not in ran[0][1]
    ran.clear()
    rc, _ = _cli_with_stdin(["--local-sql", "SELECT * FROM t"], "不该被读到", ran)
    assert rc == 0 and ran[0][1]["stdin"] is subprocess.DEVNULL and "input" not in ran[0][1], "别的写法照旧不转发"
    ran.clear()
    rc, out = _cli_with_stdin(["--local-sql-stdin"], "  ", ran)
    assert rc == 2 and not ran and "<<'SQL' 输入块" in out[0]
    rc, out = _cli_with_stdin(["--local-sql-stdin"], "x" * (skillrec.STDIN_MAX + 1), ran)
    assert rc == 2 and not ran


def test_other_skills_never_get_the_input_block():
    ran = []
    cmd = skillrec.parse_command(["gaussdb-health"], skillrecord.supported())
    assert skillrec.stdin_for(cmd, lambda: "SELECT 1") is None


def test_record_preserves_explicit_byte_unit_for_storage_columns():
    payload = dict(RUN, columns=["relname", "index_bytes", "idx_scan"], row_count=1,
                   rows=[["t", "9000000000", "4"]], local_sql=None)
    _, size, scans = skillrecord.convert("gaussdb-whitelist", payload)
    assert size["value"] == 9000000000 and "index_bytes = 9000000000 字节" in size["summary"]
    assert "idx_scan = 4 字节" not in scans["summary"]
