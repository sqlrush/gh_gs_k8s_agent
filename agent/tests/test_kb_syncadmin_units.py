"""导入环境里模型自己查、自己修(common.kb.syncadmin / redact,1.5.7)。

钉住:令牌、口令、认证头、密钥一律打码,内部地址、端口、目录照常显示(导入环境给管理员看);
kb.py sync-log / sync-restart / sync-now 经 sudo 调 root 的管理程序、结果说人话;管理程序不在(诊断环境、K8s)时
说清只在导入沙箱有;sync-check 在导入环境多一段详情,同步服务停了就让模型自己 sync-restart;
sync-restore 只从冲突备份里换回(不出这个目录、不跟随链接),现版本另存。
"""
import json
import pathlib
import subprocess
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.kb import redact as rd  # noqa: E402
from common.kb import syncadmin as sa  # noqa: E402
from common.kb import synccheck as sc  # noqa: E402

NOW = time.time()
TOKEN = "st1.eyJrIjoia2ItaW1wb3J0IiwicyI6InNieC0xIn0." + "ab12" * 16


@pytest.mark.parametrize("raw, gone", [
    ("Authorization: Bearer abcdef123456", "abcdef123456"), ("令牌 " + TOKEN, TOKEN),
    ("GSDB_CONTROL_KEY=supersecretvalue1", "supersecretvalue1"), ("MODEL_API_KEY=sk-12345678", "sk-12345678"),
    ('{"token": "abc", "x": 1}', '"abc"'), ("http://u:pw@host/x", ":pw@"), ("口令:abc123", "abc123"),
    ('OPENCODE_SERVER_PASSWORD="p a s s"', "p a s s"), ("--password hunter2", "hunter2"),
    ("-----BEGIN EC PRIVATE KEY-----\nMHcCAQ\n-----END EC PRIVATE KEY-----", "MHcCAQ"),
    ("X-Api-Key: " + "f" * 48, "f" * 48),
])
def test_secrets_are_masked(raw, gone):
    assert gone not in rd.redact(raw)


@pytest.mark.parametrize("keep", ["连不上状态服务(10.0.0.8:8090):refused", "/var/lib/gsdb/kb-state.json",
                                  "/data/kb/inbox/sync-conflicts/20261202-153000-v5/cases/S2-20250908-DEMOA-x.md",
                                  "kb-import-u2001.gaussdb-agent.svc:4095", "知识库已发布 v10(写入 13、删除 0)",
                                  "gsdb-statesync.service: Scheduled restart job, restart counter is at 3."])
def test_internal_addresses_and_paths_stay_readable(keep):
    assert rd.redact(keep) == keep


# ---------------------------------------------------------------- 调 root 的管理程序

def _runner(stdout="", rc=0, stderr="", calls=None):
    def run(argv, timeout):
        if calls is not None:
            calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, stdout, stderr)
    return run


def test_without_the_admin_program_it_says_where_it_works(monkeypatch, tmp_path):
    monkeypatch.setattr(sa, "ADMIN", str(tmp_path / "missing"))
    for fn in (sa.log_cmd, sa.restart_cmd, sa.sync_cmd):
        code, lines = fn()
        assert code == 2 and "只在鲲鹏沙箱的知识库导入环境" in lines[0]


def test_calls_go_through_sudo_non_interactively_with_one_fixed_verb(monkeypatch, tmp_path):
    prog = tmp_path / "gsdb-kb-admin"
    prog.write_text("")
    monkeypatch.setattr(sa, "ADMIN", str(prog))
    calls = []
    code, lines = sa.log_cmd(_runner(json.dumps({"unit": "gsdb-statesync", "lines": ["a", "token=" + TOKEN]}), calls=calls))
    assert calls == [["sudo", "-n", str(prog), "log"]]
    assert code == 0 and TOKEN not in "\n".join(lines) and "a" in lines
    code, lines = sa.restart_cmd(_runner("", rc=1, stderr="sudo: a password is required"))
    assert code == 2 and "没有执行" in lines[0] and "a password is required" in lines[0] and "sudo 规则" in lines[0]
    code, lines = sa.restart_cmd(_runner("not json", rc=0))
    assert code == 2 and "看不懂" in lines[0]


def test_sync_now_in_the_import_sandbox_reports_what_happened(monkeypatch, tmp_path):
    prog = tmp_path / "gsdb-kb-admin"
    prog.write_text("")
    monkeypatch.setattr(sa, "ADMIN", str(prog))
    out = {"ok": True, "version": 10, "published": 13, "removed": 0, "merged": 1, "conflicts": ["cases/c1.md"],
           "conflict_dir": "inbox/sync-conflicts/x", "reindex_since": NOW}
    code, lines = sa.sync_cmd(_runner(json.dumps(out)))
    text = "\n".join(lines)
    assert code == 0 and "已发布 v10" in text and "先合并" in text and "sync-restore" in text and "kb.py index" in text
    code, lines = sa.sync_cmd(_runner(json.dumps({"ok": False, "error": "StateError: 连不上状态服务(10.0.0.8:8090)"}), rc=1))
    assert code == 2 and "10.0.0.8:8090" in lines[0] and "kb.py sync-log" in lines[1]


