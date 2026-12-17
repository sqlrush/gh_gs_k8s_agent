"""common.kb.syncstatus —— 鲲鹏沙箱里知识库同步的状态,kb.py health 与大盘怎么说(1.5.7)。

现场(2026-12-02):导入环境本地都显示导入成功,大盘一个多小时停在「案例 1、条款 0」,模型和管理员都看不出发布早就断了。
钉住:导入环境说「发布」、诊断环境说「同步」;断了要说清从什么时候起、为什么、本地还有几个改动没发出去;后台同步
本身没在跑也要看得出来;两边都改过的文件说清另一份存在哪;给人看的文字里不出现内部端口、接口路径与系统目录;
没有状态文件(K8s、只装技能包)时一行都不多。
"""
import json
import pathlib
import sys
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.kb import syncstatus as ss  # noqa: E402

NOW = time.time()
FORBIDDEN = ("4095", "4096", "8090", "/v1/", "/var/lib", "/run/", "http://", "statesync", "gsdb-")


def _st(kind, **kb):
    return {"v": 1, "kind": kind, "updated_at": NOW - 3, "lease": "held", "writeback": {}, "kb": kb}


def _clean(lines):
    text = "\n".join(lines) if isinstance(lines, list) else str(lines)
    for bad in FORBIDDEN:
        assert bad not in text, "给人看的文字里出现了内部的东西:%s\n%s" % (bad, text)
    return text


def test_nothing_without_a_status_file(monkeypatch, tmp_path):
    monkeypatch.delenv(ss.ENV, raising=False)
    assert ss.load() is None and ss.health_lines(None) == [] and ss.dashboard(None) is None
    monkeypatch.setenv(ss.ENV, str(tmp_path / "missing.json"))
    assert ss.load() is None
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    assert ss.load(str(tmp_path / "bad.json")) is None


def test_import_side_published_and_waiting():
    ok = ss.health_lines(_st("kb-import", op="publish", at=NOW - 60, result="published", ok=True, version=6,
                             last_ok_at=NOW - 60, pending=0), now=NOW)
    assert ok[0].startswith("知识库发布") and "已发布 v6" in ok[0] and "没有待发布" in _clean(ok)
    locked = ss.health_lines(_st("kb-import", result="locked", ok=True, pending=3, version=6), now=NOW)
    assert "正在导入" in locked[0] and "3 个文件" in _clean(locked)


def test_import_side_failure_says_since_when_why_and_how_much_is_unpublished():
    lines = ss.health_lines(_st("kb-import", op="publish", at=NOW - 30, result="failed", ok=False, version=1,
                                last_ok_at=NOW - 4000, pending=12, error="连不上状态服务", fails=40,
                                since=NOW - 3900), now=NOW)
    text = _clean(lines)
    assert "⚠" in text and "40 次" in text and "连不上状态服务" in text and "12 个文件" in text
    assert "大盘与诊断环境暂时看不到" in text and "联系平台" in text


def test_a_dead_sync_process_is_visible_on_both_sides():
    for kind, label in (("kb-import", "知识库发布"), ("runtime", "知识库同步")):
        st = dict(_st(kind, result="published", ok=True, version=1), updated_at=NOW - 3600)
        lines = ss.health_lines(st, now=NOW)
        assert lines[0].startswith(label) and "没有动静" in _clean(lines)
    dash = ss.dashboard(dict(_st("runtime", ok=True, version=1, last_ok_at=NOW - 3600), updated_at=NOW - 3600), now=NOW)
    assert dash["ok"] is False and "后台同步没在跑" in _clean(dash["hint"])


