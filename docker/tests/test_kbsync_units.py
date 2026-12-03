"""鲲鹏沙箱(Fuyao 模式)的知识库同步:导入沙箱发布、诊断沙箱拉取,在「第一次发布之后」不能断(1.5.7)。

现场(2026-12-02):导入环境先导入 1 个案例,大盘看得到;之后 3 条条款、9 个案例导入成功,大盘一直停在「案例 1、条款 0」。
链路:导入沙箱 gsdb-statesync 每 60 秒 kb_publish → 状态服务写 NAS → 诊断沙箱每 60 秒 kb_pull → 大盘读诊断沙箱本地 /data/kb。
这里对着真的状态服务(临时目录当 NAS 与沙箱本地盘)把会让同步断掉的路径逐条钉住:
① 独占丢了(另一台沙箱接管本人目录):同步进程不能就此退出 —— 本人目录不再回写,但知识库照常发布 / 拉取;
② 发布被拒(409,服务端版本比手上的新):自动拉服务端的改动合并后再发,本地改动一个不丢;
③ 自己的发布其实成功了、只是回包丢了(超时、发布途中沙箱被暂停):不能从此每一轮都 409;
④ 意外异常(磁盘满、文件名不是 UTF-8 等):记下来、下一轮再试,不让进程崩溃重启死循环;
⑤ 导入沙箱重启再拉知识库:不覆盖、不吞掉本地还没发布出去的改动;
⑥ systemd 单元:同步进程不论以什么退出码退出都要被拉起来。
"""
import errno
import json
import os
import pathlib
import sys
import threading
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import fuyao  # noqa: E402
import kbsync  # noqa: E402
import remotesync as rs  # noqa: E402
import sbxtoken  # noqa: E402
import statesvc  # noqa: E402

KEY = b"c" * 32
OWNER = (os.getuid(), os.getgid())


# ---------------------------------------------------------------- 夹具:真的状态服务 + 两位管理员各自的导入沙箱

@pytest.fixture()
def nas(tmp_path):
    root = tmp_path / "nas"
    for rel, text in (("kb/cases/c1.md", "案例一"), ("kb/rules/r.yaml", "- id: R1\n"), ("kb/docsets/G1/a.md", "官方")):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    svc = statesvc.Service(str(root), KEY, log=lambda m: None)
    srv = statesvc.ThreadingHTTPServer(("127.0.0.1", 0), statesvc.handler(svc))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield root, "http://127.0.0.1:%d" % srv.server_address[1], tmp_path
    srv.shutdown()
    srv.server_close()


class Box:
    """一台导入沙箱的知识库副本:本地目录 + 同步记录 + 客户端。"""

    def __init__(self, base, tmp, name, user):
        self.client = rs.Client(base, sbxtoken.issue(KEY, "sbx-" + name, user, "kb-import"))
        self.kb, self.state = tmp / name / "kb", str(tmp / name / "kb-state.json")
        (tmp / name).mkdir()

    def pull(self):
        return rs.kb_pull(self.client, str(self.kb), self.state, writable_by=OWNER)

    def publish(self):
        return rs.kb_publish(self.client, str(self.kb), self.state)

    def write(self, rel, text):
        p = self.kb / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        st = p.stat()                                    # 同一秒内改两次,修改时间也要不同(按大小与时间比改动)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    def read(self, rel):
        return (self.kb / rel).read_text(encoding="utf-8")


def _nas(root, rel):
    p = root / "kb" / rel
    return p.read_text(encoding="utf-8") if p.exists() else None


# ---------------------------------------------------------------- ② 409:别的管理员先发布了

