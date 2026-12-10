"""proctune --summary 的摘要预算:超 2 KB 时按优先级降级。

起因:摘要里运行时线索后面新加了「含语句里调用的 `函数` 里面的执行与等待」半句,模式名、函数名、落盘路径稍长,
output_split 从尾部按行裁剪时就会先把下一步命令挤掉。现在超上限时先丢这半句(全文里保留),
「花在等待上」那句与下一步前三条命令要保住,输出不超过上限。
"""
import importlib
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_DIR = str(_ROOT / "skills" / "gaussdb-proctune" / "scripts")
sys.path.insert(0, str(_ROOT))

from common import output_split  # noqa: E402
from common import proc_next_steps  # noqa: E402
from common import proc_runtime as pr  # noqa: E402

# proctune.py 的同级模块与 sqltune 的同名:临时换进来、用完换回,不污染别的测试文件
_SIBLINGS = ("proctune", "evidence", "verify", "render", "cost", "hypoindex", "sqlfetch", "sysprocs")

SCHEMA = "app_" + "s" * 40
FUNC = "f_" + "n" * 50
PROC = "p_" + "j" * 40
SESSION = "abcd1234efgh"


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


def _ses(pid, sid, query_sec, schema, proc):
    return {"pid": pid, "sessionid": sid, "usename": "u", "app_name": "a", "state": "active",
            "query_sec": query_sec, "xact_sec": 1, "wait_status": "", "wait_event": "", "block_sessionid": "0",
            "query_sample": "CALL %s.%s('2026-01-01')" % (schema, proc)}


def _runtime(schema=SCHEMA, func=FUNC, proc=PROC):
    body = ("\nBEGIN\n  FOR r IN SELECT id FROM %s.t_src LOOP\n"
            "    INSERT INTO %s.t_log(id, seq) VALUES (r.id, %s.%s('K'));\n  END LOOP;\nEND;\n"
            % (schema, schema, schema, func))
    stmt = {"unique_sql_id": "1234567890", "calls": "4000000", "total_sec": "2400.00", "avg_ms": "0.60",
            "cpu_sec": "200.0", "io_sec": "100.0",
            "query": "INSERT INTO %s.t_log(id, seq) VALUES ($1, %s.%s(?))" % (schema, schema, func)}
    sessions = [_ses("140207720531712", "901", 2451, schema, proc), _ses("140207719483136", "902", 2151, schema, proc)]
    return pr.collect(Runner(sessions, [stmt]), schema, "", proc, body)


def _path(depth):
    return "/" + "/".join(["d" * 30] * depth) + "/details/gaussdb-proctune/" + "0" * 19 + "-0000-default.json"


REST = "## Procedure Source\n" + "  NULL;\n" * 300


def test_long_names_and_path_drop_the_callee_tail_first_and_keep_next_steps(proctune):
    rt = _runtime()
    assert rt.stmt_callees and "%s.%s" % (SCHEMA, FUNC) in rt.stmt_callees[0][1]
    path = _path(3)
    cmds = [st.cmd for st in proc_next_steps.steps(SESSION)]
    plain = proctune.proc_runtime_md.brief(rt) + "\n" + proc_next_steps.brief_markdown(SESSION) + "\n" + REST
    lost, _ = output_split.trim_markdown_summary(plain, path)
    assert cmds[2] not in lost                                   # 不降级时第 3 条命令会被挤掉
    out, cut = output_split.trim_markdown_summary(proctune.fit_summary(rt, "", SESSION, REST, path), path)
    assert cut and len(out.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES
    assert all(c in out for c in cmds) and "花在等待上" in out and "推算值,可能在等锁" in out
    assert "含语句里调用的" not in out                             # 先丢的是这半句
    assert "这条语句里调用了 `%s.%s`" % (SCHEMA, FUNC) in proctune.proc_runtime_md.markdown(rt)   # 全文里照样点名


def test_short_names_and_path_keep_the_callee_tail(proctune):
    rt = _runtime("app", "f_seq", "p_job")
    path = "/d/details/gaussdb-proctune/" + "0" * 19 + "-0000-default.json"
    out, _ = output_split.trim_markdown_summary(proctune.fit_summary(rt, "", SESSION, REST, path), path)
    assert "含语句里调用的 `app.f_seq` 里面的执行与等待" in out
    assert all(st.cmd in out for st in proc_next_steps.steps(SESSION))
    assert len(out.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES


def test_detail_hint_has_the_same_length_as_the_persisted_file(proctune, tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    saved = output_split.persist_detail("gaussdb-proctune", {"markdown": "x"})
    assert saved is not None and len(proctune._detail_hint()) == len(str(saved))


def test_no_runtime_still_builds_a_summary(proctune):
    text = proctune.fit_summary(None, "", SESSION, REST, _path(1))
    assert text.startswith("**") and proc_next_steps.steps(SESSION)[0].cmd in text
