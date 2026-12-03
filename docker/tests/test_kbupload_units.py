"""界面上传的接收(docker/kbupload.py,经 clipd 的 /upload/*,导入环境 4095)。

要守的是:文件名去掉路径、只留安全字符;重名不覆盖、加序号;超限当场拒;写到一半的只是隐藏的 .part 临时文件,收满才出现
正式文件(0644,没有执行位,属主是本进程 = 导入环境里的智能体);收件目录路径上的符号链接、正式名字上预埋的链接、
被换掉的临时文件都带不走上传;剪藏关着(KB_CLIP_ORIGINS 为空)也照样收;Fuyao 沙箱里写到一半的不会被发布、
传完的随知识库发布回 NAS,沙箱重启拉知识库也不会删掉或盖掉它。
"""
import base64
import dataclasses
import errno
import http.client
import json
import os
import pathlib
import stat
import sys
import threading
import time

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import clipd  # noqa: E402
import fdtree  # noqa: E402
import kbupload as ku  # noqa: E402

DATA = (b"%PDF-1.7\n" + bytes(range(256)) * 300)[:70000]


def _rx(tmp_path, max_bytes=1 << 20, **kw) -> ku.Receiver:
    return ku.Receiver(tmp_path / "kb" / "inbox" / "uploads", max_bytes, log=lambda _m: None, free_margin=0, **kw)


def _send(rx, name, data, step=25000, user="u2001"):
    b = rx.begin(name, len(data), user)
    out = None
    for off in range(0, len(data), step):
        out = rx.piece(b["id"], off, data[off:off + step])
    return b, out


def _stages(inbox):
    return sorted(p.name for p in inbox.iterdir() if p.name.startswith(ku.STAGE_PREFIX))


# ---------------------------------------------------------------- 文件名

@pytest.mark.parametrize("raw, want", [
    (r"C:\fakepath\GaussDB 开发规范(2025版).docx", "GaussDB_开发规范_2025版.docx"),
    ("../../etc/passwd", "passwd"),
    ("/data/config/opencode/skills/gaussdb-kb/scripts/kb.py", "kb.py"),
    (".bashrc", "bashrc"),
    ("-rf .sh", "rf.sh"),
    ("a;rm -rf ~;b.md", "a_rm_-rf_b.md"),
    ("$(reboot).txt", "reboot.txt"),
    ("报告\u202egpj.exe", "报告_gpj.exe"),             # 方向控制符换掉,名字不会「看着是 .jpg」
    ("x.part", "x_part"),                                # .part 是临时文件的后缀
    ("...", "upload"),
    ("", "upload"),
    ("工单 导出.XLSX", "工单_导出.XLSX"),
])
def test_names_lose_their_path_and_keep_only_safe_characters(raw, want):
    assert ku.safe_name(raw) == want


def test_long_names_are_cut_by_bytes_but_keep_their_suffix():
    got = ku.safe_name("规" * 200 + ".pdf")
    assert got.endswith(".pdf") and len(got.encode("utf-8")) <= ku.NAME_MAX_BYTES


# ---------------------------------------------------------------- 完整上传

def test_an_upload_lands_whole_with_safe_permissions_and_the_sandbox_path(tmp_path):
    rx = _rx(tmp_path)
    b, out = _send(rx, "开发规范 v2.pdf", DATA)
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    assert b["name"] == "开发规范_v2.pdf" and b["piece_bytes"] == ku.PIECE_BYTES and b["max_bytes"] == 1 << 20
    assert out == {"done": True, "name": "开发规范_v2.pdf", "path": str(inbox / "开发规范_v2.pdf"), "bytes": len(DATA),
                   "renamed": False, "received": len(DATA)}
    f = inbox / "开发规范_v2.pdf"
    assert f.read_bytes() == DATA
    st = f.stat()
    assert stat.S_IMODE(st.st_mode) == 0o644, "0644:导入环境的智能体能读;没有执行位"
    assert st.st_uid == os.geteuid() and st.st_nlink == 1, "属主就是 clipd 的运行身份(导入环境里是 agent,uid 1000)"
    assert _stages(inbox) == [], "临时文件不留"


