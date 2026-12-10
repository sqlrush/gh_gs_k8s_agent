"""诊断环境知识库全量包(v1.6.1,「知识库不挡启动」):状态服务按知识库版本缓存打好的全量包,新沙箱首轮直接拿。

真起一个状态服务(临时目录当 NAS),沙箱侧客户端对着它跑。要点:
- 新沙箱(还没有同步记录)一个请求取整份(不含官方文档集与收件目录),再按清单补齐;之后照旧增量;
- 同一版本只打一次包:很多台同时进来,打包期间的请求等它,拿到的都是同一份完整的包;
- 拿不到半个包:打包期间有发布的包作废重打;等太久 / 打包出错照旧现压(内容一样完整),出错后一段时间内不反复重打;
- 发布新版本后旧包作废、马上打新版本的;不经发布改了知识库(版本没变)时,补齐那一步照样拿到最新的;
- 导入环境不走这条路(要 403,照旧按清单拉);老的状态服务没有这个接口(404)时沙箱照旧按清单拉。
"""
import json
import os
import pathlib
import sys
import threading
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import remotesync as rs  # noqa: E402
import sbxtoken  # noqa: E402
import statesvc  # noqa: E402

KEY = b"c" * 32


class _Server(statesvc.ThreadingHTTPServer):
    request_queue_size = 64          # 测试里一下子连好几个:默认 5 的监听队列在 macOS 上满了直接 RST(那是另一项待办)


@pytest.fixture()
def svc(tmp_path):
    nas = tmp_path / "nas"
    kb = nas / "kb"
    for rel, text in (("cases/c1.md", "案例一"), ("rules/r1.yaml", "id: R1"), ("index/store.bin", "x" * 5000),
                      ("inbox/clips/x.md", "收件"), ("docsets/G1/a.md", "官方")):
        (kb / rel).parent.mkdir(parents=True, exist_ok=True)
        (kb / rel).write_text(text)
    logs = []
    s = statesvc.Service(str(nas), KEY, log=logs.append)
    srv = _Server(("127.0.0.1", 0), statesvc.handler(s))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.server_address[1], nas, s, logs, tmp_path
    srv.shutdown()
    srv.server_close()


def client(base, sid="sbx-1", user="u1001", kind="runtime"):
    return rs.Client(base, sbxtoken.issue(KEY, sid, user, kind))


def _cache_files(nas):
    d = nas / statesvc.KB_FULL_DIR
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def _counting(s, delay=0.0, fail=None, before=None):
    """把打包换成数次数的替身(照样调真的打包)。fail(第几次) 为真时那一次抛错;before(第几次) 在打包前调。"""
    real, calls = s.kb_cache.pack, []

    def pack(out, key):
        calls.append(key)
        if before is not None:
            before(len(calls))
        if fail is not None and fail(len(calls)):
            raise OSError(28, "No space left on device")
        time.sleep(delay)
        return real(out, key)
    s.kb_cache.pack = pack
    return calls


def _full_get(base, sid):
    """直接调一次 /v1/kb/full:(状态码, 下发方式)。"""
    conn, resp = client(base, sid)._open("GET", rs.KB_FULL_PATH)
    try:
        resp.read()
        return resp.status, resp.getheader(rs.HDR_KB_FULL)
    finally:
        conn.close()


def test_a_new_sandbox_gets_the_whole_kb_in_one_cached_package_then_pulls_incrementally(svc):
    base, nas, _s, _logs, tmp = svc
    c = client(base)
    local, state = tmp / "kb", str(tmp / "kb-state.json")
    out = rs.kb_pull(c, str(local), state)
    assert out["full"] == "cache" and out["fetched"] == 3 and out["failed"] == 0 and out["version"] == 0
    assert (local / "cases" / "c1.md").read_text() == "案例一" and (local / "index" / "store.bin").stat().st_size == 5000
    assert not (local / "docsets").exists() and not (local / "inbox").exists(), "不含官方文档集与收件目录"
    assert oct((local / "cases" / "c1.md").stat().st_mode & 0o777) == "0o644", "诊断环境拿到的是只读副本"
    code, man = c.get_json("/v1/kb/manifest")
    assert code == 200 and json.loads(pathlib.Path(state).read_text())["server"] == man["files"], \
        "同步记录按包里的清单写,与服务端清单一致:下一轮不重取"
    again = rs.kb_pull(c, str(local), state)
    assert again["fetched"] == 0 and "full" not in again, "之后照旧增量"
    (nas / "kb" / "cases" / "c2.md").write_text("案例二")
    assert rs.kb_pull(c, str(local), state)["fetched"] == 1
    assert _cache_files(nas) == [statesvc.KB_FULL_NAME % (0, 0)], "只留正式名的一份,没有临时文件"


