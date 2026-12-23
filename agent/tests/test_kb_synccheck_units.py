"""kb.py sync-check / sync-now(common.kb.synccheck,1.5.7):「导入成功了,大盘 / 诊断环境里却看不到」一条命令查到底。

每种情形都核对结论:问题出在哪一步、原因、能不能自己恢复、怎么修 ——
K8s 部署(没有同步环节,只看大盘规则:解析失败的案例、已废止条款、没确认的关系边不上大盘);
鲲鹏沙箱:两位管理员交替发布被拒、回执丢了(连不上状态服务)、同步进程停了、诊断侧落后、一切正常。
输出里不出现内部端口、接口路径、令牌与系统目录。真跑后台同步的端到端版本在 docker/tests/test_kbsync_units.py。
"""
import json
import os
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.kb import synccheck as sc  # noqa: E402

NOW = time.time()
FORBIDDEN = ("4095", "4096", "8090", "/v1/", "/var/lib", "/run/", "http://", "Bearer", "statesync", "gsdb-")
CID = "S2-20250908-DEMOA-灌数未ANALYZE"


def _kb(tmp_path, bad_case=True):
    kb = tmp_path / "kb"
    (kb / "cases").mkdir(parents=True)
    (kb / "cases" / (CID + ".md")).write_text(f"""---
id: {CID}
title: 灌数未 ANALYZE 计划跳变
system: DEMOA
occurred_at: '2025-09-08'
conclusion: 已确认
source: 工单导出.csv#row=3
severity: S2
primary_factor: 统计信息失真
---
## 现场
CPU 打满
## 判断
没 ANALYZE
## 处置
补 ANALYZE
## 复发标志
灌数后 CPU 高
""", encoding="utf-8")
    if bad_case:
        (kb / "cases" / "坏案例.md").write_text("没有 frontmatter 的案例\n", encoding="utf-8")
    (kb / "rules").mkdir()
    (kb / "rules" / "ops.yaml").write_text("""- id: GS-OPS-001
  severity: error
  rule: 批量灌数之后必须显式 ANALYZE
  source: 运维规范 §5.3
- id: GS-OPS-009
  severity: warn
  status: deprecated
  rule: 已废止的条款
""", encoding="utf-8")
    (kb / "graph").mkdir()
    (kb / "graph" / "t.yaml").write_text(f"""- src: {{kind: case, name: x, canonical: 'case:{CID}'}}
  rel: exhibits
  dst: {{kind: symptom, name: CPU_HEAVY}}
  confidence: 0.6
  status: candidate
  source: cases/{CID}.md#现场
  case: {CID}
""", encoding="utf-8")
    return kb


def _clean(lines):
    text = "\n".join(lines)
    for bad in FORBIDDEN:
        assert bad not in text, "输出里有内部的东西:%s\n%s" % (bad, text)
    return text


def _concl(lines):
    return "\n".join(lines[lines.index("== 结论"):])


def _st(kind, updated=None, history=None, **kb):
    return {"v": 1, "kind": kind, "updated_at": NOW - 3 if updated is None else updated, "lease": "held",
            "writeback": {}, "history": history or [], "kb": kb}


def _srv(version, *recent, published_at=None, counts=None):
    return {"version": version, "published_at": published_at or NOW - 600, "counts": counts or {"cases": 1},
            "recent": [{"v": v, "user": u, "at": NOW - 900 + v} for u, v in recent]}


# ---------------------------------------------------------------- K8s:没有同步环节,只核对大盘规则

def test_k8s_lists_what_the_dashboard_leaves_out_and_why(tmp_path, monkeypatch):
    monkeypatch.delenv("GSDB_KB_SYNC_STATUS", raising=False)
    kb = _kb(tmp_path)
    code, lines = sc.run(kb, readonly=False, now=NOW)
    text = _clean(lines)
    assert code == 2
    assert "案例      : 上大盘 1 个(cases/ 下 2 个文件,1 个解析失败)" in text
    assert "条款      : 现行 1 条" in text
    assert "坏案例.md" in text and "解析失败的案例不上大盘" in text
    assert "GS-OPS-009" in text and "已废止" in text and "关系边 1 条还没确认" in text
    concl = _concl(lines)
    assert "没有同步环节" in concl and "大盘少的" in concl and "kb.py index" in concl