def test_runtime_side_ok_short_failure_and_long_failure():
    ok = ss.health_lines(_st("runtime", op="pull", at=NOW - 20, result="pulled", ok=True, version=9,
                             last_ok_at=NOW - 20, published_at=NOW - 300), now=NOW)
    assert "已同步到 v9" in ok[0] and "知识库最近发布" in _clean(ok)
    short = _st("runtime", result="failed", ok=False, version=9, last_ok_at=NOW - 120, error="连不上状态服务")
    assert "每分钟自动重试" in ss.health_lines(short, now=NOW)[0]
    assert ss.dashboard(short, now=NOW)["hint"] == "", "一两次失败不惊动大盘"
    long_ = _st("runtime", result="failed", ok=False, version=9, last_ok_at=NOW - 3600, error="状态服务返回 500")
    line = ss.health_lines(long_, now=NOW)[0]
    assert "⚠" in line and "停在 v9" in _clean([line])
    hint = ss.dashboard(long_, now=NOW)["hint"]
    assert "1 小时" in hint and "状态服务返回 500" in _clean(hint) and "kb.py health" in hint


def test_conflicts_name_the_folder_while_it_still_exists(tmp_path):
    kb = tmp_path / "kb"
    cdir = "inbox/sync-conflicts/20261202-153000-v5"
    st = _st("kb-import", result="merged", ok=True, version=6, at=NOW, last_ok_at=NOW,
             conflicts={"count": 2, "dir": cdir, "at": NOW})
    (kb / cdir).mkdir(parents=True)
    lines = ss.health_lines(st, kb, now=NOW)
    assert any(ln.startswith("同步冲突") and "2 个文件" in ln and str(kb / cdir) in ln for ln in lines)
    (kb / cdir).rmdir()
    assert not any(ln.startswith("同步冲突") for ln in ss.health_lines(st, kb, now=NOW)), "核对完删掉了就不再提"
    odd = dict(st, kb=dict(st["kb"], conflicts={"count": 1, "dir": "/etc", "at": NOW}))
    assert not any(ln.startswith("同步冲突") for ln in ss.health_lines(odd, None, now=NOW)), "只认冲突目录"


def test_skipped_names_file_errors_and_lease_loss_are_warned():
    st = dict(_st("kb-import", result="published", ok=True, version=2, skipped_names=1, file_errors=0), lease="lost")
    text = _clean(ss.health_lines(st, now=NOW))
    assert "不是 UTF-8" in text and "另一台沙箱接管" in text


def test_kb_health_prints_the_sync_line_only_where_there_is_a_status_file(tmp_path, capsys, monkeypatch):
    import importlib.util                                  # 同一套建库与命令替身;按路径载入(与 docker/tests 同进程跑时不撞名)
    spec = importlib.util.spec_from_file_location("kb_store_cmds_for_sync", pathlib.Path(__file__).with_name(
        "test_kb_store_cmds_units.py"))
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    _kb, _ns, kbq = helpers._kb, helpers._ns, helpers.kbq
    d = _kb(tmp_path)
    monkeypatch.delenv(ss.ENV, raising=False)
    kbq.cmd_health(_ns(d))
    assert "知识库发布" not in capsys.readouterr().out
    f = tmp_path / "kb-sync.json"
    # cmd_health 按真实当前时刻判心跳新旧;_st 的 updated_at 取模块导入时的 NOW,整套单测跑过 5 分钟后会被当成「没有动静」,
    # 所以这里按写文件这一刻重设 updated_at,让本用例与整套单测的耗时无关
    st = dict(_st("kb-import", op="publish", at=time.time(), result="failed", ok=False, version=1,
                  pending=3, error="连不上状态服务", fails=2, since=time.time() - 200), updated_at=time.time() - 3)
    f.write_text(json.dumps(st), encoding="utf-8")
    monkeypatch.setenv(ss.ENV, str(f))
    kbq.cmd_health(_ns(d))
    lines = capsys.readouterr().out.splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.startswith("收件目录"))
    sync = [ln for ln in lines[at + 1:at + 4] if ln.startswith("知识库发布")]
    assert sync and "连不上状态服务" in sync[0] and "3 个文件" in sync[0]


@pytest.mark.parametrize("kind", ["kb-import", "runtime"])
def test_every_message_stays_free_of_internal_details(kind):
    base = dict(at=NOW, version=3, last_ok_at=NOW - 7200, since=NOW - 7200, fails=9, pending=4, error="状态服务返回 502",
                published_at=NOW - 7300, skipped_names=2, file_errors=1,
                conflicts={"count": 1, "dir": "inbox/sync-conflicts/x", "at": NOW})
    for result in ("published", "merged", "unchanged", "locked", "busy", "pulled", "stale", "failed"):
        st = _st(kind, result=result, ok=result not in ("stale", "failed"), **base)
        _clean(ss.health_lines(st, now=NOW))
        _clean(ss.dashboard(st, now=NOW)["hint"])