def test_many_new_sandboxes_at_once_share_one_build_and_all_get_the_full_package(svc):
    base, _nas, s, _logs, tmp = svc
    calls = _counting(s, delay=0.3)
    outs, errs = {}, []

    def one(i):
        try:
            outs[i] = rs.kb_pull(client(base, "sbx-%d" % i), str(tmp / ("kb%d" % i)), str(tmp / ("st%d.json" % i)))
        except Exception as exc:   # noqa: BLE001
            errs.append(exc)
    ts = [threading.Thread(target=one, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert not errs and len(outs) == 8
    assert len(calls) == 1, "同一版本只打一次包"
    assert {o["full"] for o in outs.values()} == {"cache"} and {o["fetched"] for o in outs.values()} == {3}
    texts = {(tmp / ("kb%d" % i) / "rules" / "r1.yaml").read_text() for i in range(8)}
    assert texts == {"id: R1"}


def test_a_publish_retires_the_old_package_and_the_new_version_is_packed_right_away(svc):
    base, nas, _s, _logs, tmp = svc
    assert rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))["full"] == "cache"
    imp = client(base, "sbx-i", "u2001", "kb-import")
    ilocal, istate = tmp / "ikb", str(tmp / "ikb.json")
    rs.kb_pull(imp, str(ilocal), istate, writable_by=(os.getuid(), os.getgid()))
    (ilocal / "cases" / "c1.md").write_text("案例一(修订)")
    assert rs.kb_publish(imp, str(ilocal), istate)["version"] == 1
    v1 = statesvc.KB_FULL_NAME % (1, os.stat(nas / "kb" / statesvc.KB_VERSION).st_mtime_ns)
    deadline = time.time() + 10
    while _cache_files(nas) != [v1] and time.time() < deadline:
        time.sleep(0.05)
    assert _cache_files(nas) == [v1], "发布完马上打新版本的包,旧版本的删掉"
    out = rs.kb_pull(client(base, "sbx-2"), str(tmp / "b"), str(tmp / "b.json"))
    assert out["full"] == "cache" and out["version"] == 1
    assert (tmp / "b" / "cases" / "c1.md").read_text() == "案例一(修订)"


def test_a_package_built_while_a_publish_ran_is_thrown_away_and_rebuilt(svc):
    base, nas, s, logs, tmp = svc

    def publish_during_first_pack(n):
        if n == 1:                                   # 第一次打包的过程中来了一次发布(开始、结束)
            s.kb_cache.publish_started()
            s.kb_cache.publish_finished(False)
    calls = _counting(s, before=publish_during_first_pack)
    out = rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))
    assert len(calls) == 2 and out["full"] == "cache", "期间有发布的包作废,等着的请求拿到的是重打的那份"
    assert any("打包期间有发布,作废" in m for m in logs)
    assert _cache_files(nas) == [statesvc.KB_FULL_NAME % (0, 0)], "作废的那份连临时文件一起清掉"


def test_waiting_too_long_falls_back_to_live_packing_with_the_same_content(svc):
    base, _nas, s, _logs, tmp = svc
    s.kb_cache.wait_s = 0.2
    _counting(s, delay=1.5)
    out = rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))
    assert out["full"] == "live" and out["fetched"] == 3 and (tmp / "a" / "cases" / "c1.md").read_text() == "案例一"


def test_a_failed_build_falls_back_to_live_leaves_nothing_behind_and_is_not_retried_at_once(svc):
    base, nas, s, logs, tmp = svc
    calls = _counting(s, fail=lambda n: True)
    out = rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))
    assert out["full"] == "live" and out["fetched"] == 3, "打包出错只影响快慢:照旧现压,内容完整"
    assert _full_get(base, "sbx-2") == (200, "live") and len(calls) == 1, "出错后一段时间内不再重打同一版本"
    assert _cache_files(nas) == [], "没打完的临时文件不留在 NAS 上"
    assert any("没打成" in m and "OSError" in m for m in logs)