def test_until_the_last_piece_only_a_hidden_temporary_file_exists(tmp_path):
    rx = _rx(tmp_path)
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    b = rx.begin("a.pdf", len(DATA))
    assert rx.piece(b["id"], 0, DATA[:30000]) == {"received": 30000}
    assert not (inbox / "a.pdf").exists()
    (stage,) = _stages(inbox)
    assert fdtree.is_temporary(stage), "Fuyao 的知识库发布按 fdtree 的规则跳过 *.part:写到一半的不会被发布"
    assert stat.S_IMODE((inbox / stage).stat().st_mode) == 0o600
    out = rx.piece(b["id"], 30000, DATA[30000:])
    assert out["done"] and (inbox / "a.pdf").read_bytes() == DATA


def test_same_names_never_overwrite_and_get_a_number(tmp_path):
    rx = _rx(tmp_path)
    _send(rx, "工单.xlsx", b"first")
    _b, out = _send(rx, "工单.xlsx", b"second")
    _b, out3 = _send(rx, r"D:\x\工单.xlsx", b"third")
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    assert (inbox / "工单.xlsx").read_bytes() == b"first"
    assert out["name"] == "工单-1.xlsx" and out["renamed"] is True and (inbox / "工单-1.xlsx").read_bytes() == b"second"
    assert out3["name"] == "工单-2.xlsx"


def test_without_hard_links_the_rename_fallback_still_never_overwrites(tmp_path, monkeypatch):
    rx = _rx(tmp_path)
    _send(rx, "a.md", b"first")

    def no_link(*_a, **_k):
        raise OSError(errno.EPERM, "Operation not permitted")
    monkeypatch.setattr(ku.os, "link", no_link)
    _b, out = _send(rx, "a.md", b"second")
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    assert out["name"] == "a-1.md" and (inbox / "a.md").read_bytes() == b"first" and _stages(inbox) == []


# ---------------------------------------------------------------- 上限与拒收

def test_size_limits_and_bad_requests_are_refused_up_front(tmp_path):
    rx = _rx(tmp_path, max_bytes=1000)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.begin("big.pdf", 1001)
    assert ei.value.code == 413 and "KB_UPLOAD_MAX_MB" in str(ei.value)
    for name, size, code in (("e.pdf", 0, 400), ("", 1, 400), ("x", True, 400), ("x", "9", 400), ("x", -1, 400)):
        with pytest.raises(ku.UploadRejected) as ei:
            rx.begin(name, size)
        assert ei.value.code == code
    assert not (tmp_path / "kb" / "inbox" / "uploads").exists() or _stages(tmp_path / "kb" / "inbox" / "uploads") == []
    b = rx.begin("ok.md", 10)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.piece(b["id"], 0, b"x" * 11)
    assert ei.value.code == 400, "比声明的大小多"
    with pytest.raises(ku.UploadRejected):
        rx.piece("../../etc", 0, b"x")
    assert ku.max_mb("") == 512 and ku.max_mb("abc") == 512 and ku.max_mb("0") == 1 and ku.max_mb("99999") == 4096


def test_disk_space_and_concurrency_are_bounded(tmp_path):
    rx = ku.Receiver(tmp_path / "in", 1 << 20, log=lambda _m: None, free_margin=1 << 62)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.begin("a.pdf", 10)
    assert ei.value.code == 507 and "磁盘" in str(ei.value)
    rx = _rx(tmp_path)
    for i in range(ku.MAX_ACTIVE):
        rx.begin("f%d.md" % i, 10)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.begin("more.md", 10)
    assert ei.value.code == 429