def test_k8s_with_nothing_left_out_says_the_dashboard_should_match(tmp_path, monkeypatch):
    monkeypatch.delenv("GSDB_KB_SYNC_STATUS", raising=False)
    kb = _kb(tmp_path, bad_case=False)
    (kb / "rules" / "ops.yaml").write_text("- id: GS-OPS-001\n  severity: error\n  rule: x\n  source: y\n", encoding="utf-8")
    (kb / "graph" / "t.yaml").unlink()
    code, lines = sc.run(kb, readonly=True, now=NOW)
    assert code == 0 and "刷新页面即可" in _concl(lines) and "诊断环境" in lines[0]


# ---------------------------------------------------------------- 鲲鹏沙箱:每种情形的结论

def test_two_admins_alternating_publish_is_explained_with_who_and_which_version(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    st = _st("kb-import", result="stale", ok=False, version=3, pending=13, at=NOW - 20,
             pending_files=["cases/C-%04d.md" % i for i in range(2, 11)] + ["rules/sec.yaml"],
             server=_srv(9, ("u0002", 1), ("u0002", 2), ("u0002", 3), ("u0099", 4), ("u0099", 9)),
             history=[{"at": NOW - 80, "op": "publish", "result": "stale", "version": 3, "server_version": 9}])
    os.environ["GSDB_USER_ID"] = "u0002"
    try:
        code, lines = sc.run(kb, readonly=False, now=NOW, st=st, mode="fuyao")
    finally:
        del os.environ["GSDB_USER_ID"]
    text = _clean(lines)
    assert code == 2
    assert "已发布    : v9" in text and "u0099 → v9" in text and "手上是 v3,比已发布的落后 6 个版本" in text
    assert "13 个文件的改动还没发布出去" in text and "rules/sec.yaml" in text
    concl = _concl(lines)
    assert "问题出在:发布(导入环境 → 共享知识库)" in concl and "u0099" in concl and "v9" in concl
    assert "自动再合并" in concl and "kb.py sync-now" in concl
    assert "别的管理员也在发布:u0099 发布到 v9" in text


def test_a_lost_receipt_shows_as_a_retrying_connection_failure(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    st = _st("kb-import", result="failed", ok=False, error="连不上状态服务", fails=1, since=NOW - 50, version=1,
             pending=2, pending_files=["cases/a.md", "cases/b.md"], at=NOW - 50, server=_srv(1))
    code, lines = sc.run(kb, readonly=False, now=NOW, st=st, mode="fuyao")
    concl = _concl(lines)
    assert code == 2 and "连不上状态服务" in concl and "每分钟自动重试" in concl and "10 分钟" in _clean(lines)


def test_a_stopped_sync_process_is_the_answer_and_says_not_to_delete_the_sandbox(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    st = _st("kb-import", updated=NOW - 3600, result="published", ok=True, version=3, pending=0, server=_srv(3))
    code, lines = sc.run(kb, readonly=False, now=NOW, st=st, mode="fuyao")
    concl = _concl(lines)
    text = _clean(lines)
    assert code == 2 and "已 1 小时 0 分钟没有动静" in text
    assert "问题出在:后台同步服务" in concl and "不会自己恢复" in concl and "不要删除或重建这台沙箱" in concl


def test_the_diagnosis_side_lagging_behind_points_at_the_pull(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    st = _st("runtime", result="failed", ok=False, error="从状态服务取文件时中断", fails=25, since=NOW - 1500,
             version=1, last_ok_at=NOW - 1500, server=_srv(4))
    code, lines = sc.run(kb, readonly=True, now=NOW, st=st, mode="fuyao")
    text = _clean(lines)
    assert code == 2 and "落后已发布 3 个版本" in text
    concl = _concl(lines)
    assert "问题出在:拉取(共享知识库 → 本环境)" in concl and "最近 25 次都失败" in concl


def test_all_good_on_the_import_side_sends_you_to_the_diagnosis_side(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    (kb / "graph" / "t.yaml").unlink()
    (kb / "rules" / "ops.yaml").write_text("- id: GS-OPS-001\n  severity: error\n  rule: x\n  source: y\n", encoding="utf-8")
    st = _st("kb-import", result="published", ok=True, version=10, pending=0, pending_files=[], server=_srv(10))
    code, lines = sc.run(kb, readonly=False, now=NOW, st=st, mode="fuyao")
    concl = _concl(lines)
    assert code == 0 and "导入环境这一侧没有问题" in concl and "在诊断环境执行 kb.py sync-check" in concl


def test_all_good_on_the_diagnosis_side_names_the_last_publish_time(tmp_path):
    kb = _kb(tmp_path, bad_case=False)
    (kb / "graph" / "t.yaml").unlink()
    (kb / "rules" / "ops.yaml").write_text("- id: GS-OPS-001\n  severity: error\n  rule: x\n  source: y\n", encoding="utf-8")
    st = _st("runtime", result="pulled", ok=True, version=9, last_ok_at=NOW - 20, at=NOW - 20,
             server=_srv(9, published_at=NOW - 7200))
    code, lines = sc.run(kb, readonly=True, now=NOW, st=st, mode="fuyao")
    concl = _concl(lines)
    assert code == 0 and "已同步到已发布的最新版 v9" in concl and "请知识库管理员在导入环境执行 kb.py sync-check" in concl


def test_no_status_yet(tmp_path):
    code, lines = sc.run(_kb(tmp_path, bad_case=False), readonly=False, now=NOW, st=None, mode="fuyao")
    assert code == 2 and "还没有同步状态" in _concl(lines)


# ---------------------------------------------------------------- sync-now

def test_sync_now_in_k8s_says_there_is_nothing_to_sync(monkeypatch):
    monkeypatch.delenv(sc.REQUEST_ENV, raising=False)
    monkeypatch.delenv("GSDB_KB_SYNC_STATUS", raising=False)
    code, lines = sc.sync_now()
    assert code == 0 and "没有同步环节" in lines[0]


def test_sync_now_leaves_a_request_and_reports_what_the_sync_process_did(tmp_path, monkeypatch):
    req, status = tmp_path / ".kb-sync-now", tmp_path / "kb-sync.json"
    monkeypatch.setenv(sc.REQUEST_ENV, str(req))
    monkeypatch.setenv("GSDB_KB_SYNC_STATUS", str(status))
    clock = {"t": NOW}

    def sleep(s):
        clock["t"] += s
        if req.exists():                                    # 后台同步受理:删掉请求,马上发布一轮
            req.unlink()
            served = clock["t"]
            status.write_text(json.dumps(_st("kb-import", updated=served, result="published", ok=True, version=10,
                                             pending=0, at=served + 0.5, served_at=served)), encoding="utf-8")
    code, lines = sc.sync_now(clock=lambda: clock["t"], sleep=sleep)
    assert code == 0 and "已发布 v10" in lines[0] and "本地的改动都已发布" in lines[1]


def test_sync_now_gives_up_when_nobody_picks_the_request_up(tmp_path, monkeypatch):
    monkeypatch.setenv(sc.REQUEST_ENV, str(tmp_path / ".kb-sync-now"))
    monkeypatch.setenv("GSDB_KB_SYNC_STATUS", str(tmp_path / "kb-sync.json"))
    clock = {"t": NOW}
    code, lines = sc.sync_now(timeout_s=10, clock=lambda: clock["t"], sleep=lambda s: clock.update(t=clock["t"] + s))
    assert code == 2 and "同步进程可能停了" in lines[0] and (tmp_path / ".kb-sync-now").exists()


def test_sync_check_is_wired_into_kb_py(tmp_path, capsys, monkeypatch):
    import importlib.util
    monkeypatch.delenv("GSDB_KB_SYNC_STATUS", raising=False)
    spec = importlib.util.spec_from_file_location(
        "kbq_for_synccheck", _ROOT / "skills" / "gaussdb-kb" / "scripts" / "kb.py")
    kbq = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kbq)
    kb = _kb(tmp_path)
    rc = kbq.main(["sync-check", "--kb", str(kb)])
    out = capsys.readouterr().out
    assert rc == 2 and "== 结论" in out and "坏案例.md" in out
    assert kbq.main(["sync-now"]) == 0 and "没有同步环节" in capsys.readouterr().out


@pytest.mark.parametrize("kind", ["kb-import", "runtime"])
def test_no_internal_details_in_any_situation(tmp_path, kind):
    kb = _kb(tmp_path)
    for result in ("published", "merged", "unchanged", "refreshed", "locked", "busy", "stale", "pulled", "failed"):
        for updated in (NOW - 3, NOW - 4000):
            st = _st(kind, updated=updated, result=result, ok=result not in ("stale", "failed"), version=3, pending=4,
                     pending_files=["cases/a.md"], error="状态服务返回 502", fails=3, since=NOW - 900,
                     last_ok_at=NOW - 900, skipped_names=1, file_errors=2, server=_srv(5, ("u0099", 5)),
                     history=[{"at": NOW - 60, "op": "publish", "result": result, "version": 3, "error": "x",
                               "server_version": 5}])
            _clean(sc.run(kb, readonly=kind == "runtime", now=NOW, st=st, mode="fuyao")[1])


# ---------------------------------------------------------------- v1.5.9:连续被拒说清要动手;回执丢了不怪别人

SELF = {"base": 8, "to": 9, "users": ["u0099"], "complete": True, "origin": "self"}


def _stale(fails, since, mf=None):
    who = ((mf or {}).get("users") or ["u0002"])[0]           # 服务端发布记录与 merged_from 一致
    return _st("kb-import", result="stale", ok=False, version=3, pending=4, at=NOW - 20, fails=fails, since=since,
               server=_srv(9, (who, 9)), pending_files=["cases/a.md"],
               merged_from=mf or {"base": 3, "to": 9, "users": ["u0002"], "complete": True, "origin": "others"})


def _run(tmp_path, st, monkeypatch, admin=None):
    from common.kb import syncadmin as sa
    monkeypatch.setenv("GSDB_USER_ID", "u0099")
    monkeypatch.setattr(sa, "available", lambda: admin is not None)
    monkeypatch.setattr(sa, "call", lambda verb, runner=None: (admin, ""))
    d = tmp_path / ("run%d" % len(list(tmp_path.iterdir())))      # 每次一个新目录(同一个用例里跑几遍)
    d.mkdir()
    code, lines = sc.run(_kb(d, bad_case=False), readonly=False, now=NOW, st=st, mode="fuyao")
    text = _clean(lines) if admin is None else "\n".join(lines)     # 管理程序详情只给管理员,允许出现服务名
    return code, text, _concl(lines)


def test_the_first_rejected_rounds_still_retry_by_themselves(tmp_path, monkeypatch):
    _c, _t, concl = _run(tmp_path, _stale(2, NOW - 120), monkeypatch)
    assert "别的管理员 u0002 已经发布到 v9" in concl and "第 2 轮" in concl and "不用动手" in concl


@pytest.mark.parametrize("fails, since", [(5, NOW - 300), (2, NOW - 11 * 60)],
                         ids=["many-rounds", "ten-minutes"])   # 参数含当前时刻,不定名则并行跑时各进程用例名不同
def test_rejected_for_many_rounds_or_ten_minutes_says_how_to_fix_it(tmp_path, monkeypatch, fails, since):
    up = {"unit": {"name": "gsdb-statesync", "active": "active", "sub": "running", "restarts": "0"}, "log": []}
    code, _t, concl = _run(tmp_path, _stale(fails, since), monkeypatch, admin=up)
    assert code == 2 and "发布连续 %d 轮被拒" % fails in concl and "自动合并没追上" in concl
    assert "可能同步异常,或有人在持续发布" in concl and "不用动手" not in concl
    assert "kb.py sync-now" in concl and "kb.py sync-log" in concl and "kb.py sync-restart" in concl
    assert "请他先停一下导入" in concl
    _c, _t, concl = _run(tmp_path, _stale(fails, since), monkeypatch, admin=None)
    assert "kb.py sync-now" in concl and "请平台查看并重启" in concl, "没有管理程序时让平台重启"


def test_a_lost_receipt_is_called_this_environments_own_publish_everywhere(tmp_path, monkeypatch):
    st = _st("kb-import", result="unchanged", ok=True, version=9, pending=0, at=NOW - 20, last_ok_at=NOW - 20,
             merged_from=SELF, server=_srv(9, ("u0099", 9)),
             history=[{"at": NOW - 90, "op": "publish", "result": "failed", "error": "连不上状态服务"},
                      {"at": NOW - 20, "op": "publish", "result": "unchanged", "version": 9, "merged_from": SELF}])
    _c, text, _concl_ = _run(tmp_path, st, monkeypatch)
    assert "本环境上次发布其实已经成功(v9),只是没收到回执;没有别的改动要发布" in text, "最近几次里说清"
    assert "本环境上次发布其实已经成功(v9),只是没收到回执(等状态服务回包超时)" in text and "不用动手" in text
    assert "别的管理员" not in text and "别人" not in text
    _c, _t, concl = _run(tmp_path, _stale(1, NOW - 30, SELF), monkeypatch)
    assert "服务端的新版本是本环境自己先前发布成功的" in concl and "u0002" not in concl
