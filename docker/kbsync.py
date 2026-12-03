"""知识库在沙箱与状态服务之间的同步(Fuyao 运行模式;2026-12-02 从 remotesync 拆出并加固)。

诊断沙箱:按清单增量拉只读副本(官方文档集打在模板里,不拉;收件目录不拉)。
导入沙箱:在本地导入,库没有被锁住(agent/common/kb/lock.py 的 .lock)时把改动整体发布。
服务端版本比手上的新(409:别的管理员先发布了,或者自己上一次的发布其实成功了、只是回包丢了)时**先合并再发布**,
本地改动一个不丢(规则见 _merge 上面);导入沙箱重启再拉知识库也走同一套合并,不覆盖、不吞掉本地还没发布的改动。
现场(2026-12-02,鲲鹏沙箱):第一个案例发布之后再也发不出去,大盘停在「案例 1、条款 0」—— 409 之后永远 409、
回包丢了之后永远 409、文件名不是 UTF-8 时每一轮都崩,都在这里收口(docker/tests/test_kbsync_units.py)。

本模块以 root 运行,读写的是 agent 能改的目录 —— 一律经 fdtree 按描述符、不跟随链接。
"""
from __future__ import annotations

import contextlib
import fcntl
import http.client
import json
import os
import stat
import tarfile
import tempfile
import time
from typing import Dict, Iterator, List, Optional, Set, Tuple

import fdtree
import treetar
from remotesync import (HDR_KB_BASE, KB_DOCSETS, KB_LOCK, KB_LOCK_STALE_S, MAX_FILE, PATHS_PER_REQUEST, TMP_DIR,
                        Client, StateError, _chown_tree, _read_json, _write_json)

KB_CONFLICTS = "inbox/sync-conflicts"     # 两边都改过的文件:服务端那份另存在这里(随发布进 NAS;诊断环境不拉 inbox)
PUBLISH_TRIES = 3                         # 409 → 合并 → 再发,最多这么多轮(别的管理员正连着发布时)
PUBLISH_LOCK = "kb-publish.lock"          # 本机进程间互斥:后台同步与收尾(fuyao-stop)不能同时发布,共用一份同步记录
SYNC_LOCK_OWNER = "知识库同步(合并服务端的新内容)"
# kb.py index 重新生成的东西(agent/common/kb/layers.py 的 L0_FILE / GENERATED_MARK、indexer 的 index/,测试核对一致):
# 两位管理员都会重写,合并时没有「谁的对」—— 内容文件并齐之后重建一次索引才对。两边都改了就留本地的、不另存副本,
# 并标记「要重建索引」(kb.py health 提示;索引按内容哈希增量,重建只算缺的)
L0_FILE = "L0-总索引.md"
GENERATED_MARK = "> 由 `kb.py index` 生成,勿手工编辑"
# 发布时等状态服务回包的上限(v1.5.9):以前是客户端统一的 120 秒。2026-12-03 现场客户端 15:19:32 超时,服务端
# 15:20:30 才写完 v9 —— 回包丢了,下一轮 409、合并才对齐。服务端收完包之后还要清理(以前连 docsets/ 都逐个走一遍)、
# 写版本;这里按包的大小放宽:至少 5 分钟,每 MB 再加 10 秒,最多 10 分钟。等待期间同步进程照常报到、续独占
# (fuyao._Loop 的心跳),状态文件也照常刷新,不会被当成「同步进程停了」。
PUBLISH_TIMEOUT_MIN_S = 300.0
PUBLISH_TIMEOUT_PER_MB_S = 10.0
PUBLISH_TIMEOUT_MAX_S = 600.0


def publish_timeout(size: int) -> float:
    """发布包 size 字节时等回包的上限(秒)。"""
    return min(PUBLISH_TIMEOUT_MAX_S, PUBLISH_TIMEOUT_MIN_S + PUBLISH_TIMEOUT_PER_MB_S * max(0, size) / (1 << 20))


def _publishers(server: dict, base: int, upto: int) -> dict:
    """服务端 base 之后到 upto 的这几版各是谁发布的(状态服务的发布记录,只有导入环境拿得到)。
    → {"base", "to", "users": 发布者工号(去重、按版本先后), "complete": 每一版都查得到};调用方据此说清是本人
    (上次发布其实成功了、只是没收到回执)还是别的管理员先发布了。"""
    by_v: Dict[int, str] = {}
    for r in server.get("recent") or []:
        try:
            by_v[int(r.get("v"))] = str(r.get("user") or "")
        except (TypeError, ValueError):
            continue
    users = [by_v.get(v, "") for v in range(base + 1, upto + 1)]
    return {"base": base, "to": upto, "users": list(dict.fromkeys(u for u in users if u)),
            "complete": bool(users) and all(users)}