def _st(**kb):
    return {"v": 1, "kind": "kb-import", "updated_at": NOW - 3, "lease": "held", "writeback": {}, "history": [], "kb": kb}


def _kb(tmp_path):
    kb = tmp_path / "kb"
    (kb / "cases").mkdir(parents=True)
    return kb


def test_sync_check_in_the_import_sandbox_adds_details_and_lets_the_model_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(sa, "available", lambda: True)
    down = {"unit": {"name": "gsdb-statesync", "active": "failed", "sub": "failed", "restarts": "5", "since": ""},
            "state_service": "http://10.0.0.8:8090", "sandbox": "sbx-1", "user": "u2001",
            "sync_record": "/var/lib/gsdb/kb-state.json", "version": 3, "pending": 2, "pending_files": ["cases/a.md"],
            "kb_lock_age_s": None, "publishing_now": False, "log": ["Main process exited", "token=" + TOKEN]}
    monkeypatch.setattr(sa, "call", lambda verb, runner=None: (down, ""))
    code, lines = sc.run(_kb(tmp_path), readonly=False, now=NOW, st=_st(result="published", ok=True, version=3),
                         mode="fuyao")
    text = "\n".join(lines)
    assert code == 2 and "同步服务详情" in text and "http://10.0.0.8:8090" in text and "/var/lib/gsdb/kb-state.json" in text
    assert TOKEN not in text and "Main process exited" in text
    concl = text[text.index("== 结论"):]
    assert "问题出在:后台同步服务" in concl and "怎么修  :执行 kb.py sync-restart 重启它" in concl, "模型自己就能修"


def test_a_stale_status_with_the_admin_program_is_fixed_by_the_model(monkeypatch, tmp_path):
    monkeypatch.setattr(sa, "available", lambda: True)
    up = {"unit": {"name": "gsdb-statesync", "active": "active", "sub": "running", "restarts": "0"}, "log": []}
    monkeypatch.setattr(sa, "call", lambda verb, runner=None: (up, ""))
    st = dict(_st(result="published", ok=True, version=3), updated_at=NOW - 3600)
    code, lines = sc.run(_kb(tmp_path), readonly=False, now=NOW, st=st, mode="fuyao")
    concl = "\n".join(lines)[("\n".join(lines)).index("== 结论"):]
    assert code == 2 and "kb.py sync-restart" in concl


def test_failures_in_the_import_sandbox_point_at_the_log_and_sync_now(monkeypatch, tmp_path):
    monkeypatch.setattr(sa, "available", lambda: True)
    up = {"unit": {"name": "gsdb-statesync", "active": "active", "sub": "running", "restarts": "0"}, "log": []}
    monkeypatch.setattr(sa, "call", lambda verb, runner=None: (up, ""))
    st = _st(result="failed", ok=False, error="连不上状态服务", fails=3, since=NOW - 200, version=3)
    concl = "\n".join(sc.run(_kb(tmp_path), readonly=False, now=NOW, st=st, mode="fuyao")[1])
    assert "kb.py sync-log" in concl and "kb.py sync-now" in concl


# ---------------------------------------------------------------- sync-restore

def _conflict(kb):
    batch = kb / "inbox" / "sync-conflicts" / "20261202-153000-v5"
    (batch / "cases").mkdir(parents=True)
    (batch / "cases" / "c1.md").write_text("另一位改的", encoding="utf-8")
    (batch / "rules").mkdir()
    (batch / "rules" / "r.yaml").write_text("- id: R1\n", encoding="utf-8")
    (kb / "cases" / "c1.md").write_text("本环境的", encoding="utf-8")
    return batch


def test_restore_one_file_keeps_the_replaced_version(tmp_path):
    kb = _kb(tmp_path)
    batch = _conflict(kb)
    code, lines = sa.restore(kb, "inbox/sync-conflicts/20261202-153000-v5/cases/c1.md", now=NOW)
    assert code == 0 and (kb / "cases" / "c1.md").read_text(encoding="utf-8") == "另一位改的"
    kept = list((kb / "inbox" / "sync-conflicts").glob("*-restore-replaced/cases/c1.md"))
    assert kept and kept[0].read_text(encoding="utf-8") == "本环境的" and not (kb / "rules" / "r.yaml").exists()
    assert "kb.py sync-now" in lines[-1] and batch.exists()


def test_restore_a_whole_batch(tmp_path):
    kb = _kb(tmp_path)
    _conflict(kb)
    code, _lines = sa.restore(kb, "20261202-153000-v5", now=NOW)
    assert code == 0 and (kb / "rules" / "r.yaml").exists() and (kb / "cases" / "c1.md").read_text(encoding="utf-8") == "另一位改的"


