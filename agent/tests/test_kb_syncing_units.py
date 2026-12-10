"""知识库同步中(v1.6.1,「知识库不挡启动」):诊断环境的启动器不再等知识库拉完,首轮交给后台同步。

钉住:首轮还没拉完时(状态文件 kb.initial 为真),知识库技能 ——
- 不报「知识库未接入 / 目录不存在」、不悄悄给空结果,而是如实说「知识库同步中」,按已经到的部分作答;
- 检索(query / search)、读取(show 等)、诊断报告里的知识库小节、kb.py health / sync-check、大盘都说同一件事;
- 拉完了(initial 变 false)、导入环境、没有状态文件(K8s、只装技能包)时一个字都不多;
- 给人看的文字里不出现内部端口、接口路径与系统目录。
"""
import importlib.util
import json
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import kbsection  # noqa: E402
from common.kb import query as kbquery  # noqa: E402
from common.kb import render  # noqa: E402
from common.kb import synccheck  # noqa: E402
from common.kb import syncstatus as ss  # noqa: E402

NOW = time.time()
FORBIDDEN = ("4095", "4096", "8090", "/v1/", "/var/lib", "/run/", "http://", "gsdb-")

_spec = importlib.util.spec_from_file_location(
    "gaussdb_kb_kb_syncing", _ROOT / "skills" / "gaussdb-kb" / "scripts" / "kb.py")
kbq = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kbq)


def _st(kind="runtime", updated=NOW - 3, **kb):
    return {"v": 1, "kind": kind, "updated_at": updated, "lease": "held", "writeback": {}, "kb": kb}


def _syncing(**kb):
    return _st(**dict({"op": "pull", "initial": True, "initial_since": NOW - 20}, **kb))


def _clean(text):
    for bad in FORBIDDEN:
        assert bad not in text, "给人看的文字里出现了内部的东西:%s\n%s" % (bad, text)
    return text


@pytest.fixture()
def status_file(tmp_path, monkeypatch):
    """写一份状态文件并让 GSDB_KB_SYNC_STATUS 指过去;返回写入函数。"""
    path = tmp_path / "kb-sync.json"
    monkeypatch.setenv(ss.ENV, str(path))

    def put(st):
        path.write_text(json.dumps(st), encoding="utf-8")
    return put


# ---------------------------------------------------------------- 状态文件 → 一句话

def test_syncing_note_only_while_the_first_round_of_the_diagnosis_side_is_running(monkeypatch):
    note = ss.syncing_note(_syncing(), now=NOW)
    assert note.startswith("知识库同步中") and "首轮还没完成" in note and "已经同步到的部分" in note
    assert "如实告诉用户「知识库同步中」" in _clean(note)
    assert ss.syncing_note(_syncing(initial=False, result="pulled", ok=True), now=NOW) == "", "拉完了不再说"
    assert ss.syncing_note(_st("kb-import", op="publish", initial=True), now=NOW) == "", "导入环境启动时就拉齐了"
    assert ss.syncing_note(None) == "" and ss.syncing_note(_st()) == ""
    monkeypatch.delenv(ss.ENV, raising=False)
    assert ss.syncing_note() == "", "没有状态文件(K8s、只装技能包):一个字都不多"


def test_syncing_note_says_why_when_the_first_round_failed_or_the_sync_process_is_gone():
    failed = ss.syncing_note(_syncing(result="failed", ok=False, error="连不上状态服务", fails=2), now=NOW)
    assert "最近一次没同步上(连不上状态服务),每分钟自动重试" in _clean(failed)
    dead = ss.syncing_note(_syncing(updated=NOW - 900), now=NOW)
    assert "后台同步已 15 分钟 没有动静,请联系平台" in _clean(dead)


def test_health_and_dashboard_say_syncing_instead_of_a_stuck_warning():
    lines = ss.health_lines(_syncing(), now=NOW)
    assert lines[0].startswith("知识库同步  : 同步中 —— 沙箱刚启动") and "⚠" not in lines[0]
    _clean("\n".join(lines))
    d = ss.dashboard(_syncing(), now=NOW)
    assert d["ok"] is True and d["hint"].startswith("知识库同步中")
    assert ss.dashboard(_syncing(updated=NOW - 900), now=NOW)["ok"] is False, "后台同步停了照样报"