def test_a_lost_reply_is_resumed_and_a_retried_last_piece_is_answered_again(tmp_path):
    rx = _rx(tmp_path)
    b = rx.begin("r.md", 10)
    rx.piece(b["id"], 0, b"01234")
    with pytest.raises(ku.UploadRejected) as ei:
        rx.piece(b["id"], 0, b"01234")                  # 上一片其实收下了,回包丢了,页面重发
    assert ei.value.code == 409 and ei.value.extra == {"received": 5}
    done = rx.piece(b["id"], 5, b"56789")
    assert rx.piece(b["id"], 5, b"56789") == done, "最后一片的回包丢了:重发照样回成功,不报「失效」"
    assert (tmp_path / "kb" / "inbox" / "uploads" / "r.md").read_bytes() == b"0123456789"


def test_idle_uploads_expire_and_only_old_foreign_temporaries_are_swept(tmp_path):
    clock = {"t": time.time()}
    rx = _rx(tmp_path, clock=lambda: clock["t"])
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    b = rx.begin("slow.md", 10)
    rx.piece(b["id"], 0, b"01234")
    other_new, other_old = inbox / ku.stage_name("a" * 32), inbox / ku.stage_name("b" * 32)
    other_new.write_bytes(b"x")                          # 另一位管理员的导入容器正在传(K8s 下 NAS 收件目录共用)
    other_old.write_bytes(b"x")
    old = time.time() - ku.ORPHAN_S - 60
    os.utime(other_old, (old, old))
    (inbox / "keep.md").write_bytes(b"x")
    clock["t"] += ku.IDLE_S + 1
    rx.begin("next.md", 10)                              # 每次开始新上传时顺手清理
    with pytest.raises(ku.UploadRejected) as ei:
        rx.piece(b["id"], 5, b"56789")
    assert ei.value.code == 409 and "失效" in str(ei.value)
    assert not (inbox / ku.stage_name(b["id"])).exists() and not other_old.exists()
    assert other_new.exists() and (inbox / "keep.md").exists(), "别人正在传的、正式文件都不动"


# ---------------------------------------------------------------- 只能写进收件目录

def test_a_symlinked_inbox_is_refused_and_nothing_lands_where_it_points(tmp_path):
    skills = tmp_path / "skills" / "gaussdb-kb" / "scripts"
    skills.mkdir(parents=True)
    (tmp_path / "kb" / "inbox").mkdir(parents=True)
    (tmp_path / "kb" / "inbox" / "uploads").symlink_to(skills)
    rx = _rx(tmp_path)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.begin("evil.py", 5)
    assert ei.value.code == 500 and "符号链接" in str(ei.value)
    assert list(skills.iterdir()) == []


def test_a_symlink_higher_up_the_path_is_refused_too(tmp_path):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "uploads").mkdir(parents=True)
    (tmp_path / "kb").mkdir()
    (tmp_path / "kb" / "inbox").symlink_to(elsewhere)
    with pytest.raises(ku.UploadRejected):
        _rx(tmp_path).begin("x.md", 5)
    assert list((elsewhere / "uploads").iterdir()) == []


def test_a_link_planted_on_the_final_name_is_left_alone(tmp_path):
    target = tmp_path / "victim.py"
    target.write_text("print('safe')\n")
    inbox = tmp_path / "kb" / "inbox" / "uploads"
    inbox.mkdir(parents=True)
    (inbox / "report.pdf").symlink_to(target)
    _b, out = _send(_rx(tmp_path), "report.pdf", b"payload")
    assert out["name"] == "report-1.pdf" and target.read_text() == "print('safe')\n"
    assert (inbox / "report.pdf").is_symlink()


@pytest.mark.parametrize("swap", ["symlink", "hardlink"])
def test_a_swapped_temporary_file_voids_the_upload(tmp_path, swap):
    victim = tmp_path / "kb" / "skill.py"
    rx = _rx(tmp_path)
    b = rx.begin("a.md", 10)
    victim.write_text("orig")
    rx.piece(b["id"], 0, b"01234")
    stage = tmp_path / "kb" / "inbox" / "uploads" / ku.stage_name(b["id"])
    stage.unlink()
    if swap == "symlink":
        stage.symlink_to(victim)
    else:
        os.link(victim, stage)
    with pytest.raises(ku.UploadRejected) as ei:
        rx.piece(b["id"], 5, b"56789")
    assert ei.value.code == 409 and victim.read_text() == "orig"