def test_content_changed_without_a_version_bump_is_caught_up_in_the_same_pull(svc):
    base, nas, _s, _logs, tmp = svc
    assert rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))["full"] == "cache"
    (nas / "kb" / "cases" / "c9.md").write_text("不经发布写进来的")        # 版本没变:缓存的包里没有它
    (nas / "kb" / "rules" / "r1.yaml").unlink()
    out = rs.kb_pull(client(base, "sbx-2"), str(tmp / "b"), str(tmp / "b.json"))
    assert out["full"] == "cache" and out["removed"] == 1
    assert (tmp / "b" / "cases" / "c9.md").read_text() == "不经发布写进来的" and not (tmp / "b" / "rules" / "r1.yaml").exists(), \
        "拿到包之后按清单补齐:缓存旧了也拿到最新的"


def test_the_import_environment_is_refused_and_keeps_pulling_by_manifest(svc):
    base, _nas, s, _logs, tmp = svc
    calls = _counting(s)
    imp = client(base, "sbx-i", "u2001", "kb-import")
    conn, resp = imp._open("GET", rs.KB_FULL_PATH)
    try:
        assert resp.status == 403
    finally:
        conn.close()
    out = rs.kb_pull(imp, str(tmp / "ikb"), str(tmp / "ikb.json"), writable_by=(os.getuid(), os.getgid()))
    assert "full" not in out and (tmp / "ikb" / "inbox" / "clips" / "x.md").exists() and not calls, "导入环境的行为不变"


def test_an_older_state_service_without_the_endpoint_means_pulling_by_manifest(svc, monkeypatch):
    base, _nas, _s, _logs, tmp = svc
    monkeypatch.setattr(rs, "KB_FULL_PATH", "/v1/kb/no-such-endpoint")        # 老版本状态服务:404
    out = rs.kb_pull(client(base), str(tmp / "a"), str(tmp / "a.json"))
    assert "full" not in out and out["fetched"] == 3 and (tmp / "a" / "cases" / "c1.md").exists()


def test_the_cache_can_be_switched_off(tmp_path):
    nas = tmp_path / "nas"
    (nas / "kb" / "cases").mkdir(parents=True)
    (nas / "kb" / "cases" / "c1.md").write_text("案例一")
    s = statesvc.Service(str(nas), KEY, log=lambda m: None, kb_full_cache=False)
    srv = _Server(("127.0.0.1", 0), statesvc.handler(s))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        out = rs.kb_pull(client(base), str(tmp_path / "a"), str(tmp_path / "a.json"))
        assert out["full"] == "live" and (tmp_path / "a" / "cases" / "c1.md").exists()
        assert not (nas / statesvc.KB_FULL_DIR).exists()
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_broken_package_does_not_block_the_first_round_it_is_pulled_by_manifest(svc, monkeypatch):
    """全量包中途断了 / 缓存的包坏了:同步记录不按半个包写,这一轮照旧按清单拉齐(不让一个坏包把首轮卡住)。"""
    base, _nas, s, _logs, tmp = svc

    def cut(out, key):                               # 现压到一半断了
        out.write(b"\x1f\x8b\x08\x00" + b"\x00" * 64)
        raise BrokenPipeError()
    s.kb_cache.enabled = False
    monkeypatch.setattr(s, "kb_full_write", cut)
    state = tmp / "a.json"
    seen = []
    real_full = rs.kb_pull_full

    def spy(*a, **k):
        try:
            return real_full(*a, **k)
        finally:
            seen.append(state.exists())
    monkeypatch.setattr(rs, "kb_pull_full", spy)
    out = rs.kb_pull(client(base), str(tmp / "a"), str(state))
    assert seen == [False], "全量包没收全:不写同步记录"
    assert out["full_error"] == "从状态服务取文件时中断" and "full" not in out
    assert out["fetched"] == 3 and (tmp / "a" / "cases" / "c1.md").read_text() == "案例一"
    assert rs.kb_pull(client(base), str(tmp / "a"), str(state))["fetched"] == 0