@pytest.mark.parametrize("target", ["/etc/passwd", "inbox/sync-conflicts/../../cases", "inbox/sync-conflicts", "nope"])
def test_restore_refuses_anything_outside_a_conflict_batch(tmp_path, target):
    kb = _kb(tmp_path)
    _conflict(kb)
    code, _lines = sa.restore(kb, target, now=NOW)
    assert code == 2 and (kb / "cases" / "c1.md").read_text(encoding="utf-8") == "本环境的"


def test_restore_does_not_follow_links(tmp_path):
    kb = _kb(tmp_path)
    batch = _conflict(kb)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.md").write_text("x", encoding="utf-8")
    (batch / "link").symlink_to(outside)
    code, _l = sa.restore(kb, "inbox/sync-conflicts/20261202-153000-v5/link", now=NOW)
    assert code == 2 and not (kb / "link").exists()
    (kb / "cases" / "c1.md").unlink()
    (kb / "cases" / "c1.md").symlink_to(outside / "evil.md")
    code, lines = sa.restore(kb, "inbox/sync-conflicts/20261202-153000-v5/cases/c1.md", now=NOW)
    assert code == 2 and "链接" in lines[0] and (outside / "evil.md").read_text(encoding="utf-8") == "x"


def test_kb_py_wires_the_new_commands(tmp_path, capsys, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("kbq_for_syncadmin", _ROOT / "skills" / "gaussdb-kb" / "scripts" / "kb.py")
    kbq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kbq)
    monkeypatch.setattr(sa, "ADMIN", str(tmp_path / "missing"))
    assert kbq.main(["sync-log"]) == 2 and "只在鲲鹏沙箱" in capsys.readouterr().out
    assert kbq.main(["sync-restart"]) == 2
    kb = _kb(tmp_path)
    _conflict(kb)
    assert kbq.main(["sync-restore", "20261202-153000-v5", "--kb", str(kb)]) == 0
    assert (kb / "rules" / "r.yaml").exists()


# ---------------------------------------------------------------- v1.5.9:sync-now 说清合并进来的是谁发布的;等得够久

@pytest.mark.parametrize("out, want", [
    ({"ok": True, "version": 10, "published": 1, "removed": 0, "merged": 1,
      "merged_from": {"base": 8, "to": 9, "users": ["u0099"], "complete": True}},
     "已发布 v10(写入 1、删除 0);本环境上次发布其实已经成功(v9),只是没收到回执"),
    ({"ok": True, "skipped": "unchanged", "merged": 1, "refresh": {"skipped": "current"},
      "merged_from": {"base": 8, "to": 9, "users": ["u0099"], "complete": True}},
     "本地没有别的改动要发布;本环境上次发布其实已经成功(v9),只是没收到回执"),
    ({"ok": True, "version": 10, "published": 1, "removed": 0, "merged": 1,
      "merged_from": {"base": 8, "to": 9, "users": ["u0002"], "complete": True}},
     "先合并了别的管理员 u0002 发布的新内容(到 v9)"),
    ({"ok": False, "stale": True, "server_version": 12, "merged_from": {"base": 8, "to": 12, "users": ["u0002"], "complete": True}},
     "还是晚一步:别的管理员 u0002 正连着发布(服务端已到 v12)"),
    ({"ok": True, "skipped": "unchanged", "refresh": {"version": 9, "fetched": 2,
                                                     "merged_from": {"base": 8, "to": 9, "users": ["u0002"], "complete": True}}},
     "本地没有要发布的改动;取到别的管理员 u0002 发布的 v9(新取 2 个文件)"),
])
def test_sync_now_names_who_published_what_was_merged(monkeypatch, tmp_path, out, want):
    prog = tmp_path / "gsdb-kb-admin"
    prog.write_text("")
    monkeypatch.setattr(sa, "ADMIN", str(prog))
    monkeypatch.setenv("GSDB_USER_ID", "u0099")
    _code, lines = sa.sync_cmd(_runner(json.dumps(out)))
    text = "\n".join(lines)
    assert want in text and "别人" not in text, text


def test_sync_now_waits_longer_than_the_slowest_publish():
    """root 侧先等本机另一个发布进程(至多 60 秒),发布等回包至多 kbsync.PUBLISH_TIMEOUT_MAX_S:sudo 子进程不能先被杀掉。"""
    import importlib.util
    docker = _ROOT.parent / "docker"
    sys.path.insert(0, str(docker))
    try:
        spec = importlib.util.spec_from_file_location("kbsync_for_timeout", docker / "kbsync.py")
        kbsync = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(kbsync)
        kbadmin_src = (docker / "kbadmin.py").read_text(encoding="utf-8")
    finally:
        sys.path.remove(str(docker))
    wait = int(kbadmin_src.split("SYNC_WAIT_S = ", 1)[1].split()[0])
    assert sa.TIMEOUT_S["sync"] >= wait + kbsync.PUBLISH_TIMEOUT_MAX_S + 60