# -- 知识库 -------------------------------------------------------------------------------------------
# 同步记录(state_path,root 0600):{"version": 手上那份对应的服务端版本, "server": 上次同步时服务端的清单,
#   "local": 上次同步时本地的清单(基线), "published_at": 服务端最近一次发布的时刻,
#   "reindex_since": 合并 / 恢复进来别人内容的时刻(本地检索索引比它旧就该重建)}。本地相对基线的差 = 还没发布的改动。

def _kb_skip(rel: str) -> bool:
    return rel in (KB_LOCK, ".kb-version", ".kb-publish-log")


def _kb_skip_dir(rel: str) -> bool:
    return rel == KB_DOCSETS


def _utf8(rel: str) -> bool:
    try:
        rel.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _local(kfd: int) -> Tuple[Dict[str, List[int]], List[str]]:
    """本地知识库(不含官方文档集)→ ({相对路径: [大小, 修改时间纳秒]}, 名字不是 UTF-8 的文件)。
    后者发不出去(发布清单是 JSON):跳过并报告 —— 2026-12-02 之前它会让每一轮发布都崩溃、重启、再崩溃。"""
    m = treetar.manifest(kfd, skip=_kb_skip, skip_dir=_kb_skip_dir)
    bad = sorted(rel for rel in m if not _utf8(rel))
    return {rel: v for rel, v in m.items() if _utf8(rel)}, bad


PENDING_LIST = 50                         # 状态文件里最多列这么多个没发布的文件(kb.py sync-check 照列,其余只给个数)


def _server_summary(man: dict) -> dict:
    """服务端那份(已发布的)摘要:版本、发布时刻、各顶层目录的文件数、最近几次发布(工号、版本;只有导入环境拿得到)。"""
    counts: Dict[str, int] = {}
    for rel in man.get("files") or {}:
        top = rel.split("/", 1)[0] if "/" in rel else "."
        counts[top] = counts.get(top, 0) + 1
    recent = [{"v": d.get("v"), "user": d.get("user"), "at": d.get("at")} for d in (man.get("recent") or [])
              if isinstance(d, dict)]
    return {"version": man.get("version", 0), "published_at": man.get("published_at"), "counts": counts, "recent": recent}


def _pending_list(changed: List[str], removed: List[str]) -> List[str]:
    return (changed + ["%s(删除)" % r for r in removed])[:PENDING_LIST]


def _diff(cur: Dict[str, List[int]], base: Dict[str, List[int]]) -> Tuple[List[str], List[str]]:
    changed = sorted(rel for rel, m in cur.items() if base.get(rel) != m)
    removed = sorted(rel for rel in base if rel not in cur and not rel.startswith(KB_DOCSETS + "/") and _utf8(rel))
    return changed, removed


def kb_locked(kb_dir: str, now: Optional[float] = None) -> bool:
    try:
        st = os.lstat(os.path.join(kb_dir, KB_LOCK))
    except FileNotFoundError:
        return False
    return (time.time() if now is None else now) - st.st_mtime < KB_LOCK_STALE_S


def kb_pending(kb_dir: str, state_path: str) -> int:
    """本地还没发布出去的改动(改过 / 新加 / 删掉的文件数)。没有同步记录时返回 0。"""
    return kb_pending_list(kb_dir, state_path)[0]


def kb_pending_list(kb_dir: str, state_path: str) -> Tuple[int, List[str]]:
    """(没发布的改动数, 前 PENDING_LIST 个文件)。没有同步记录时 (0, [])。"""
    state = _read_json(state_path)
    if "local" not in state or not os.path.isdir(kb_dir):
        return 0, []
    kfd = fdtree.open_root(kb_dir)
    try:
        cur, _bad = _local(kfd)
    finally:
        os.close(kfd)
    changed, removed = _diff(cur, state.get("local") or {})
    return len(changed) + len(removed), _pending_list(changed, removed)