def test_a_stale_publish_merges_the_server_changes_and_loses_nothing(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("cases/a.md", "管理员甲的案例")
    assert a.publish()["version"] == 1
    b.write("cases/b.md", "管理员乙的案例")
    b.write("rules/r2.yaml", "- id: R2\n")
    out = b.publish()
    for _ in range(3):                                   # 现状:之后每一轮都是 409,重建沙箱之前不会好
        if out.get("version"):
            break
        out = b.publish()
    assert out.get("version") == 2, "409 之后要自动合并再发布:%s" % out
    assert _nas(root, "cases/a.md") == "管理员甲的案例" and _nas(root, "cases/b.md") == "管理员乙的案例"
    assert _nas(root, "rules/r2.yaml") == "- id: R2\n"
    assert b.read("cases/a.md") == "管理员甲的案例", "服务端的新内容合并进本地"


def test_both_sides_changed_the_same_file_local_wins_and_the_server_copy_is_kept(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("cases/c1.md", "甲改过的案例一")
    a.publish()
    b.write("cases/c1.md", "乙改过的案例一")
    out = b.publish()
    out = out if out.get("version") else b.publish()
    assert out.get("version") == 2, out
    assert _nas(root, "cases/c1.md") == "乙改过的案例一", "本地改动优先(这台沙箱刚导入、validate 过的那份)"
    kept = [p for p in (root / "kb" / "inbox" / "sync-conflicts").rglob("c1.md")]
    assert kept and kept[0].read_text(encoding="utf-8") == "甲改过的案例一", "服务端那份另存,不丢"


# ---------------------------------------------------------------- ③ 发布成功、回包丢了

def test_a_publish_whose_reply_was_lost_does_not_leave_the_sandbox_stale_forever(nas, monkeypatch):
    root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "第一批")
    real = rs.Client.upload
    lost = {"n": 1}

    def upload_then_drop(self, *args, **kw):
        got = real(self, *args, **kw)                    # 服务端已经写好、版本已经 +1
        if lost["n"]:
            lost["n"] -= 1
            raise rs.StateError("连不上状态服务:读应答超时")
        return got
    monkeypatch.setattr(rs.Client, "upload", upload_then_drop)
    with pytest.raises(rs.StateError):
        a.publish()
    a.write("cases/b.md", "第二批")
    out = a.publish()
    out = out if out.get("version") else a.publish()
    assert out.get("version") == 2, "自己的上一次发布其实成功了:不能从此每一轮都 409(%s)" % out
    assert _nas(root, "cases/b.md") == "第二批"


# ---------------------------------------------------------------- ⑤ 导入沙箱重启再拉知识库

def test_a_restart_pull_neither_overwrites_nor_swallows_unpublished_local_changes(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("cases/c1.md", "甲改过、还没发布")
    a.write("cases/a.md", "甲新导入、还没发布")
    (a.kb / rs.KB_LOCK).write_text("busy")               # 正在导入:这一轮不发布
    got = a.publish()
    assert (got["skipped"], got["pending"], got["pending_files"]) == ("locked", 2, ["cases/a.md", "cases/c1.md"]), \
        "正在导入:不发,但说得出还有哪几个改动没发"
    (a.kb / rs.KB_LOCK).unlink()
    b.write("cases/c1.md", "乙改过的案例一")
    b.write("cases/b.md", "乙的案例")
    assert b.publish()["version"] == 1
    a.pull()                                             # 导入沙箱重启:启动器照常拉一次
    assert a.read("cases/c1.md") == "甲改过、还没发布", "本地还没发布的改动不能被服务端那份盖掉"
    assert a.read("cases/b.md") == "乙的案例"
    out = a.publish()
    out = out if out.get("version") else a.publish()
    assert out.get("version") == 2 and _nas(root, "cases/a.md") == "甲新导入、还没发布", \
        "重拉之后,本地新导入的仍然要发布出去(现状:被记成「已同步」,再也不发)"
    assert _nas(root, "cases/c1.md") == "甲改过、还没发布"


# ---------------------------------------------------------------- ④ 意外异常

def test_a_file_name_that_is_not_utf8_does_not_block_every_later_publish(nas, monkeypatch):
    """Linux 上文件名可以是任意字节(GBK 名字的压缩包解出来就是这样);json 编码时崩溃,之后每一轮都崩。"""
    root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "正常的案例")
    real = rs.treetar.manifest

    def with_a_bad_name(fd, **kw):
        out = real(fd, **kw)
        if kw.get("skip") is kbsync._kb_skip:            # 只给沙箱这一侧的扫描加(状态服务在同一个进程里)
            out["inbox/uploads/\udcb9\udce6\udcb7\udcb6.md"] = [3, 1]
        return out
    monkeypatch.setattr(rs.treetar, "manifest", with_a_bad_name)
    out = a.publish()
    assert out.get("version") == 1 and _nas(root, "cases/a.md") == "正常的案例", out
    assert out["skipped_names"] == 1, "跳过的要说出来(状态文件与 kb.py health 据此提示改名)"


# ---------------------------------------------------------------- 同步进程本身(fuyao.syncloop)

@pytest.fixture()
def sandbox(nas, monkeypatch):
    root, base, tmp = nas
    data, run, var = tmp / "data", tmp / "run", tmp / "var"
    data.mkdir()
    var.mkdir()
    for name, val in (("DATA", data), ("ME", data / "me"), ("KB", data / "kb"), ("RUN", run),
                      ("TOKEN_FILE", run / "sandbox-token"), ("ROOT_ENV", run / "root.env"),
                      ("AGENT_ENV", run / "agent.env"), ("VAR", var), ("KB_STATE", var / "kb-state.json"),
                      ("RESERVE", var / "disk-reserve")):
        monkeypatch.setattr(fuyao, name, str(val))
    import syncstatus
    monkeypatch.setattr(syncstatus, "DIR", str(tmp / "run-status"))   # 状态文件只写进临时目录
    units, up = [], {"v": False}

    def run_unit(name, argv, env_path=None, uid=None, gid=None, restart="on-failure", workdir="/data"):
        units.append((name, restart))
        up["v"] = up["v"] or name == fuyao.UNIT_AGENT
    monkeypatch.setattr(fuyao, "run_unit", run_unit)
    monkeypatch.setattr(fuyao, "active", lambda name: up["v"])
    monkeypatch.setattr(fuyao, "healthy", lambda pw, timeout=3.0: up["v"])
    env = {"GSDB_USER_ID": "u2001", "GSDB_KIND": "kb-import", "GSDB_SANDBOX_ID": "sbx-1",
           "GSDB_SANDBOX_TOKEN": sbxtoken.issue(KEY, "sbx-1", "u2001", "kb-import"),
           "GSDB_STATE_URL": base, "GSDB_CREDPROXY_URL": "http://10.0.0.9:8091", "OPENCODE_SERVER_PASSWORD": "pw",
           "GSDB_AGENT_UID": str(OWNER[0]), "GSDB_AGENT_GID": str(OWNER[1]), "MODEL_ID": "m1"}
    assert fuyao.start(env) == 0
    _BASES[str(root)] = base
    yield root, data, units, up, env


_BASES: dict = {}


def sandbox_base(root):
    return _BASES[str(root)]


class _Stop(Exception):
    pass


def _run_ticks(monkeypatch, n):
    """真跑 syncloop(不是 once):假时钟每拍走 61 秒(每拍都到续独占、回写、知识库的点),n 拍后抛 _Stop 收场。"""
    clock = {"t": time.time(), "n": 0}

    class FakeTime:
        @staticmethod
        def time():
            return clock["t"]

        @staticmethod
        def sleep(_s):
            clock["n"] += 1
            clock["t"] += 61
            if clock["n"] >= n:
                raise _Stop

    monkeypatch.setattr(fuyao, "time", FakeTime)
    try:
        rc = fuyao.syncloop(fuyao.read_env_file(fuyao.ROOT_ENV))
    except _Stop:
        return "还在跑"
    except Exception as exc:                             # noqa: BLE001 —— 进程崩溃(systemd 每 3 秒拉起一次)
        return "崩溃了(%s: %s)" % (type(exc).__name__, exc)
    return "退出了(退出码 %r)" % rc


def test_the_sync_unit_is_restarted_whatever_it_exits_with(sandbox):
    _root, _data, units, _up, _env = sandbox
    assert dict(units)[fuyao.UNIT_SYNC] == "always", "Restart=on-failure 时以 0 退出就再也不会被拉起"


def test_losing_the_lease_stops_state_writeback_but_not_the_knowledge_base(sandbox, monkeypatch):
    root, data, _units, _up, _env = sandbox
    (root / "admins" / "u2001" / ".owner").write_text(json.dumps({"pod": "sbx/sbx-2", "ts": time.time() + 3600}))
    (data / "kb" / "cases" / "c9.md").write_text("独占丢了之后导入的案例", encoding="utf-8")
    (data / "me" / "workspace").mkdir(parents=True, exist_ok=True)
    (data / "me" / "workspace" / "w.txt").write_text("本地对话产物")
    assert _run_ticks(monkeypatch, 3) == "还在跑", "独占丢了也不能让同步进程退出"
    assert _nas(root, "cases/c9.md") == "独占丢了之后导入的案例", "知识库与本人目录的独占无关,照常发布"
    assert not (root / "admins" / "u2001" / "workspace" / "w.txt").exists(), "本人目录不再回写(不拿旧副本盖别人的)"


def test_an_unexpected_error_is_retried_next_round_instead_of_crashing(sandbox, monkeypatch):
    root, data, _units, _up, _env = sandbox
    (data / "kb" / "cases" / "c9.md").write_text("磁盘满过一次之后的案例", encoding="utf-8")
    real, calls = rs.kb_publish, {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(*a, **kw)
    monkeypatch.setattr(fuyao.rs, "kb_publish", flaky)
    assert _run_ticks(monkeypatch, 3) == "还在跑"
    assert _nas(root, "cases/c9.md") == "磁盘满过一次之后的案例"


# ---------------------------------------------------------------- 合并规则的其余几种情形

def test_merge_rules_for_deletions(nas):
    """本地删了、服务端改了 → 本地优先(删),服务端那份另存;服务端删了、本地改了 → 保留本地;服务端删了、本地没动 → 本地也删。"""
    root, base, tmp = nas
    for rel in ("cases/x.md", "cases/y.md", "cases/z.md"):
        (root / "kb" / rel).write_text("原样 " + rel, encoding="utf-8")
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("cases/x.md", "甲改了 x")
    (a.kb / "cases" / "y.md").unlink()
    (a.kb / "cases" / "z.md").unlink()
    a.publish()
    (b.kb / "cases" / "x.md").unlink()                   # 乙删了甲改过的 x
    b.write("cases/y.md", "乙改了甲删掉的 y")
    out = b.publish()
    assert out["version"] == 2 and out["merged"] == 1, out
    assert _nas(root, "cases/x.md") is None and _nas(root, "cases/y.md") == "乙改了甲删掉的 y"
    assert not (b.kb / "cases" / "z.md").exists(), "服务端删了、本地没动:本地也删"
    kept = list((root / "kb" / "inbox" / "sync-conflicts").rglob("x.md"))
    assert kept and kept[0].read_text(encoding="utf-8") == "甲改了 x", "本地删掉的那份,服务端改过的内容另存"
    assert out["conflicts"] == ["cases/x.md"] and out["conflict_dir"].startswith("inbox/sync-conflicts/")


def test_a_lost_reply_is_not_reported_as_a_conflict(nas, monkeypatch):
    root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "第一批")
    real = rs.Client.upload
    monkeypatch.setattr(rs.Client, "upload", lambda self, *x, **k: (real(self, *x, **k), (_ for _ in ()).throw(
        rs.StateError("读应答超时")))[0])
    with pytest.raises(rs.StateError):
        a.publish()
    monkeypatch.setattr(rs.Client, "upload", real)
    out = a.publish()
    assert out.get("merged") == 1 and out.get("conflicts") == [], out
    cdir = a.kb / "inbox" / "sync-conflicts"
    assert not cdir.exists() or not any(cdir.iterdir()), "自己发上去的,不另存副本"


def test_publishing_is_one_process_at_a_time(nas):
    import fcntl
    _root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "x")
    fd = os.open(str(tmp / "a" / kbsync.PUBLISH_LOCK), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)                     # 收尾(fuyao-stop)正在发
        assert a.publish() == {"skipped": "busy"}
    finally:
        os.close(fd)
    assert a.publish()["version"] == 1