def test_the_inbox_follows_gsdb_kb_inbox_like_the_skill_does():
    assert ku.inbox_from({"GSDB_KB_DIR": "/data/kb"}) == pathlib.Path("/data/kb/inbox/uploads")
    assert ku.inbox_from({"GSDB_KB_INBOX": "/data/kb/inbox/uploads/../uploads"}) == pathlib.Path("/data/kb/inbox/uploads")
    assert ku.inbox_from({}) == pathlib.Path("/nas/kb/inbox/uploads")
    s = clipd.settings_from({"OPENCODE_SERVER_PASSWORD": "pw", "GSDB_KB_DIR": "/data/kb", "KB_UPLOAD_MAX_MB": "64"})
    assert s.inbox == pathlib.Path("/data/kb/inbox/uploads") and s.upload_max_bytes == 64 << 20 and s.origins == ()


def test_the_piece_cap_matches_the_gateway():
    sys.path.insert(0, str(_ROOT))
    from gateway import kbupload_pages
    assert kbupload_pages.PIECE_CAP == ku.PIECE_CAP and ku.PIECE_BYTES <= ku.PIECE_CAP


# ---------------------------------------------------------------- 经 clipd 的 HTTP 接口

AUTH = "Basic " + base64.b64encode(b"opencode:pw").decode()


@pytest.fixture()
def clip_off(tmp_path):
    """剪藏关着(KB_CLIP_ORIGINS 为空)的导入环境:上传照样要能用。"""
    s = dataclasses.replace(clipd.Settings(kb=tmp_path / "kb", origins=(), max_bytes=1 << 20, password="pw"),
                            inbox=tmp_path / "kb" / "inbox" / "uploads", upload_max_bytes=1 << 20)
    srv = clipd.make_server(s, 0, log=lambda _m: None,
                            receiver=ku.Receiver(s.inbox, s.upload_max_bytes, log=lambda _m: None, free_margin=0))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], s.inbox
    srv.shutdown()
    srv.server_close()


def _http(port, method, path, body=b"", auth=AUTH, length=None, ctype="application/octet-stream"):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.putrequest(method, path)
    c.putheader("Authorization", auth)
    c.putheader("Content-Type", ctype)
    c.putheader("Content-Length", str(len(body) if length is None else length))
    c.endheaders()
    if length is None and body:
        c.send(body)
    r = c.getresponse()
    out = (r.status, json.loads(r.read() or b"{}"))
    c.close()
    return out


def test_uploads_work_over_http_even_with_clipping_off(clip_off):
    port, inbox = clip_off
    assert _http(port, "POST", "/clip", json.dumps({"kind": "file"}).encode(), ctype="application/json")[0] == 403, \
        "剪藏确实关着"
    code, b = _http(port, "POST", "/upload/begin", json.dumps({"name": "规范.docx", "size": 6}).encode(),
                    ctype="application/json")
    assert code == 200 and b["name"] == "规范.docx"
    code, out = _http(port, "POST", "/upload/piece?id=%s&offset=0" % b["id"], b"abcdef")
    assert code == 200 and out["done"] and out["path"] == str(inbox / "规范.docx")
    assert (inbox / "规范.docx").read_bytes() == b"abcdef"