@contextlib.contextmanager
def _publish_lock(state_path: str, wait_s: float = 0.0) -> Iterator[bool]:
    """本机进程间互斥(flock,本地盘):后台同步与收尾同时发布会共用、互相踩同一份同步记录。拿不到 → False。"""
    path = os.path.join(os.path.dirname(os.path.abspath(state_path)), PUBLISH_LOCK)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        deadline = time.time() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    yield False
                    return
                time.sleep(0.5)
        yield True
    finally:
        os.close(fd)                                  # 关掉即释放


@contextlib.contextmanager
def _kb_write_lock(kfd: int) -> Iterator[bool]:
    """合并要往本地知识库里写:占住 <kb>/.lock(与 agent/common/kb/lock.py 同一个约定:O_EXCL 建出来就是拿到,
    过了 10 分钟的视为持有者已死、接管)。占着的时候导入命令会说「知识库正被写入,请稍后再试」。拿不到 → False。"""
    payload = json.dumps({"owner": SYNC_LOCK_OWNER, "ts": time.time()}).encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = None
    for _ in range(2):
        try:
            fd = os.open(KB_LOCK, flags, 0o644, dir_fd=kfd)
            break
        except FileExistsError:
            try:
                st = os.stat(KB_LOCK, dir_fd=kfd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if time.time() - st.st_mtime < KB_LOCK_STALE_S:
                break
            try:
                os.unlink(KB_LOCK, dir_fd=kfd)           # 过期的锁:持有者已死
            except FileNotFoundError:
                pass
    if fd is None:
        yield False
        return
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    try:
        yield True
    finally:
        try:
            os.unlink(KB_LOCK, dir_fd=kfd)
        except FileNotFoundError:
            pass


def _manifest(client: Client) -> dict:
    code, man = client.get_json("/v1/kb/manifest")
    if code != 200:
        raise StateError("状态服务知识库清单回了 %d" % code, brief="状态服务返回 %d" % code)
    return man


def _fetch(client: Client, paths: List[str], dest_fd: int, writable: bool, errors: List[str]) -> Set[str]:
    """按清单从状态服务取文件,解到 dest。单个文件写不进去的记进 errors、跳过(一个坏文件不让整批作废、
    每一轮都卡在同一处)。返回写成了的相对路径。"""
    written: Set[str] = set()

    def failed(name: str, exc: OSError) -> None:
        errors.append("%s:%s" % (name, exc.strerror or exc))

    for i in range(0, len(paths), PATHS_PER_REQUEST):
        data = json.dumps({"paths": paths[i:i + PATHS_PER_REQUEST]}).encode("utf-8")
        conn, resp = client._open("POST", "/v1/kb/files", body=data,
                                  headers={"Content-Type": "application/json"}, length=len(data))
        try:
            if resp.status != 200:
                raise StateError("状态服务取知识库文件回了 %d" % resp.status, brief="状态服务返回 %d" % resp.status)
            try:
                res = treetar.unpack(resp, dest_fd, allowed_top=lambda t: True, max_file=MAX_FILE, max_total=1 << 40,
                                     file_mode=0o600 if writable else 0o644, dir_mode=0o700 if writable else 0o755,
                                     on_error=failed)
            except (tarfile.TarError, treetar.TarRejected, EOFError, OSError, http.client.HTTPException) as exc:
                raise StateError("知识库文件包没收全:%s" % exc, brief="从状态服务取文件时中断") from exc
            written |= res.written
        finally:
            conn.close()
    return written


def _unlink_all(kfd: int, rels: List[str], errors: List[str]) -> List[str]:
    """逐个删(不跟随链接);删不掉的记进 errors 并返回,下一轮再试。"""
    left = []
    for rel in rels:
        parent, _s, name = rel.rpartition("/")
        try:
            pfd = fdtree.open_path(kfd, parent, create=False)
            if pfd is not None:
                try:
                    fdtree.unlink(pfd, name)
                finally:
                    os.close(pfd)
        except OSError as exc:
            errors.append("删 %s:%s" % (rel, exc.strerror or exc))
            left.append(rel)
    return left


def kb_pull(client: Client, kb_dir: str, state_path: str, writable_by: Optional[Tuple[int, int]] = None) -> dict:
    """诊断环境:按清单增量拉只读副本(本地没人改,以服务端为准)。
    导入环境(writable_by 给了,拉下来的交给那个用户):第一次(还没有同步记录)整份拉;之后(沙箱重启、启动器重跑)
    走 _merge —— 不盖掉、不吞掉本地还没发布出去的改动。"""
    state = _read_json(state_path)
    if writable_by is not None and "local" in state:
        return _merge(client, kb_dir, state_path, writable_by)
    man = _manifest(client)
    server = state.get("server") or {}
    files = man.get("files") or {}
    need = sorted(rel for rel, m in files.items() if server.get(rel) != m)
    gone = sorted(rel for rel in server if rel not in files)
    os.makedirs(kb_dir, mode=0o755, exist_ok=True)
    errors: List[str] = []
    kfd = fdtree.open_root(kb_dir)
    try:
        got = _fetch(client, need, kfd, writable_by is not None, errors)
        left = _unlink_all(kfd, gone, errors)
        local, _bad = _local(kfd)
    finally:
        os.close(kfd)
    if writable_by is not None and (got or gone):
        _chown_tree(kb_dir, *writable_by)
    # 没写成 / 没删成的不记成「已同步」:下一轮还算没拉,再试
    record = {rel: m for rel, m in files.items() if rel in got or rel not in need}
    record.update({rel: server[rel] for rel in left})
    _write_json(state_path, {"version": man.get("version", 0), "server": record, "local": local,
                             "published_at": man.get("published_at")})
    return {"version": man.get("version", 0), "fetched": len(got), "removed": len(gone) - len(left),
            "failed": len(need) - len(got) + len(left), "errors": errors[:5], "published_at": man.get("published_at"),
            "server": _server_summary(man)}


def _publish_once(client: Client, kfd: int, state_path: str) -> dict:
    state = _read_json(state_path)
    cur, bad = _local(kfd)
    changed, removed = _diff(cur, state.get("local") or {})
    extra = {"skipped_names": len(bad)} if bad else {}
    if not changed and not removed:
        return dict(extra, skipped="unchanged", pending=0, pending_files=[])
    tmpdir = os.path.join(os.path.dirname(state_path), TMP_DIR)
    os.makedirs(tmpdir, mode=0o700, exist_ok=True)
    fd, tar_path = tempfile.mkstemp(dir=tmpdir, suffix=".tar.gz")
    os.close(fd)
    try:
        with tarfile.open(tar_path, "w:gz", compresslevel=1) as tar:
            treetar.add_meta(tar, "publish.json", {"keep": sorted(cur)})
            treetar.pack(tar, kfd, "", only=set(changed), skip=_kb_skip, skip_dir=_kb_skip_dir)
        code, out = client.upload("POST", "/v1/kb/publish", tar_path,
                                  headers={HDR_KB_BASE: str(state.get("version", 0))},
                                  timeout_s=publish_timeout(os.path.getsize(tar_path)))
    finally:
        os.unlink(tar_path)
    if code == 409:
        return dict(extra, stale=True, server_version=out.get("version"), pending=len(changed) + len(removed),
                    pending_files=_pending_list(changed, removed))
    if code != 200:
        raise StateError("状态服务发布知识库回了 %d:%s" % (code, out.get("error")), brief="状态服务返回 %d" % code)
    c2, man = client.get_json("/v1/kb/manifest")
    _write_json(state_path, {"version": out["version"], "server": (man.get("files") or {}) if c2 == 200 else {},
                             "local": cur, "published_at": man.get("published_at") if c2 == 200 else time.time(),
                             "reindex_since": state.get("reindex_since")})
    done = dict(extra, version=out["version"], published=len(changed), removed=len(removed), pending=0, pending_files=[])
    return dict(done, server=_server_summary(man)) if c2 == 200 else done


def kb_publish(client: Client, kb_dir: str, state_path: str, owner: Optional[Tuple[int, int]] = None,
               wait_s: float = 0.0) -> dict:
    """导入环境:把本地知识库相对上次同步的改动整体发布。
    {"version", "published", "removed"}:发布了;{"skipped": "unchanged" | "locked"(正在导入)| "busy"(本机另一个进程
    正在发布)};{"stale": True}:合并了 PUBLISH_TRIES 轮仍晚一步(别的管理员正连着发布),下一轮再来。
    409 时先 _merge 再发;合并过另带 merged(轮数)、conflicts(两边都改过的文件)与 conflict_dir。owner:合并时拉下来的
    文件交给谁(导入环境里是 agent)。wait_s:等本机另一个发布进程多久(收尾时要等,后台同步不等)。"""
    with _publish_lock(state_path, wait_s) as got:
        if not got:
            return {"skipped": "busy"}
        if kb_locked(kb_dir):
            n, files = kb_pending_list(kb_dir, state_path)
            return {"skipped": "locked", "pending": n, "pending_files": files}
        base0 = int(_read_json(state_path).get("version") or 0)
        merges: List[dict] = []
        out: dict = {}
        for _ in range(PUBLISH_TRIES):
            kfd = fdtree.open_root(kb_dir)
            try:
                out = _publish_once(client, kfd, state_path)
            finally:
                os.close(kfd)
            if not out.get("stale"):
                break
            m = _merge(client, kb_dir, state_path, owner)
            if m.get("skipped"):                      # 导入命令刚占住了库:不合并,下一轮再说
                out = {"skipped": "locked", "pending": out.get("pending", 0), "pending_files": out.get("pending_files", [])}
                break
            merges.append(m)
        if merges:
            out = dict(out, merged=len(merges), conflicts=[c for m in merges for c in m["conflicts"]],
                       conflict_dir=next((m["conflict_dir"] for m in merges if m["conflict_dir"]), ""),
                       errors=[e for m in merges for e in m["errors"]][:5],
                       reindex=any(m.get("reindex") for m in merges))
            if "server" not in out:
                out = dict(out, server=merges[-1]["server"])     # 合并时看到的服务端那份(谁先发布到了 vN)
        if out.get("stale"):
            try:                                          # 仍晚一步:再看一眼服务端,说得出是谁发布到了第几版
                out = dict(out, server=_server_summary(_manifest(client)))
            except StateError:
                pass
        if merges or out.get("stale"):
            # 合并进来的(或仍晚一步时服务端已到的)那几版是谁发布的:全是本人 = 上次发布其实成功了、只是没收到回执
            upto = int(((out.get("server") or {}).get("version") if out.get("stale") else merges[-1]["version"]) or 0)
            out = dict(out, merged_from=_publishers(out.get("server") or {}, base0, upto))
        return _with_reindex(out, state_path)


def _with_reindex(out: dict, state_path: str) -> dict:
    """结果里带上这一轮之后手上的版本(at_version)与要重建索引的时刻(有的话)。"""
    state = _read_json(state_path)
    extra = {"at_version": state.get("version", 0)}
    if state.get("reindex_since"):
        extra["reindex_since"] = state["reindex_since"]
    return dict(out, **extra)


def kb_refresh(client: Client, kb_dir: str, state_path: str, owner: Optional[Tuple[int, int]] = None) -> dict:
    """导入环境本地没有待发布的改动时,把别人发布的新内容并进来(每位管理员看到的知识库不越走越远)。
    服务端版本没变 → {"skipped": "current"};库被导入命令占着 → {"skipped": "locked"};否则同 _merge 的结果。"""
    with _publish_lock(state_path) as got:
        if not got:
            return {"skipped": "busy"}
        if kb_locked(kb_dir):
            return {"skipped": "locked"}
        man = _manifest(client)
        base0 = int(_read_json(state_path).get("version") or 0)
        if int(man.get("version") or 0) == base0:
            return {"skipped": "current", "version": man.get("version", 0), "server": _server_summary(man)}
        out = _merge(client, kb_dir, state_path, owner, man=man)
        if not out.get("skipped"):
            out = dict(out, merged_from=_publishers(out.get("server") or {}, base0, int(out.get("version") or 0)))
        return _with_reindex(out, state_path)


# -- 合并:服务端比手上的新时,把服务端的改动并进本地,本地改动保留 --------------------------------------------
# 规则(「本地」= 这台导入沙箱上次同步之后的改动,「服务端」= 上次同步之后别人发布的改动):
#   只有服务端改了               → 用服务端的(覆盖本地那份,本地没动过它)
#   只有服务端删了               → 本地也删
#   两边都改了 / 本地删了服务端改了 → **本地优先**(这台沙箱刚导入、validate 过);服务端那份另存到
#                                   inbox/sync-conflicts/<时间>-v<版本>/<原路径>,随下一次发布进 NAS,两份都不丢
#   服务端删了、本地改了         → 保留本地(下一次发布重新带上)
# 两边内容其实一样(自己上一次的发布成功了、只是回包丢了)不算冲突。

def _derived(kfd: int, rel: str) -> bool:
    """kb.py index 生成的文件:index/ 下全部、L0、带生成标记的专题页(topics/ 下手写的 .md 与 _taxonomy.yaml 不算)。"""
    if rel == L0_FILE or rel.startswith("index/"):
        return True
    if not (rel.startswith("topics/") and rel.endswith(".md") and rel.count("/") == 1):
        return False
    tfd = fdtree.open_path(kfd, "topics", create=False)
    if tfd is None:
        return False
    try:
        head = fdtree.read_small(tfd, rel[len("topics/"):], limit=1 << 20) or b""
    except OSError:
        return False
    finally:
        os.close(tfd)
    return GENERATED_MARK.encode("utf-8") in head[:2048]


def _probably_ours(srv_meta: List[int], cur_meta: List[int]) -> bool:
    """服务端那份就是本地这份(自己发上去的):大小相同、修改时间差在 2 毫秒内(发布包里的时间是浮点秒)。"""
    return srv_meta[0] == cur_meta[0] and abs(srv_meta[1] - cur_meta[1]) <= 2_000_000


def _same_content(kfd: int, cfd: int, rel: str) -> bool:
    parent, _s, name = rel.rpartition("/")
    fds: List[int] = []
    try:
        for root in (kfd, cfd):
            pfd = fdtree.open_path(root, parent, create=False)
            if pfd is None:
                return False
            try:
                fds.append(fdtree._open_regular(pfd, name, None)[0])
            finally:
                os.close(pfd)
        a, b = fds
        while True:
            x, y = os.read(a, 1 << 20), os.read(b, 1 << 20)
            if x != y:
                return False
            if not x:
                return True
    except OSError:
        return False
    finally:
        for fd in fds:
            os.close(fd)


def _rmdirs(parent_fd: int, name: str) -> None:
    """自底向上删空目录(不跟随链接);不空的留着。"""
    try:
        sub = fdtree.open_dir(parent_fd, name)
    except OSError:
        return
    if sub is None:
        return
    try:
        for n in fdtree.listdir(sub):
            try:
                if stat.S_ISDIR(os.stat(n, dir_fd=sub, follow_symlinks=False).st_mode):
                    _rmdirs(sub, n)
            except OSError:
                pass
    finally:
        os.close(sub)
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError:
        pass


def _keep_server_copies(client: Client, kfd: int, cur: Dict[str, List[int]], srv: Dict[str, List[int]],
                        clash: List[str], ver: int, errors: List[str]) -> Tuple[Set[str], List[str], str]:
    """两边都动过的文件:服务端那份取到冲突目录里,内容与本地一样的不算冲突。→ (一样的, 真冲突, 冲突目录)。
    服务端那份没取全就整轮作罢(StateError):本地优先发布出去会把它盖掉,而它还没存下来。"""
    same = {rel for rel in clash if rel in cur and _probably_ours(srv[rel], cur[rel])}
    # 索引产物:按「本地优先」发布本地的,不另存服务端那份(没用 —— 内容并齐后重建一次索引才对)
    derived = {rel for rel in clash if rel in cur and rel not in same and _derived(kfd, rel)}
    rest = [rel for rel in clash if rel not in same and rel not in derived]
    if not rest:
        return same, [], ""
    stamp = "%s-v%d" % (time.strftime("%Y%m%d-%H%M%S"), ver)
    cdir = "%s/%s" % (KB_CONFLICTS, stamp)
    cfd = fdtree.open_path(kfd, cdir, create=True, mode=0o700)
    errs: List[str] = []
    try:
        got = _fetch(client, rest, cfd, True, errs)
        if set(rest) - got:
            raise StateError("两边都改过的文件,服务端那份没取全(%s),这一轮不发布" % "; ".join(errs[:3]),
                             brief="取冲突文件的服务端版本失败")
        conflicts = []
        for rel in rest:
            if _same_content(kfd, cfd, rel):
                same.add(rel)
                _unlink_all(cfd, [rel], errs)
            else:
                conflicts.append(rel)
    finally:
        os.close(cfd)
        errors.extend(errs)
    if not conflicts:
        cfd2 = fdtree.open_path(kfd, KB_CONFLICTS, create=False)
        if cfd2 is not None:
            try:
                _rmdirs(cfd2, stamp)
            finally:
                os.close(cfd2)
        return same, [], ""
    return same, conflicts, cdir


def _merge(client: Client, kb_dir: str, state_path: str, owner: Optional[Tuple[int, int]],
           man: Optional[dict] = None) -> dict:
    """把服务端在上次同步之后的改动并进本地(规则见上),更新同步记录:版本对齐服务端、本地改动仍算没发布。
    库被导入命令占着时不动 → {"skipped": "locked"}。"""
    man = man if man is not None else _manifest(client)
    os.makedirs(kb_dir, mode=0o755, exist_ok=True)
    kfd = fdtree.open_root(kb_dir)
    try:
        with _kb_write_lock(kfd) as got:
            if not got:
                return {"skipped": "locked"}
            out = _merge_locked(client, kfd, state_path, man)
    finally:
        os.close(kfd)
    if owner is not None and (out["fetched"] or out["conflicts"]):
        _chown_tree(kb_dir, *owner)
    return out


def _merge_locked(client: Client, kfd: int, state_path: str, man: dict) -> dict:
    state = _read_json(state_path)
    srv0, base = state.get("server") or {}, state.get("local") or {}
    srv, ver = man.get("files") or {}, int(man.get("version") or 0)
    cur, _bad = _local(kfd)
    mine = {rel for rel, m in cur.items() if base.get(rel) != m}
    mine_gone = {rel for rel in base if rel not in cur and not rel.startswith(KB_DOCSETS + "/")}
    theirs = {rel for rel, m in srv.items() if srv0.get(rel) != m}
    theirs_gone = {rel for rel in srv0 if rel not in srv}
    clash = sorted(theirs & (mine | mine_gone))
    take = sorted(theirs - mine - mine_gone)
    drop = sorted(rel for rel in theirs_gone if rel in cur and rel not in mine)
    errors: List[str] = []
    same, conflicts, cdir = _keep_server_copies(client, kfd, cur, srv, clash, ver, errors)
    derived_clash = any(_derived(kfd, rel) for rel in clash if rel in cur)
    got = _fetch(client, take, kfd, True, errors)
    left = _unlink_all(kfd, drop, errors)
    after, _bad = _local(kfd)
    base_new: Dict[str, List[int]] = {}
    for rel, m in after.items():
        if cdir and rel.startswith(cdir + "/"):
            continue                                  # 冲突副本是新文件:下一次发布带上,进 NAS
        if rel in mine and rel not in same:
            if rel in base:
                base_new[rel] = base[rel]             # 仍算本地改动
            continue
        base_new[rel] = m
    for rel in mine_gone:
        if rel in srv:
            base_new[rel] = srv[rel]                  # 本地删掉的:下一次发布把删除带上
    record = {rel: m for rel, m in srv.items() if rel not in take or rel in got}
    record.update({rel: srv0[rel] for rel in left if rel in srv0})
    content_in = any(not _derived(kfd, rel) for rel in list(got) + [r for r in drop if r not in left])
    reindex = bool(content_in or derived_clash)
    _write_json(state_path, {"version": ver, "server": record, "local": base_new, "published_at": man.get("published_at"),
                             "reindex_since": time.time() if reindex else state.get("reindex_since")})
    # 别人发布的内容文件进来(或删掉)了、或两边都重建过索引:本地的索引不再覆盖全部内容,要重建一次(reindex)
    return {"version": ver, "fetched": len(got), "removed": len(drop) - len(left), "kept_local": len(mine | mine_gone),
            "conflicts": conflicts, "conflict_dir": cdir, "errors": errors[:5],
            "reindex": reindex, "server": _server_summary(man)}


# -- 救回旧沙箱里没发布的改动(scripts/fuyao-kb-rescue-save.py 存的包)-------------------------------------------
# 现场(2026-12-02):旧导入沙箱每一轮发布都 409,升级前先在旧沙箱里把「本地相对上次同步的改动」存成包(那边有精确的
# 同步记录);升级后在本人的新导入沙箱里按与 _merge 相同的规则并进来,后台同步随后照常发布:
#   包里改过 / 新加的文件:服务端在旧沙箱上次同步之后也改过 → 服务端那份另存到冲突目录,用包里的(本地优先);否则直接用包里的
#   包里删掉的文件:服务端没再改过 → 删;改过 → 另存后删(本地优先)
#   索引产物(L0、生成的专题页、index/)不恢复:内容并齐后重建一次索引,结果里 reindex=True
# 不直接把旧沙箱的整个目录拷回来:经 tar 一来一回修改时间的纳秒丢了,按「大小 + 修改时间」比,所有文件都会被当成本地改过,
# 旧版本会把别人更新过的文件盖掉。

RESCUE_SCHEMA = 1


def restore_bundle(kb_dir: str, state_path: str, bundle: str, owner: Optional[Tuple[int, int]] = None,
                   wait_s: float = 120.0) -> dict:
    meta, files = _read_bundle(bundle)
    with _publish_lock(state_path, wait_s) as got:
        if not got:
            raise StateError("后台同步正在发布,等了 %d 秒还没完,稍后再试" % wait_s, brief="后台同步正忙")
        srv = _read_json(state_path).get("server") or {}
        base = meta.get("server_base") or {}
        kfd = fdtree.open_root(kb_dir)
        try:
            with _kb_write_lock(kfd) as locked:
                if not locked:
                    raise StateError("知识库正被导入命令占着,导完再恢复", brief="知识库正在导入")
                out = _apply_bundle(kfd, meta, files, srv, base)
        finally:
            os.close(kfd)
        _write_json(state_path, dict(_read_json(state_path), reindex_since=time.time()))
    if owner is not None:
        _chown_tree(kb_dir, *owner)
    return out


def _read_bundle(bundle: str) -> Tuple[dict, Dict[str, bytes]]:
    meta: dict = {}
    files: Dict[str, bytes] = {}
    with tarfile.open(bundle, "r:*") as tar:
        for m in tar:
            if not m.isreg():
                continue
            if m.name == "rescue.json":
                meta = json.loads(tar.extractfile(m).read())
            elif m.name.startswith("changed/"):
                rel = m.name[len("changed/"):]
                fdtree._split(rel)                       # 越界路径直接抛 ValueError
                if rel == L0_FILE or rel.startswith("index/"):
                    continue                             # 索引产物不恢复,也不读进内存(向量库可能很大)
                files[rel] = tar.extractfile(m).read()
    if meta.get("schema") != RESCUE_SCHEMA:
        raise StateError("不是 fuyao-kb-rescue-save.py 存的包(或版本不认识):%s" % bundle, brief="恢复包看不懂")
    return meta, files


def _is_generated(rel: str, data: Optional[bytes]) -> bool:
    if rel == L0_FILE or rel.startswith("index/"):
        return True
    return (rel.startswith("topics/") and rel.endswith(".md") and rel.count("/") == 1
            and data is not None and GENERATED_MARK.encode("utf-8") in data[:2048])


def _write_rel(kfd: int, rel: str, data: bytes) -> None:
    parent, _s, name = rel.rpartition("/")
    pfd = fdtree.open_path(kfd, parent, create=True, mode=0o700)

    def chunks(out: int) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(out, view):]
    try:
        fdtree._write_atomic(pfd, name, chunks, 0o600)
    finally:
        os.close(pfd)


