"""diagnose.py detail --section ledger(1.7.2 rc7,common/triage/detail.py):只读本轮台账的全部条目。

首诊明细包只有首诊那几条;record 追加的条目原先用 detail 看不到。台账区块:
  · 同样核对会话与台账归属(别的会话、别的路径一律拒绝),只读,不改台账与明细文件;
  · 按页列出全部条目(含 record 追加的),--ids 看某几条的完整摘要,--source 只看一类来源;
  · 输出有字节上限,超出的整行不列并说明怎么缩小范围;
  · 巡检入口(inspect.py)转交 detail 时,台账区块同样由巡检的条目一览回答。
"""
import json
import pathlib

from common.evidence.ledger import EvidenceItem, append_items, load_ledger, update_ledger
from common.inspect import ledger_view
from common.triage import detail as tdetail
from test_triage_detail_units import Runner, diagnose_cli


def _added(n):
    return [EvidenceItem(id="", source="record:gaussdb-health", category="Connections by App", metric="连接数",
                         value=100 + i, objects=("app-%d" % i,), summary="此刻，Connections by App：app-%d 连接数 = %d"
                         % (i, 100 + i)) for i in range(n)]


def _setup(tmp_path, monkeypatch, capsys):
    from common import session
    from common.config import Connection

    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_RENDER_CALL", raising=False)
    # 首诊 --session 会把句柄写进 os.environ(子进程继承);先 setenv 记下原状,测完连同它一起还原
    monkeypatch.setenv(session.ENV_HANDLE, "")
    monkeypatch.delenv(session.ENV_HANDLE)
    monkeypatch.setattr(session, "_selected", None)
    conn = Connection(name="demo", type="gaussdb", host="localhost", port=5432, database="demo", user="demo")
    first, second = session.save(conn), session.save(conn)
    cli = diagnose_cli()
    monkeypatch.setattr(cli, "_resolve_runner_and_key",
                        lambda *_args, **_kw: (Runner(), cli.ep_store.instance_key_for(conn), None))
    assert cli.main(["triage", "--session", first, "--format", "json"]) == 0
    path = json.loads(capsys.readouterr().out)["ledger_file"]
    ledger = load_ledger(path)
    update_ledger(path, ledger, lambda current: append_items(current, _added(3)))
    return cli, path, first, second


def test_ledger_section_lists_record_items_of_the_same_session_only(tmp_path, monkeypatch, capsys):
    cli, path, first, second = _setup(tmp_path, monkeypatch, capsys)
    ids = [it.id for it in load_ledger(path).items]
    before = pathlib.Path(path).stat().st_mtime_ns
    assert cli.main(["detail", "--session", first, "--ledger", path, "--section", "ledger"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("## 台账条目") and all("[%s]" % eid in out for eid in ids)
    assert "app-2 连接数 = 102" in out and "健康检查 3 条（--source health）" in out
    last = ids[-1]
    assert cli.main(["detail", "--session", first, "--ledger", path, "--section", "ledger", "--ids", last]) == 0
    picked = capsys.readouterr().out
    assert "[%s]" % last in picked and "app-2 连接数 = 102" in picked and "[%s]" % ids[0] not in picked
    assert pathlib.Path(path).stat().st_mtime_ns == before, "只读"
    assert cli.main(["detail", "--session", second, "--ledger", path, "--section", "ledger"]) == 2
    denied = capsys.readouterr()
    assert not denied.out and "会话" in denied.err
    assert cli.main(["detail", "--session", first, "--ledger", str(tmp_path / "other.json"), "--section", "ledger"]) == 2
    assert not capsys.readouterr().out
    assert cli.main(["detail", "--session", first, "--ledger", path, "--section", "ledger", "--page", "9"]) == 2
    assert "页码" in capsys.readouterr().err


def test_evidence_section_is_unchanged(tmp_path, monkeypatch, capsys):
    cli, path, first, _ = _setup(tmp_path, monkeypatch, capsys)
    assert cli.main(["detail", "--session", first, "--ledger", path]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == ["evidence"] and "app-2" not in json.dumps(shown, ensure_ascii=False)


def test_output_is_capped_at_whole_lines():
    text = "".join("- [E%d] %s\n" % (i, "读数" * 60) for i in range(1, 200))
    out = tdetail.capped(text, 2000)
    assert len(out.encode("utf-8")) <= 2000 + 200
    assert out.rstrip().endswith("缩小 --ids 范围或翻页再看）") and "后面" in out
    assert all(line.startswith("- [E") for line in out.splitlines()[:-1])
    assert tdetail.capped("短\n", 2000) == "短\n"


def test_inspect_entry_answers_the_ledger_section_itself():
    assert ledger_view.wanted("ledger") and ledger_view.wanted("evidence") and ledger_view.wanted("")
    assert not ledger_view.wanted("action_candidates")