# ---------------------------------------------------------------- v1.5.9:说清合并进来的是谁发布的;连续被拒不再轻描淡写

SELF = {"base": 8, "to": 9, "users": ["u0099"], "complete": True, "origin": "self"}
OTHERS = {"base": 8, "to": 9, "users": ["u0002"], "complete": True, "origin": "others"}


def _line(kb, kind="kb-import"):
    return _clean(ss.health_lines(_st(kind, **kb), now=NOW))


def test_a_lost_receipt_is_said_to_be_this_environments_own_publish_not_another_admins(tmp_path):
    """2026-12-03 现场:发布等回包超时,服务端其实写成了 v9;下一轮 409、合并 —— 以前说成别的管理员先发布了。"""
    merged = _line(dict(result="merged", ok=True, version=10, at=NOW - 30, merged_from=SELF))
    assert "已发布 v10(本环境上次发布其实已经成功(v9),只是没收到回执)" in merged and "别的管理员" not in merged
    same = _line(dict(result="unchanged", ok=True, version=9, last_ok_at=NOW, merged_from=SELF))
    assert "本地没有待发布的改动(知识库 v9;本环境上次发布其实已经成功(v9),只是没收到回执)" in same
    assert "先合并了别的管理员 u0002 发布的新内容(到 v9)" in _line(dict(result="merged", ok=True, version=10, merged_from=OTHERS))
    unsure = dict(OTHERS, complete=False)
    unsure.pop("origin")
    assert "先合并了服务端的新内容(到 v9)" in _line(dict(result="merged", ok=True, version=10, merged_from=unsure))
    assert "已取到别的管理员 u0002 发布的 v9" in _line(dict(result="refreshed", ok=True, version=9, at=NOW, merged_from=OTHERS))
    assert "已发布 v10(先合并了服务端的新内容)" in _line(dict(result="merged", ok=True, version=10)), "旧状态文件没有 merged_from"
    reindex = _clean(ss.health_lines(_st("kb-import", result="merged", ok=True, version=10, reindex_since=NOW), tmp_path,
                                     now=NOW))
    assert "合并进来别处发布的内容,本地检索索引还没重建" in reindex and "别的管理员" not in reindex


def test_origin_is_worked_out_from_this_environments_user_when_not_given(monkeypatch):
    mf = {"base": 8, "to": 9, "users": ["u0099"], "complete": True}
    monkeypatch.setenv("GSDB_USER_ID", "u0099")
    assert ss.origin(mf) == "self" and ss.origin(dict(mf, users=["u0002", "u0099"])) == "others"
    assert ss.origin(dict(mf, complete=False)) == "" and ss.origin(None) == ""
    assert ss.origin(dict(mf, origin="others")) == "others", "root 侧算好的为准"
    monkeypatch.delenv("GSDB_USER_ID")
    assert ss.origin(mf) == "", "不知道本人是谁就不下结论"


def test_publishing_rejected_round_after_round_stops_sounding_routine():
    stale = dict(result="stale", ok=False, version=3, pending=2, at=NOW - 10,
                 error="别的管理员 u0002 正在连续发布(服务端已到 v9),已合并,下一轮再发")
    early = _line(dict(stale, fails=2, since=NOW - 120))
    assert "u0002" in early and "一分钟内自动再合并、发布" in early and "⚠" not in early
    for streak in (dict(fails=ss.STALE_ROUNDS, since=NOW - 300), dict(fails=2, since=NOW - ss.STALE_ALERT_S - 60)):
        stuck = _line(dict(stale, **streak))
        assert "⚠ 连续" in stuck and "自动合并没追上" in stuck and "可能同步异常或有人在持续发布" in stuck
        assert "2 个文件的改动还没发布" in stuck and "kb.py sync-check" in stuck