def test_merging_waits_for_a_running_import_but_takes_over_a_dead_lock(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("cases/a.md", "甲")
    a.publish()
    b.write("cases/b.md", "乙")
    lock = b.kb / rs.KB_LOCK
    lock.write_text('{"owner": "kb.py", "ts": 0}')
    assert b.publish()["skipped"] == "locked", "正在导入:不发、也不往库里合并"
    old = time.time() - kbsync.KB_LOCK_STALE_S - 60
    os.utime(lock, (old, old))                             # 导入命令早就死了,锁留了下来
    out = b.publish()
    assert out["version"] == 2 and not lock.exists(), "过期的锁:接管,合并、发布,用完删掉"
    assert _nas(root, "cases/b.md") == "乙" and b.read("cases/a.md") == "甲"


def test_one_unwritable_file_does_not_block_the_rest_of_a_pull(nas):
    root, base, tmp = nas
    (root / "kb" / "cases" / "c2.md").write_text("案例二", encoding="utf-8")
    d = Box(base, tmp, "d", "u1001")
    d.client = rs.Client(base, sbxtoken.issue(KEY, "sbx-d", "u1001", "runtime"))
    (d.kb / "cases" / "c1.md").mkdir(parents=True)        # 本地同名的是个目录:这个文件写不进去
    out = rs.kb_pull(d.client, str(d.kb), d.state)
    assert out["failed"] == 1 and "cases/c1.md" in out["errors"][0] and d.read("cases/c2.md") == "案例二"
    (d.kb / "cases" / "c1.md").rmdir()
    out = rs.kb_pull(d.client, str(d.kb), d.state)
    assert out["fetched"] == 1 and out["failed"] == 0 and d.read("cases/c1.md") == "案例一", "没写成的下一轮再拉"


def test_the_manifest_says_when_the_kb_was_last_published(nas):
    root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "x")
    before = time.time()
    a.publish()
    man = a.client.get_json("/v1/kb/manifest")[1]
    assert man["version"] == 1 and before - 2 <= man["published_at"] <= time.time() + 2


# ---------------------------------------------------------------- 收尾:没发布成不让删

def test_stop_reports_failure_while_kb_changes_are_unpublished(sandbox, monkeypatch):
    root, data, _units, _up, _env = sandbox
    monkeypatch.setattr(fuyao, "PODCTL", ["true"])
    monkeypatch.setattr(fuyao, "STOP_PUBLISH_WAIT_S", 0)
    (data / "kb" / "cases" / "c9.md").write_text("还没发布", encoding="utf-8")
    (data / "kb" / rs.KB_LOCK).write_text("{}")             # 正在导入(锁是新的)
    assert fuyao.stop() == 1, "知识库还有改动没发出去:收尾记为失败,网关不删这台沙箱"
    assert _nas(root, "cases/c9.md") is None
    (data / "kb" / rs.KB_LOCK).unlink()
    assert fuyao.stop() == 0 and _nas(root, "cases/c9.md") == "还没发布"


# ---------------------------------------------------------------- 状态文件(C)