def test_sync_check_names_the_unfinished_first_round(status_file, tmp_path):
    (tmp_path / "kb").mkdir()
    st = _syncing()
    code, lines = synccheck.run(tmp_path / "kb", readonly=True, st=st, mode="fuyao", now=NOW)
    text = "\n".join(lines)
    assert code == 2 and "问题出在:拉取(共享知识库 → 本环境)" in text and "首轮同步还没完成" in text


# ---------------------------------------------------------------- 检索与渲染

def test_the_status_line_says_syncing_and_never_not_attached():
    up = kbquery.KbStatus(attached=True, counts={"docs.rule": 2, "docs.case": 1}, mode="文件", sync="知识库同步中:X")
    assert render.status_line(up).splitlines() == [render.status_line(kbquery.KbStatus(
        attached=True, counts={"docs.rule": 2, "docs.case": 1}, mode="文件")), "> ⚠ 知识库同步中:X"]
    down = render.status_line(kbquery.KbStatus(attached=False, reason="知识库是空的", sync="知识库同步中:X"))
    assert down == "> 知识库同步中:X(目前还没有可检索的内容:知识库是空的)" and render.NOT_ATTACHED not in down
    assert render.status_line(kbquery.KbStatus(attached=False, reason="r")) == "> 知识库未接入(r)", "不在同步中照旧"


def test_a_query_while_syncing_carries_the_note_and_the_report_keeps_the_section(status_file, tmp_path):
    kb = tmp_path / "kb"
    kb.mkdir()
    status_file(_syncing())
    result = kbquery.from_text("锁等待", kb_dir=kb)
    assert not result.status.attached and result.status.sync.startswith("知识库同步中")
    text, d = render.render_section(result), kbquery.result_to_dict(result)
    assert "知识库同步中" in text and render.NOT_ATTACHED not in text
    assert kbsection.report_text(text, d) == text, "诊断报告里不悄悄省掉:写明知识库同步中"
    status_file(_syncing(initial=False, result="pulled", ok=True))
    later = kbquery.from_text("锁等待", kb_dir=kb)
    assert later.status.sync == "" and kbsection.report_text(render.render_section(later),
                                                              kbquery.result_to_dict(later)) == ""


# ---------------------------------------------------------------- kb.py 命令

def test_kb_query_while_syncing_is_not_an_error(status_file, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)
    kb = tmp_path / "kb"
    kb.mkdir()
    status_file(_syncing())
    assert kbq.main(["query", "--kb", str(kb), "--q", "锁等待"]) == 0
    assert "知识库同步中" in capsys.readouterr().out
    status_file(_syncing(initial=False, result="pulled", ok=True))
    assert kbq.main(["query", "--kb", str(kb), "--q", "锁等待"]) == 2, "拉完了还是空库:照旧算未接入"


def test_kb_search_while_syncing_says_so_before_any_hit_and_on_a_miss(status_file, tmp_path, capsys):
    status_file(_syncing())
    assert kbq.main(["search", "锁", "--kb", str(tmp_path / "not-yet")]) == 0, "目录还没到:不报错"
    out = capsys.readouterr().out
    assert out.startswith("知识库同步中") and "目前还没有任何内容同步到" in out
    kb = tmp_path / "kb"
    (kb / "rules").mkdir(parents=True)
    (kb / "rules" / "r1.yaml").write_text("id: R1\ntitle: 锁等待处理\n", encoding="utf-8")
    assert kbq.main(["search", "锁等待", "--kb", str(kb)]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("知识库同步中") and "r1.yaml" in out, "按已经到的部分作答,先说同步中"
    assert kbq.main(["search", "不存在的关键词", "--kb", str(kb)]) == 0
    assert "相关内容可能还没同步到" in capsys.readouterr().out


def test_kb_show_while_syncing_explains_a_missing_entry(status_file, tmp_path, capsys):
    kb = tmp_path / "kb"
    kb.mkdir()
    status_file(_syncing())
    assert kbq.main(["show", "C-NOPE", "--kb", str(kb)]) == 1
    got = capsys.readouterr()
    assert got.out.startswith("知识库同步中") and "可能还没同步到" in got.err
    status_file(_syncing(initial=False))
    assert kbq.main(["show", "C-NOPE", "--kb", str(kb)]) == 1
    got = capsys.readouterr()
    assert "同步中" not in got.out + got.err, "拉完了照旧只报找不到"