def _apply_bundle(kfd: int, meta: dict, files: Dict[str, bytes], srv: dict, base: dict) -> dict:
    cdir = "%s/%s-rescue-v%s" % (KB_CONFLICTS, time.strftime("%Y%m%d-%H%M%S"), meta.get("version"))
    conflicts: List[str] = []
    applied = deleted = skipped_derived = 0

    def keep_server_copy(rel: str) -> None:
        """本地现有的这份(= 新沙箱拉到的服务端版本)拷到冲突目录。"""
        parent, _s, name = rel.rpartition("/")
        pfd = fdtree.open_path(kfd, parent, create=False)
        if pfd is None:
            return
        dfd = fdtree.open_path(kfd, "/".join(x for x in (cdir, parent) if x), create=True, mode=0o700)
        try:
            fdtree.copy_file(pfd, name, dfd, name, only_if_changed=False, mode=0o600)
            conflicts.append(rel)
        except FileNotFoundError:
            pass
        finally:
            os.close(pfd)
            os.close(dfd)

    for rel in meta.get("changed") or []:
        data = files.get(rel)
        if data is None or _is_generated(rel, data):
            skipped_derived += 1
            continue
        if rel in srv and srv.get(rel) != base.get(rel):
            keep_server_copy(rel)                    # 别人在旧沙箱上次同步之后也改过
        _write_rel(kfd, rel, data)
        applied += 1
    for rel in meta.get("deleted") or []:
        if rel not in srv or _is_generated(rel, None):
            continue
        if srv.get(rel) != base.get(rel):
            keep_server_copy(rel)
        if not _unlink_all(kfd, [rel], []):
            deleted += 1
    return {"applied": applied, "deleted": deleted, "skipped_derived": skipped_derived, "conflicts": conflicts,
            "conflict_dir": cdir if conflicts else "", "reindex": True, "version": meta.get("version")}
