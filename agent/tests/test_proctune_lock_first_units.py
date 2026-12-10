"""proctune · 此刻有会话在执行这个过程、语句又多在等待时,下一步先查锁等待(编号 0)(common/proc_next_steps.py,1.6.2)。

起因:运行时线索里只在括注写「可能在等锁,用 gaussdb-lockwait 核实」,下一步的编号命令全是查语句历史
(slowsql / sqltune / topsql),模型照着编号往下查,不看此刻这几份会话在等谁 —— 同一过程被重复拉起、
互相挡在同一行上时,锁等待这一环就没有实测。
钉住:
  - 有会话在执行、且有语句多在等待(推算值)时,摘要与全文的下一步先给编号 0 的 lockwait 命令,1–3 编号不变;
  - 没有会话在执行、或语句不怎么等待时不加;
  - 摘要超上限时先压短下一步说明(命令不变),编号 0 与三条命令都保住,不超上限;
  - gaussdb-procinfo 给的下一步与 proctune 同一判定。
样例是通用假名字。
"""
import importlib
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_DIR = str(_ROOT / "skills" / "gaussdb-proctune" / "scripts")
sys.path.insert(0, str(_ROOT))

from common import output_split  # noqa: E402
from common import proc_next_steps as ns  # noqa: E402
from common import proc_runtime as pr  # noqa: E402
from common import proc_runtime_md as md  # noqa: E402

_SIBLINGS = ("proctune", "evidence", "verify", "render", "cost", "hypoindex", "sqlfetch", "sysprocs")
SESSION = "abcd1234efgh"
LOCK_CMD = "python3 $GSDB_SKILLS_DIR/gaussdb-lockwait/scripts/lockwait.py --session %s" % SESSION
REST = "## Procedure Source\n" + "  NULL;\n" * 300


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


class Runner:
    def __init__(self, sessions, statements):
        self.data = {pr.SESSIONS_SCRIPT: sessions, pr.STATEMENTS_SCRIPT: statements}

    def run(self, script, params=None):
        return self.data[script]


def _ses(pid, sid, schema, proc):
    return {"pid": pid, "sessionid": sid, "usename": "u", "app_name": "a", "state": "active",
            "query_sec": 2000, "xact_sec": 1, "wait_status": "", "wait_event": "", "block_sessionid": "0",
            "query_sample": "CALL %s.%s('2026-01-01')" % (schema, proc)}


def _runtime(schema="app", func="f_seq", proc="p_job", sessions=2, cpu="200.0"):
    body = ("\nBEGIN\n  FOR r IN SELECT id FROM %s.t_src LOOP\n"
            "    INSERT INTO %s.t_log(id, seq) VALUES (r.id, %s.%s('K'));\n  END LOOP;\nEND;\n"
            % (schema, schema, schema, func))
    stmt = {"unique_sql_id": "1234567890", "calls": "4000000", "total_sec": "2400.00", "avg_ms": "0.60",
            "cpu_sec": cpu, "io_sec": "100.0",
            "query": "INSERT INTO %s.t_log(id, seq) VALUES ($1, %s.%s(?))" % (schema, schema, func)}
    rows = [_ses("1402077205317%02d" % i, str(900 + i), schema, proc) for i in range(sessions)]
    return pr.collect(Runner(rows, [stmt]), schema, "", proc, body)


def test_live_sessions_that_mostly_wait_put_the_lock_check_first():
    assert md.lock_check_due(_runtime())
    assert not md.lock_check_due(_runtime(sessions=0))           # 没有会话在执行:不加
    assert not md.lock_check_due(_runtime(cpu="2200.0"))        # 语句不怎么等待:不加
    assert not md.lock_check_due(None)


def test_the_brief_and_full_steps_number_the_lock_check_zero_and_keep_one_to_three():
    brief = ns.brief_markdown(SESSION, lock_first=True).splitlines()
    assert brief[1].startswith("0. ") and brief[1].endswith("`%s`" % LOCK_CMD)
    assert [line[:3] for line in brief[2:5]] == ["1. ", "2. ", "3. "]
    assert "0. " not in ns.brief_markdown(SESSION)
    full = ns.markdown(SESSION, lock_first=True)
    assert full.index("0. " + ns.LOCK_WHY) < full.index("1. ") and LOCK_CMD in full
    assert [j["cmd"] for j in ns.as_json(SESSION, lock_first=True)][0] == LOCK_CMD
    assert len(ns.as_json(SESSION)) == 3


def test_compact_keeps_every_command():
    compact = ns.brief_markdown(SESSION, lock_first=True, compact=True)
    assert all(st.cmd in compact for st in (ns.lock_step(SESSION),) + ns.steps(SESSION))
    assert len(compact.encode()) < len(ns.brief_markdown(SESSION, lock_first=True).encode())


@pytest.mark.parametrize("names,depth", [(("app", "f_seq", "p_job"), 1),
                                         (("app_" + "s" * 40, "f_" + "n" * 50, "p_" + "j" * 40), 3)])
def test_the_summary_keeps_the_lock_check_and_three_commands_within_budget(proctune, names, depth):
    path = "/" + "/".join(["d" * 30] * depth) + "/details/gaussdb-proctune/" + "0" * 19 + "-0000-default.json"
    rt = _runtime(*names)
    out, _ = output_split.trim_markdown_summary(proctune.fit_summary(rt, "", SESSION, REST, path), path)
    assert len(out.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES
    assert "0. " in out and LOCK_CMD in out
    assert all(st.cmd in out for st in ns.steps(SESSION)) and "花在等待上" in out


def test_procinfo_gives_the_same_lock_check_first():
    src = (_ROOT / "skills" / "gaussdb-procinfo" / "scripts" / "procinfo.py").read_text(encoding="utf-8")
    assert src.count("lock_first=proc_runtime_md.lock_check_due(pe.runtime)") == 2   # 全文与 JSON 两处,与 proctune 一致


def test_no_live_session_summary_has_no_lock_check(proctune):
    rt = _runtime(sessions=0)
    out, _ = output_split.trim_markdown_summary(proctune.fit_summary(rt, "", SESSION, REST, "/d/x.json"), "/d/x.json")
    assert LOCK_CMD not in out and all(st.cmd in out for st in ns.steps(SESSION))