def test_http_refusals(clip_off):
    port, _inbox = clip_off
    begin = json.dumps({"name": "a.md", "size": 3}).encode()
    assert _http(port, "POST", "/upload/begin", begin, auth="Basic eA==", ctype="application/json")[0] == 401
    assert _http(port, "POST", "/upload/begin", b"[1]", ctype="application/json")[0] == 400
    code, out = _http(port, "POST", "/upload/piece?id=%s&offset=0" % ("a" * 32), length=ku.PIECE_CAP + 1)
    assert code == 413, "超过单片上限的请求体不读就拒"
    code, out = _http(port, "POST", "/upload/piece?id=%s&offset=x" % ("a" * 32), b"x")
    assert code == 400
    code, out = _http(port, "POST", "/upload/piece?id=%s&offset=0" % ("a" * 32), b"x")
    assert code == 409 and "失效" in out["error"]
    code, out = _http(port, "POST", "/upload/begin", json.dumps({"name": "a.md", "size": 2 << 20}).encode(),
                      ctype="application/json")
    assert code == 413 and "上限" in out["error"]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request("GET", "/healthz")
    assert json.loads(c.getresponse().read()) == {"ok": True, "enabled": False, "upload": True}
    c.close()


# ---------------------------------------------------------------- Fuyao:沙箱里的收件目录与知识库发布 / 拉取

def test_fuyao_publish_skips_half_uploads_and_restart_pulls_keep_finished_ones(tmp_path):
    """导入沙箱的知识库是本地副本:传完的随发布回 NAS;写到一半的不发布;沙箱重启拉知识库不删、不盖本地上传。"""
    import remotesync as rs
    import sbxtoken
    import statesvc
    nas = tmp_path / "nas"
    (nas / "kb" / "cases").mkdir(parents=True)
    (nas / "kb" / "cases" / "c1.md").write_text("案例一")
    key = b"c" * 32
    svc = statesvc.Service(str(nas), key, log=lambda _m: None)
    srv = statesvc.ThreadingHTTPServer(("127.0.0.1", 0), statesvc.handler(svc))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = rs.Client("http://127.0.0.1:%d" % srv.server_address[1], sbxtoken.issue(key, "sbx-i", "u2001", "kb-import"))
        local, state = tmp_path / "sbx" / "kb", str(tmp_path / "sbx" / "kb-state.json")
        rs.kb_pull(c, str(local), state, writable_by=(os.getuid(), os.getgid()))
        rx = ku.Receiver(local / "inbox" / "uploads", 1 << 20, log=lambda _m: None, free_margin=0)
        b = rx.begin("规范.pdf", len(DATA))
        rx.piece(b["id"], 0, DATA[:1000])
        assert rs.kb_publish(c, str(local), state)["skipped"] == "unchanged", "写到一半的不发布"
        rx.piece(b["id"], 1000, DATA[1000:])
        out = rs.kb_publish(c, str(local), state)
        assert out["published"] == 1 and (nas / "kb" / "inbox" / "uploads" / "规范.pdf").read_bytes() == DATA
        assert (nas / "kb" / "cases" / "c1.md").exists(), "发布不会删掉 NAS 上别的东西"
        # 再传一个,发布被锁住(正在导入)跳过;这时沙箱重启,启动器照常拉一次知识库
        _send(rx, "工单.xlsx", b"tickets")
        (local / rs.KB_LOCK).write_text("busy")
        got = rs.kb_publish(c, str(local), state)
        assert (got["skipped"], got["pending"]) == ("locked", 1)
        (local / rs.KB_LOCK).unlink()
        pulled = rs.kb_pull(c, str(local), state, writable_by=(os.getuid(), os.getgid()))
        assert pulled["removed"] == 0 and pulled["fetched"] == 0
        assert (local / "inbox" / "uploads" / "工单.xlsx").read_bytes() == b"tickets", "没发布的本地上传不被删"
        assert (local / "inbox" / "uploads" / "规范.pdf").read_bytes() == DATA, "已发布的不被拉取盖掉"
        assert rs.kb_publish(c, str(local), state)["published"] == 1, "重拉之后,没发布的上传照样发布(1.5.7)"
        assert (nas / "kb" / "inbox" / "uploads" / "工单.xlsx").read_bytes() == b"tickets"
    finally:
        srv.shutdown()
        srv.server_close()