@pytest.fixture()
def status_dir(tmp_path, monkeypatch):
    import syncstatus
    d = tmp_path / "run-status"
    monkeypatch.setattr(syncstatus, "DIR", str(d))           # sandbox 夹具也指到这里(同一个 tmp_path)
    return d


def _status(d):
    return json.loads((d / "kb-sync.json").read_text(encoding="utf-8"))


def test_the_loop_writes_a_status_file_the_agent_can_read_without_secrets(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, env = sandbox
    (data / "kb" / "cases" / "c9.md").write_text("新案例", encoding="utf-8")
    assert fuyao.syncloop(fuyao.read_env_file(fuyao.ROOT_ENV), once=True) == 0
    st = _status(status_dir)
    assert st["kind"] == "kb-import" and st["kb"]["result"] == "published" and st["kb"]["version"] == 1
    assert st["kb"]["pending"] == 0 and st["lease"] == "held" and st["kb"]["last_ok_at"] > 0
    assert oct((status_dir / "kb-sync.json").stat().st_mode & 0o777) == "0o644"
    raw = (status_dir / "kb-sync.json").read_text(encoding="utf-8")
    for secret in (env["GSDB_SANDBOX_TOKEN"], env["GSDB_STATE_URL"], "127.0.0.1", "/var/lib"):
        assert secret not in raw
    assert fuyao.agent_env(env, "kb-import")["GSDB_KB_SYNC_STATUS"] == str(status_dir / "kb-sync.json")


def test_failures_and_lease_loss_show_up_in_plain_words(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    (data / "kb" / "cases" / "c9.md").write_text("新案例", encoding="utf-8")
    monkeypatch.setattr(fuyao.rs, "kb_publish", lambda *a, **k: (_ for _ in ()).throw(
        rs.StateError("连不上状态服务(10.0.0.8:8090):Connection refused", brief="连不上状态服务")))
    (root / "admins" / "u2001" / ".owner").write_text(json.dumps({"pod": "sbx/sbx-2", "ts": time.time() + 3600}))
    assert fuyao.syncloop(fuyao.read_env_file(fuyao.ROOT_ENV), once=True) == 0
    st = _status(status_dir)
    assert st["kb"]["result"] == "failed" and st["kb"]["error"] == "连不上状态服务" and st["kb"]["fails"] == 1
    assert st["lease"] == "lost"
    assert "10.0.0.8" not in json.dumps(st, ensure_ascii=False) and "8090" not in json.dumps(st, ensure_ascii=False)


def test_the_agent_side_reads_what_the_root_side_writes(status_dir):
    import syncstatus
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import syncstatus as reader
    s = syncstatus.Status("runtime", log=lambda m: None)
    s.kb_done("pull", {"version": 7, "fetched": 2, "removed": 0, "failed": 0, "published_at": time.time() - 30})
    assert s.write()
    st = reader.load(str(status_dir / "kb-sync.json"))
    line = reader.health_lines(st)[0]
    assert line.startswith("知识库同步") and "v7" in line and "知识库最近发布" in line
    assert reader.dashboard(st)["ok"] is True and reader.dashboard(st)["hint"] == ""


def test_the_dashboard_catalog_carries_update_time_and_sync_state(tmp_path, status_dir, monkeypatch):
    import kbcatalog
    import syncstatus
    kb = tmp_path / "dkb"
    (kb / "cases").mkdir(parents=True)
    (kb / "cases" / "C1.md").write_text("---\nid: C1\ntitle: 锁等待\n---\n", encoding="utf-8")
    cached = kbcatalog.Cached(kb)
    monkeypatch.delenv(syncstatus.ENV, raising=False)
    plain = kbcatalog.with_sync(cached.get())
    assert plain["updated_at"] and "sync" not in plain, "K8s 部署没有状态文件:只有「最近更新」"
    s = syncstatus.Status("runtime", log=lambda m: None)
    s.kb_failed("pull", rs.StateError("连不上状态服务(10.0.0.8:8090)", brief="连不上状态服务"))
    s.data = dict(s.data, kb=dict(s.data["kb"], last_ok_at=time.time() - 3600, version=1))
    s.write()
    monkeypatch.setenv(syncstatus.ENV, str(status_dir / "kb-sync.json"))
    got = kbcatalog.with_sync(cached.get())
    assert got["sync"]["ok"] is False and "连不上状态服务" in got["sync"]["hint"] and "8090" not in got["sync"]["hint"]
    assert "sync" not in cached.get(), "同步状态每次现读,不进目录缓存"


# ---------------------------------------------------------------- 现场时间线(2026-12-02 状态服务日志)

def _step(box, writes=(), deletes=()):
    for rel in writes:
        gen = rel == kbsync.L0_FILE or rel.startswith("topics/")
        box.write(rel, ("%s\n" % kbsync.GENERATED_MARK if gen else "") + "%s 写的 %s @%f" % (box.kb.parent.name, rel,
                                                                                             time.time()))
    for rel in deletes:
        (box.kb / rel).unlink()
    return box.publish()


def test_field_timeline_two_admins_alternating_lose_nothing(nas):
    """u0002 发 v1–v3 → u0099 在 v3 时拉取、连发 v4–v9(有删除)→ u0002 本地新增 rules/ 与 9 个案例,
    现场从这里起每一轮 409 → 修复后:合并再发,NAS 上两人的内容都在;反过来 u0099 再发也一样。"""
    root, base, tmp = nas
    for rel in ("cases/c1.md", "rules/r.yaml"):
        (root / "kb" / rel).unlink()
    (root / "kb" / "rules").rmdir()
    a, b = Box(base, tmp, "u0002", "u0002"), Box(base, tmp, "u0099", "u0099")
    a.pull()
    assert [_step(a, [w])["version"] for w in ("cases/C-0001.md", "index/state.json", kbsync.L0_FILE)] == [1, 2, 3]
    b.pull()
    wiki = lambda p, n: ["wiki/%s%02d.md" % (p, i) for i in range(1, n + 1)]          # noqa: E731
    plan = [(wiki("w", 4) + ["topics/lock.md", "index/state.json"], []),
            (["wiki/w05.md", "index/store.sqlite", kbsync.L0_FILE], []),
            (["wiki/w06.md", "index/state.json"], []),
            (["wiki/w07.md", "topics/lock.md", kbsync.L0_FILE], []),
            (wiki("x", 20) + ["index/state.json", kbsync.L0_FILE], wiki("w", 6)),
            (wiki("y", 18) + ["index/state.json", "topics/lock.md"], wiki("x", 3))]
    got = [_step(b, w, d) for w, d in plan]
    assert [(o["version"], o["published"], o["removed"]) for o in got] == \
        [(4, 6, 0), (5, 3, 0), (6, 2, 0), (7, 3, 0), (8, 22, 6), (9, 20, 3)], "与现场日志同一个形状"
    out = _step(a, ["rules/sec.yaml"] + ["cases/C-%04d.md" % i for i in range(2, 11)]
                + ["index/state.json", "index/store.sqlite", kbsync.L0_FILE, "topics/lock.md"])
    assert out["version"] == 10 and out["merged"] == 1 and out["reindex"] is True, out
    nas_cases = sorted(p.name for p in (root / "kb" / "cases").iterdir())
    assert nas_cases == ["C-%04d.md" % i for i in range(1, 11)], "u0002 的 10 个案例都上去了"
    assert (root / "kb" / "rules" / "sec.yaml").exists(), "u0002 的条款文件上去了"
    live = {"wiki/w07.md"} | set(wiki("x", 20)[3:]) | set(wiki("y", 18))
    assert {"wiki/" + p.name for p in (root / "kb" / "wiki").iterdir()} == live, "u0099 发布的都在,它删掉的不复活"
    assert "u0002 写的" in _nas(root, kbsync.L0_FILE), "索引产物两边都改过:留本地的,等重建索引"
    assert out["conflicts"] == [] and not (root / "kb" / "inbox" / "sync-conflicts").exists(), "索引产物不另存副本"
    assert (a.kb / "wiki" / "y18.md").exists(), "合并后 u0002 本地也有 u0099 的内容(重建索引时一并算进去)"
    # 反过来:u0099 手上还是 v9,再发一条
    out = _step(b, ["wiki/z01.md"])
    assert out["version"] == 11 and out["merged"] == 1, out
    assert sorted(p.name for p in (root / "kb" / "cases").iterdir()) == nas_cases and (root / "kb" / "rules" / "sec.yaml").exists()
    assert _nas(root, "wiki/z01.md") and (b.kb / "cases" / "C-0010.md").exists()


def test_derived_file_names_match_what_kb_index_writes():
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import layers
    assert kbsync.L0_FILE == layers.L0_FILE and kbsync.GENERATED_MARK == layers.GENERATED_MARK


def test_a_hand_written_topic_page_is_content_not_an_index_product(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    a.write("topics/手写说明.md", "甲手写的专题说明")
    a.publish()
    b.write("topics/手写说明.md", "乙手写的专题说明")
    out = b.publish()
    assert out["conflicts"] == ["topics/手写说明.md"], "手写的(没有生成标记)照常按冲突处理、另存服务端那份"


def test_an_import_sandbox_with_nothing_to_publish_takes_in_what_others_published(nas):
    root, base, tmp = nas
    a, b = Box(base, tmp, "a", "u2001"), Box(base, tmp, "b", "u2002")
    a.pull(), b.pull()
    b.write("cases/b.md", "乙的案例")
    b.publish()
    assert a.publish()["skipped"] == "unchanged"
    out = rs.kb_refresh(a.client, str(a.kb), a.state)
    assert out["version"] == 1 and out["fetched"] == 1 and out["reindex"] is True and a.read("cases/b.md") == "乙的案例"
    cur = rs.kb_refresh(a.client, str(a.kb), a.state)
    assert (cur["skipped"], cur["version"], cur["server"]["recent"][-1]["user"]) == ("current", 1, "u2002"), \
        "没变也带回已发布那份的摘要:谁发布到了第几版"
    (a.kb / rs.KB_LOCK).write_text("{}")
    b.write("cases/b2.md", "乙的第二个")
    b.publish()
    assert rs.kb_refresh(a.client, str(a.kb), a.state) == {"skipped": "locked"}, "正在导入:不往库里塞东西"


def test_the_loop_refreshes_and_flags_a_reindex(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    other = Box(base=sandbox_base(root), tmp=root.parent, name="other", user="u2002")
    other.pull()
    other.write("cases/o.md", "另一位的案例")
    other.publish()
    assert fuyao.syncloop(fuyao.read_env_file(fuyao.ROOT_ENV), once=True) == 0
    assert (data / "kb" / "cases" / "o.md").read_text(encoding="utf-8") == "另一位的案例"
    st = _status(status_dir)
    assert st["kb"]["result"] == "refreshed" and st["kb"]["version"] == 1 and st["kb"]["reindex_since"] > 0
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import syncstatus as reader
    lines = reader.health_lines(st, data / "kb")
    assert any(ln.startswith("检索索引") and "kb.py index" in ln for ln in lines)
    (data / "kb" / "index").mkdir(exist_ok=True)
    (data / "kb" / "index" / "state.json").write_text("{}")   # 重建过索引
    assert not any(ln.startswith("检索索引") for ln in reader.health_lines(st, data / "kb"))


# ---------------------------------------------------------------- 升级前救出旧沙箱的改动,升级后并进新沙箱

def _load_rescue_script():
    import importlib.util
    spec = importlib.util.spec_from_file_location("kb_rescue_save", _ROOT / "scripts" / "fuyao-kb-rescue-save.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_field_rescue_saves_the_stuck_sandbox_and_a_new_sandbox_takes_it_in(nas):
    """现场升级步骤的演练:旧沙箱(卡在 v3)存包 → 旧沙箱删掉 → 新沙箱拉到 v9 → 并进包 → 发布,两人的内容都在。
    不是把旧目录整份拷回来:经 tar 一来一回修改时间会变,所有文件都会被当成本地改过,旧版本会盖掉别人更新过的文件。"""
    root, base, tmp = nas
    a, b = Box(base, tmp, "old", "u0002"), Box(base, tmp, "u0099", "u0099")
    a.pull()
    _step(a, ["cases/C-0001.md"])
    b.pull()
    _step(b, ["wiki/w01.md", "cases/c1.md", kbsync.L0_FILE])        # 乙改了甲也会改的 c1
    _step(b, ["wiki/w02.md"], ["wiki/w01.md"])
    a.write("cases/c1.md", "甲改过的案例一")
    for i in range(2, 11):
        a.write("cases/C-%04d.md" % i, "甲的案例 %d" % i)
    a.write("rules/sec.yaml", "- id: GS-SEC-001\n- id: GS-SEC-002\n- id: GS-SEC-003\n")
    (a.kb / "rules" / "r.yaml").unlink()                         # 甲删掉的,乙没动过
    a.write(kbsync.L0_FILE, kbsync.GENERATED_MARK + "\n甲的总索引")
    out_dir = tmp / "old-me-backup"
    got = _load_rescue_script().save(str(a.kb), a.state, str(out_dir))
    assert "cases/C-0010.md" in got["changed"] and got["deleted"] == ["rules/r.yaml"] and got["version"] == 1
    bundle = got["bundle"]
    assert bundle.endswith(".tar.gz") and os.path.getsize(bundle) > 0
    new = Box(base, tmp, "new", "u0002")                         # 升级后:同一位管理员的新导入沙箱
    new.pull()
    out = kbsync.restore_bundle(str(new.kb), new.state, bundle)
    assert out["applied"] == 11 and out["deleted"] == 1 and out["conflicts"] == ["cases/c1.md"], out   # c1 + 9 个案例 + 条款
    assert out["skipped_derived"] >= 1, "索引产物不恢复"
    pub = new.publish()
    assert pub["version"] == 4 and pub["reindex_since"], pub
    assert sorted(p.name for p in (root / "kb" / "cases").iterdir()) == sorted(
        ["c1.md"] + ["C-%04d.md" % i for i in range(1, 11)])
    assert _nas(root, "cases/c1.md") == "甲改过的案例一", "本地优先"
    kept = list((root / "kb" / "inbox" / "sync-conflicts").rglob("c1.md"))
    assert kept and "u0099 写的" in kept[0].read_text(encoding="utf-8"), "乙改的那份另存,不丢"
    assert _nas(root, "wiki/w02.md") and _nas(root, "wiki/w01.md") is None, "乙的内容在,乙删掉的不复活"
    assert _nas(root, "rules/sec.yaml") and _nas(root, "rules/r.yaml") is None
    assert "甲的总索引" not in _nas(root, kbsync.L0_FILE), "旧沙箱的索引产物没有盖上去"


def test_restore_refuses_while_an_import_is_running_and_changes_nothing(nas):
    root, base, tmp = nas
    a = Box(base, tmp, "old", "u0002")
    a.pull()
    a.write("cases/x.md", "x")
    bundle = _load_rescue_script().save(str(a.kb), a.state, str(tmp / "bk"))["bundle"]
    new = Box(base, tmp, "new", "u0002")
    new.pull()
    (new.kb / rs.KB_LOCK).write_text("{}")
    with pytest.raises(rs.StateError):
        kbsync.restore_bundle(str(new.kb), new.state, bundle, wait_s=0)
    assert not (new.kb / "cases" / "x.md").exists()


# ---------------------------------------------------------------- kb.py sync-check / sync-now 对着真跑的后台同步

def _check(kb_dir, status_dir, readonly=False, me="u2001"):
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import syncstatus as reader
    from common.kb import synccheck
    os.environ["GSDB_USER_ID"] = me
    try:
        code, lines = synccheck.run(pathlib.Path(kb_dir), readonly=readonly, st=reader.load(str(status_dir / "kb-sync.json")),
                                    mode="fuyao")
    finally:
        del os.environ["GSDB_USER_ID"]
    text = "\n".join(lines)
    for bad in ("127.0.0.1", "8090", "/v1/", "/var/lib", "Bearer"):
        assert bad not in text, text
    return code, text, text[text.index("== 结论"):]


def _once():
    return fuyao.syncloop(fuyao.read_env_file(fuyao.ROOT_ENV), once=True)


def test_sync_check_explains_a_publish_that_keeps_losing_to_another_admin(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    other = Box(sandbox_base(root), root.parent, "u0099", "u0099")
    other.pull()
    real_merge = kbsync._merge

    def merge_then_other_publishes(*a, **k):                # 另一位正连着发布:每次合并完,他又发了一版
        got = real_merge(*a, **k)
        _step(other, ["wiki/w%d.md" % time.time_ns()])
        return got
    monkeypatch.setattr(kbsync, "_merge", merge_then_other_publishes)
    monkeypatch.setattr(kbsync, "PUBLISH_TRIES", 1)
    _step(other, ["wiki/first.md"])
    (data / "kb" / "cases" / "mine.md").write_text("本沙箱导入的案例", encoding="utf-8")
    assert _once() == 0
    code, text, concl = _check(data / "kb", status_dir)
    assert code == 2 and "u0099 → v2" in text and "cases/mine.md" in text
    assert "问题出在:发布" in concl and "u0099" in concl and "自动再合并" in concl
    monkeypatch.setattr(kbsync, "_merge", real_merge)
    monkeypatch.setattr(kbsync, "PUBLISH_TRIES", 3)
    assert _once() == 0
    code, text, concl = _check(data / "kb", status_dir)
    assert "问题出在" not in concl and "导入环境这一侧没有问题" in concl and _nas(root, "cases/mine.md") == "本沙箱导入的案例"


def test_sync_check_explains_a_lost_receipt_and_it_recovers(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    (data / "kb" / "cases" / "c9.md").write_text("新案例", encoding="utf-8")
    real = rs.Client.upload

    def drop_reply(self, *a, **k):
        real(self, *a, **k)
        raise rs.StateError("读应答超时", brief="连不上状态服务")
    monkeypatch.setattr(rs.Client, "upload", drop_reply)
    assert _once() == 0
    code, text, concl = _check(data / "kb", status_dir)
    assert code == 2 and "连不上状态服务" in concl and "每分钟自动重试" in concl and "cases/c9.md" in text
    monkeypatch.setattr(rs.Client, "upload", real)
    assert _once() == 0
    code, _t, concl = _check(data / "kb", status_dir)
    assert "问题出在" not in concl and "都已发布(v1" in concl, "回执丢了的那次其实发上去了:合并时认出来,不重复、不冲突"
    assert "cases/c1.md" in concl or "大盘少的" in concl, "夹具里的 c1.md 不是合法案例:如实列在「大盘少的」里"


def test_sync_check_spots_a_stopped_sync_process(sandbox, status_dir):
    _root, data, _units, _up, _env = sandbox
    assert _once() == 0
    st = _status(status_dir)
    (status_dir / "kb-sync.json").write_text(json.dumps(dict(st, updated_at=time.time() - 1800)), encoding="utf-8")
    code, text, concl = _check(data / "kb", status_dir)
    assert code == 2 and "问题出在:后台同步服务" in concl and "30 分钟" in text


def test_sync_now_is_picked_up_at_once_and_reported(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import synccheck
    env = fuyao.agent_env(fuyao.read_env_file(fuyao.ROOT_ENV), "kb-import")
    assert env["GSDB_KB_SYNC_REQUEST"] == str(data / ".kb-sync-now")
    monkeypatch.setenv("GSDB_KB_SYNC_REQUEST", env["GSDB_KB_SYNC_REQUEST"])
    monkeypatch.setenv("GSDB_KB_SYNC_STATUS", str(status_dir / "kb-sync.json"))
    loop = fuyao._Loop(rs.Client(sandbox_base(root), (pathlib.Path(fuyao.TOKEN_FILE)).read_text().strip()),
                       "kb-import", (os.getuid(), os.getgid()), __import__("syncstatus").Status("kb-import", log=lambda m: None))
    loop.tick(time.time())                                 # 刚发过一轮:不到 60 秒不会再发
    (data / "kb" / "cases" / "now.md").write_text("马上要发的", encoding="utf-8")
    code, lines = synccheck.sync_now(timeout_s=30, sleep=lambda s: loop.tick(time.time()))
    assert code == 0 and "已发布 v1" in lines[0] and _nas(root, "cases/now.md") == "马上要发的"
    assert not (data / ".kb-sync-now").exists()


@pytest.mark.parametrize("shape", ["dir", "symlink"])
def test_a_request_that_is_not_a_plain_file_is_ignored_and_not_followed(sandbox, status_dir, tmp_path, shape):
    _root, data, _units, _up, _env = sandbox
    victim = tmp_path / "victim"
    victim.write_text("不能被删")
    req = data / ".kb-sync-now"
    if shape == "dir":
        req.mkdir()
    else:
        req.symlink_to(victim)
    loop = fuyao._Loop(None, "kb-import", (os.getuid(), os.getgid()), __import__("syncstatus").Status("kb-import"))
    assert loop._requested() is False
    assert victim.read_text() == "不能被删" and (req.is_dir() or req.is_symlink())


@pytest.fixture()
def diag(nas, monkeypatch):
    """一台诊断沙箱(只拉取)。"""
    root, base, tmp = nas
    data, run, var = tmp / "ddata", tmp / "drun", tmp / "dvar"
    data.mkdir()
    var.mkdir()
    for name, val in (("DATA", data), ("ME", data / "me"), ("KB", data / "kb"), ("RUN", run),
                      ("TOKEN_FILE", run / "sandbox-token"), ("ROOT_ENV", run / "root.env"),
                      ("AGENT_ENV", run / "agent.env"), ("VAR", var), ("KB_STATE", var / "kb-state.json"),
                      ("RESERVE", var / "disk-reserve")):
        monkeypatch.setattr(fuyao, name, str(val))
    import syncstatus
    monkeypatch.setattr(syncstatus, "DIR", str(tmp / "run-status"))
    up = {"v": False}
    monkeypatch.setattr(fuyao, "run_unit", lambda name, *a, **k: up.update(v=up["v"] or name == fuyao.UNIT_AGENT))
    monkeypatch.setattr(fuyao, "active", lambda name: up["v"])
    monkeypatch.setattr(fuyao, "healthy", lambda pw, timeout=3.0: up["v"])
    env = {"GSDB_USER_ID": "u1001", "GSDB_KIND": "runtime", "GSDB_SANDBOX_ID": "sbx-d",
           "GSDB_SANDBOX_TOKEN": sbxtoken.issue(KEY, "sbx-d", "u1001", "runtime"),
           "GSDB_STATE_URL": base, "GSDB_CREDPROXY_URL": "http://10.0.0.9:8091", "OPENCODE_SERVER_PASSWORD": "pw",
           "GSDB_AGENT_UID": str(OWNER[0]), "GSDB_AGENT_GID": str(OWNER[1]), "MODEL_ID": "m1"}
    (root / "users" / "u1001").mkdir(parents=True)
    assert fuyao.start(env) == 0
    yield root, data, base, tmp


def test_sync_check_on_the_diagnosis_side_shows_it_lagging_behind(diag, monkeypatch):
    root, data, base, tmp = diag
    status_dir = tmp / "run-status"
    imp = Box(base, tmp, "imp", "u0002")
    imp.pull()
    assert _once() == 0
    code, _t, concl = _check(data / "kb", status_dir, readonly=True, me="u1001")
    assert "问题出在" not in concl and "已同步到已发布的最新版 v0" in concl
    for i in range(3):
        _step(imp, ["cases/new%d.md" % i])
    monkeypatch.setattr(fuyao.rs, "kb_pull", lambda *a, **k: (_ for _ in ()).throw(
        rs.StateError("取文件中断", brief="从状态服务取文件时中断")))
    assert _once() == 0
    st = _status(status_dir)
    st["kb"] = dict(st["kb"], since=time.time() - 1500, last_ok_at=time.time() - 1500)    # 已经断了 25 分钟
    st["kb"]["server"] = dict(st["kb"]["server"], version=3)                              # 上一次看到的已发布那份
    (status_dir / "kb-sync.json").write_text(json.dumps(st), encoding="utf-8")
    code, text, concl = _check(data / "kb", status_dir, readonly=True, me="u1001")
    assert code == 2 and "落后已发布 3 个版本" in text
    assert "问题出在:拉取(共享知识库 → 本环境)" in concl and "从状态服务取文件时中断" in concl
    assert "发布记录" not in text, "诊断环境看不到是谁发布的"


# ---------------------------------------------------------------- v1.5.9:回执丢了不怪别人;连续被拒说清;等回包时照常报到

def _logs(monkeypatch):
    got = []
    monkeypatch.setattr(fuyao, "log", got.append)
    return got


def _health(status_dir):
    sys.path.insert(0, str(_ROOT / "agent"))
    from common.kb import syncstatus as reader
    return reader.health_lines(reader.load(str(status_dir / "kb-sync.json")))[0]


def test_a_lost_receipt_is_called_this_environments_own_publish_in_status_health_check_and_log(sandbox, status_dir,
                                                                                                monkeypatch):
    """2026-12-03 现场:发布等回包超时,服务端随后写成了 v9;下一轮 409、合并 —— 以前状态、日志都说「别的管理员先发布了」。"""
    root, data, _units, _up, _env = sandbox
    logs = _logs(monkeypatch)
    real = rs.Client.upload

    def drop_reply(self, *a, **k):
        real(self, *a, **k)                                  # 服务端写成了
        raise rs.StateError("读应答超时", brief="连不上状态服务")
    (data / "kb" / "cases" / "c9.md").write_text("新案例", encoding="utf-8")
    monkeypatch.setattr(rs.Client, "upload", drop_reply)
    assert _once() == 0
    monkeypatch.setattr(rs.Client, "upload", real)
    assert _once() == 0                                      # 本地没有别的改动:对齐到 v1 就完了
    kb = _status(status_dir)["kb"]
    assert kb["result"] == "unchanged" and kb["version"] == 1
    assert kb["merged_from"] == {"base": 0, "to": 1, "users": ["u2001"], "complete": True, "origin": "self"}
    assert "本环境上次发布其实已经成功(v1),只是没收到回执" in _health(status_dir)
    assert any("知识库已对齐到 v1,本地没有别的改动要发布(本环境上次发布其实已经成功(v1),只是没收到回执" in m for m in logs)
    # 再来一次,这回丢了回执之后又导入了新的:合并对齐、再把新的发出去
    (data / "kb" / "cases" / "c10.md").write_text("第二批", encoding="utf-8")
    monkeypatch.setattr(rs.Client, "upload", drop_reply)
    assert _once() == 0
    monkeypatch.setattr(rs.Client, "upload", real)
    (data / "kb" / "cases" / "c11.md").write_text("回执丢了之后又导入的", encoding="utf-8")
    assert _once() == 0
    kb = _status(status_dir)["kb"]
    assert kb["result"] == "merged" and kb["version"] == 3 and kb["merged_from"]["origin"] == "self"
    assert "已发布 v3(本环境上次发布其实已经成功(v2),只是没收到回执)" in _health(status_dir)
    assert _nas(root, "cases/c11.md") == "回执丢了之后又导入的" and not (root / "kb" / "inbox" / "sync-conflicts").exists()
    _code, text, _concl = _check(data / "kb", status_dir)
    assert "本环境上次发布其实已经成功(v2),只是没收到回执" in text
    for said in [text, _health(status_dir)] + logs:
        assert "别的管理员" not in said and "别人" not in said, said


def test_another_admins_publish_is_named_in_the_log_and_the_status(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    logs = _logs(monkeypatch)
    other = Box(sandbox_base(root), root.parent, "u0099", "u0099")
    other.pull()
    _step(other, ["wiki/w1.md"])
    (data / "kb" / "cases" / "mine.md").write_text("本沙箱导入的案例", encoding="utf-8")
    assert _once() == 0
    kb = _status(status_dir)["kb"]
    assert kb["result"] == "merged" and kb["merged_from"]["origin"] == "others" and kb["merged_from"]["users"] == ["u0099"]
    assert "先合并了别的管理员 u0099 发布的新内容(到 v1)" in _health(status_dir)
    assert any("先合并了 u0099 发布的新内容(到 v1)" in m for m in logs)


def test_rejected_round_after_round_stops_saying_nothing_needs_doing(sandbox, status_dir, monkeypatch):
    root, data, _units, _up, _env = sandbox
    other = Box(sandbox_base(root), root.parent, "u0099", "u0099")
    other.pull()
    real_merge = kbsync._merge

    def merge_then_other_publishes(*a, **k):                # 另一位一刻不停地发布:每次合并完,他又发了一版
        got = real_merge(*a, **k)
        _step(other, ["wiki/w%d.md" % time.time_ns()])
        return got
    monkeypatch.setattr(kbsync, "_merge", merge_then_other_publishes)
    monkeypatch.setattr(kbsync, "PUBLISH_TRIES", 1)
    _step(other, ["wiki/first.md"])
    (data / "kb" / "cases" / "mine.md").write_text("本沙箱导入的案例", encoding="utf-8")
    for n in range(1, 6):
        assert _once() == 0
        _code, _text, concl = _check(data / "kb", status_dir)
        if n < 5:
            assert "不用动手" in concl and "第 %d 轮" % n in concl
    kb = _status(status_dir)["kb"]
    assert kb["result"] == "stale" and kb["fails"] == 5 and "u0099 正在连续发布" in kb["error"]
    assert "发布连续 5 轮被拒" in concl and "自动合并没追上" in concl and "不用动手" not in concl
    assert "kb.py sync-now" in concl and "请他先停一下导入" in concl
    assert "⚠ 连续 5 轮发布被拒" in _health(status_dir)


def test_while_waiting_for_a_slow_publish_the_loop_keeps_reporting_in(sandbox, status_dir, monkeypatch):
    """发布等回包最多 10 分钟:期间照常报到、续独占(状态服务 90 秒没续就算过期)、刷新状态文件(5 分钟没动就算停了)。"""
    monkeypatch.setattr(fuyao, "TICK_S", 0.05)
    hellos = []
    real_hello = fuyao.rs.hello
    monkeypatch.setattr(fuyao.rs, "hello", lambda c: (hellos.append(1), real_hello(c))[1])
    seen = {}

    def slow_publish(*a, **k):
        before = _status(status_dir)["updated_at"]
        time.sleep(0.8)
        seen.update(hellos=len(hellos), fresher=_status(status_dir)["updated_at"] - before)
        return {"skipped": "unchanged", "pending": 0, "pending_files": []}
    monkeypatch.setattr(fuyao.rs, "kb_publish", slow_publish)
    monkeypatch.setattr(fuyao.rs, "kb_refresh", lambda *a, **k: {"skipped": "current"})
    assert _once() == 0
    assert seen["hellos"] >= 5 and seen["fresher"] > 0.3, seen


def test_the_publish_waits_longer_for_bigger_packages(nas, monkeypatch):
    assert kbsync.publish_timeout(0) == 300 and kbsync.publish_timeout(10 << 20) == 400
    assert kbsync.publish_timeout(1 << 30) == kbsync.PUBLISH_TIMEOUT_MAX_S == 600
    root, base, tmp = nas
    a = Box(base, tmp, "a", "u2001")
    a.pull()
    a.write("cases/a.md", "新案例")
    seen = []
    real = rs.Client.upload
    monkeypatch.setattr(rs.Client, "upload", lambda self, *x, **k: (seen.append(k.get("timeout_s")), real(self, *x, **k))[1])
    assert a.publish()["version"] == 1 and seen and 300 <= seen[0] < 301
