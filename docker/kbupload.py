"""知识库导入环境的「界面上传」接收(2026-12-01,v1.5.6):clipd 的 /upload/*,导入容器 / 导入沙箱的 4095 端口。

管理员在网关的上传页(/kb-import/upload)选文件 → 网关按工号转到本人导入环境的这个端口 → 文件落进收件目录
($GSDB_KB_INBOX,默认 <kb>/inbox/uploads)。K8s 模式下收件目录在 NAS 上;Fuyao 模式下在沙箱本地盘(/data/kb/…),
由沙箱的知识库发布带回 NAS(与剪藏批次同一条路)。

**分片**:网关单请求上限 64 MB,上游的统一认证 / WAF 也可能限请求体,所以一个文件拆成若干片按顺序传:
    POST /upload/begin                  {"name": 原文件名, "size": 字节数} → {"id", "name", "piece_bytes", "max_bytes"}
    POST /upload/piece?id=<id>&offset=<已收字节>   请求体是这一片的原始字节
         → {"received"};收满时当场完成 → {"done": true, "name", "path", "bytes", "renamed"}
分片位置对不上(上一片其实已经收下、只是回包丢了)回 409 并带 received,上传页从那里接着传。

**安全**:
- 文件名去掉路径,只留字母、数字(含中文)与「_ - .」,其余换成 _;不许以 . 或 - 开头;重名不覆盖,加 -1、-2 序号;
- 收件目录从 / 起逐级**不跟随符号链接**打开:模型在知识库里埋一个指向技能目录的链接,也带不走上传;
- 写到一半的是收件目录里的隐藏文件 `.upload-<id>.part`(fdtree 把 *.part 当临时文件,Fuyao 的知识库发布两个方向都不搬),
  收满才用硬链接(不覆盖)挂到正式名字上,正式名字下不会出现写了一半的文件;文件权限 0644,**没有执行位**;
- 单个文件上限 KB_UPLOAD_MAX_MB(默认 512 MB),写完磁盘还要剩 1 GB;同时进行的上传最多 4 个,闲置 30 分钟作废。
本进程以 agent(uid 1000)运行,写出的文件属主就是导入环境里的智能体,读、删都不受限。纯标准库。
"""
from __future__ import annotations

import errno
import os
import pathlib
import re
import secrets
import stat
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Callable, Dict, Iterator, Mapping, Optional

import fdtree

DEFAULT_MAX_MB, MAX_MB_CEILING = 512, 4096     # 上限 4 GB:Fuyao 的状态服务单个文件最多收 4 GB(statesvc.MAX_FILE)
PIECE_BYTES = 8 << 20                          # 建议的分片大小:远小于网关的 64 MB,上游设了请求体上限也多半放得过
PIECE_CAP = 16 << 20                           # 单片硬上限(网关 gateway/kbupload.py 用同一个数)
FREE_MARGIN = 1 << 30                          # 写完之后磁盘至少还要剩这么多:沙箱本地盘约 7.7 GB,对话库也在上面
MAX_ACTIVE = 4
IDLE_S = 30 * 60                               # 这么久没有新分片的上传作废
ORPHAN_S = 2 * 3600                            # 别的进程留下的临时文件(容器重启、别的管理员的导入容器)过了这么久才清
FINISHED_KEEP = 64                             # 记住最近完成的上传:最后一片的回包丢了,重发时照样回成功
NAME_MAX_BYTES = 180                           # 文件系统名字上限 255 字节,给重名序号与临时前缀留出余地
FILE_MODE, DIR_MODE, STAGE_MODE = 0o644, 0o755, 0o600
STAGE_PREFIX, STAGE_SUFFIX = ".upload-", ".part"
FALLBACK_NAME = "upload"
_ID_RE = re.compile(r"[0-9a-f]{32}")
_KEEP_CHARS = frozenset("_-.")
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_STAGE_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | _CLOEXEC
_O_STAGE = os.O_WRONLY | os.O_NOFOLLOW | _CLOEXEC
# 文件系统不支持硬链接时(部分 NAS)link 报这些:退回「锁内先查同名、再改名」
_NO_HARDLINK = frozenset(e for e in (errno.EPERM, errno.ENOSYS, errno.EXDEV, errno.EMLINK,
                                     getattr(errno, "ENOTSUP", None), getattr(errno, "EOPNOTSUPP", None)) if e)


class UploadRejected(Exception):
    """不收:带 HTTP 状态码与说给用户听的原因;extra 原样放进回包(如 received)。"""

    def __init__(self, code: int, message: str, **extra: object):
        super().__init__(message)
        self.code = code
        self.extra = dict(extra)


@dataclass(frozen=True)
class Upload:
    id: str
    name: str            # 清洗后的名字;收满时重名再加序号
    size: int
    received: int
    dev: int
    ino: int
    touched: float
    user: str = ""


def max_mb(raw: str) -> int:
    try:
        n = int((raw or "").strip() or DEFAULT_MAX_MB)
    except ValueError:
        return DEFAULT_MAX_MB
    return min(max(n, 1), MAX_MB_CEILING)


def inbox_from(env: Mapping[str, str]) -> pathlib.Path:
    """与 agent/common/kb/inbox.py 同一规则:$GSDB_KB_INBOX,没设就是 <kb>/inbox/uploads。"""
    raw = env.get("GSDB_KB_INBOX") or os.path.join(env.get("GSDB_KB_DIR") or "/nas/kb", "inbox", "uploads")
    return pathlib.Path(os.path.normpath(os.path.abspath(raw)))


def safe_name(raw: object) -> str:
    """原文件名 → 收件目录里的名字。只留字母、数字(含中文)与「_ - .」,命令里不用加引号也不会断开。"""
    name = unicodedata.normalize("NFC", str(raw or "").replace("\\", "/").rsplit("/", 1)[-1])
    name = "".join(ch if ch in _KEEP_CHARS or unicodedata.category(ch)[0] in "LN" else "_" for ch in name)
    name = re.sub(r"\.{2,}", ".", re.sub(r"_{2,}", "_", name)).lstrip("._-")
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    stem, ext = stem.strip("_-.") or FALLBACK_NAME, ext.strip("_-")[:16]
    if ext.lower() == STAGE_SUFFIX[1:]:             # 以 .part 结尾会被当成写了一半的临时文件
        stem, ext = stem + "_" + ext, ""
    tail = ("." + ext) if ext else ""
    while len((stem + tail).encode("utf-8")) > NAME_MAX_BYTES and len(stem) > 1:
        stem = stem[:-1]
    return stem + tail


def candidates(name: str, limit: int = 999) -> Iterator[str]:
    """name、stem-1.ext、stem-2.ext……(与 kb.py 给重名文件编号的写法一致)。"""
    yield name
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    for n in range(1, limit + 1):
        yield "%s-%d%s" % (stem, n, ("." + ext) if ext else "")


def stage_name(upload_id: str) -> str:
    return STAGE_PREFIX + upload_id + STAGE_SUFFIX


def _is_stage(name: str) -> bool:
    return (name.startswith(STAGE_PREFIX) and name.endswith(STAGE_SUFFIX)
            and bool(_ID_RE.fullmatch(name[len(STAGE_PREFIX):-len(STAGE_SUFFIX)])))


def open_inbox(path: pathlib.Path) -> int:
    """从 / 起逐级打开收件目录,每一级都不跟随符号链接;缺的目录建出来。返回目录描述符(调用方关闭)。"""
    cur = os.open("/", os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        for part in path.parts[1:]:
            try:
                nxt = fdtree.open_dir(cur, part)
                if nxt is None:
                    try:
                        os.mkdir(part, DIR_MODE, dir_fd=cur)
                    except FileExistsError:
                        pass
                    nxt = fdtree.open_dir(cur, part)
            except fdtree.UnsafePath:
                raise UploadRejected(500, "收件目录 %s 的路径上有符号链接或不是目录,为安全起见不往里写:"
                                          "请在导入环境里删掉那个链接(或请平台检查 GSDB_KB_INBOX)" % path) from None
            if nxt is None:
                raise UploadRejected(500, "收件目录 %s 建不出来" % path)
            os.close(cur)
            cur = nxt
        return cur
    except BaseException:
        os.close(cur)
        raise


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _exists(dir_fd: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


class Receiver:
    """一个导入环境一个(clipd 进程里)。进行中的上传记在内存里:容器重启后旧的作废,用户重传即可。"""

    def __init__(self, inbox: pathlib.Path, max_bytes: int, log: Callable[[str], None] = print,
                 clock: Callable[[], float] = time.time, free_margin: int = FREE_MARGIN):
        self.inbox = pathlib.Path(inbox)
        self.max_bytes = max_bytes
        self.log, self.clock, self.free_margin = log, clock, free_margin
        self._lock = threading.Lock()
        self._active: Dict[str, Upload] = {}
        self._finished: Dict[str, Dict[str, object]] = {}

    # -- 开始 -------------------------------------------------------------------------------------

    def begin(self, raw_name: object, size: object, user: str = "") -> Dict[str, object]:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise UploadRejected(400, "没有文件名")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise UploadRejected(400, "文件大小不对")
        if size == 0:
            raise UploadRejected(400, "%s 是空文件(文件夹请逐个选里面的文件)" % raw_name[:200])
        if size > self.max_bytes:
            raise UploadRejected(413, "%s 有 %s,超过单个文件 %s 的上限:请拆分或压缩后再传(上限由平台在 agent-config 的 "
                                      "KB_UPLOAD_MAX_MB 设置)" % (raw_name[:200], _mb(size), _mb(self.max_bytes)))
        name = safe_name(raw_name)
        dfd = open_inbox(self.inbox)
        try:
            with self._lock:
                self._expire(dfd)
                if len(self._active) >= MAX_ACTIVE:
                    raise UploadRejected(429, "已有 %d 个文件正在上传:等它们传完再传" % MAX_ACTIVE)
                pending = sum(u.size - u.received for u in self._active.values())
                self._check_space(dfd, size + pending)
                upload_id = secrets.token_hex(16)
                fd = os.open(stage_name(upload_id), _O_STAGE_NEW, STAGE_MODE, dir_fd=dfd)
                try:
                    st = os.fstat(fd)
                finally:
                    os.close(fd)
                self._active[upload_id] = Upload(upload_id, name, size, 0, st.st_dev, st.st_ino, self.clock(), user)
        finally:
            os.close(dfd)
        return {"id": upload_id, "name": name, "piece_bytes": PIECE_BYTES, "max_bytes": self.max_bytes}

    def _check_space(self, dfd: int, need: int) -> None:
        st = os.fstatvfs(dfd)
        free = st.f_bavail * st.f_frsize
        if free - need < self.free_margin:
            raise UploadRejected(507, "收件目录所在的磁盘只剩 %s,放不下这个文件(还要给对话记录等留 %s):"
                                      "请先清理收件目录里处理完的文件(kb.py inbox-clean)" % (_mb(free), _mb(self.free_margin)))

    # -- 分片 -------------------------------------------------------------------------------------

    def piece(self, upload_id: str, offset: int, data: bytes) -> Dict[str, object]:
        if not _ID_RE.fullmatch(upload_id or ""):
            raise UploadRejected(400, "上传编号不对")
        if not data or len(data) > PIECE_CAP:
            raise UploadRejected(400, "分片大小不对")
        with self._lock:
            if upload_id in self._finished:
                return dict(self._finished[upload_id])          # 最后一片其实已经收下,只是回包丢了
            up = self._active.get(upload_id)
            if up is None:
                raise UploadRejected(409, "这次上传已经失效(闲置超过 %d 分钟,或导入环境重启过):请重新上传这个文件"
                                          % (IDLE_S // 60))
            if offset != up.received:
                raise UploadRejected(409, "分片位置对不上(已收 %d 字节)" % up.received, received=up.received)
            if up.received + len(data) > up.size:
                raise UploadRejected(400, "收到的内容比文件声明的大小多")
            dfd = open_inbox(self.inbox)
            try:
                received = self._append(dfd, up, data)
                if received < up.size:
                    self._active[upload_id] = replace(up, received=received, touched=self.clock())
                    return {"received": received}
                final = self._publish(dfd, up)
            finally:
                os.close(dfd)
            del self._active[upload_id]
            out = {"done": True, "name": final, "path": str(self.inbox / final), "bytes": up.size,
                   "renamed": final != up.name, "received": up.size}
            self._remember(upload_id, out)
        self.log("上传:%s → %s(%d 字节)" % (up.user or "?", out["path"], up.size))
        return out

    def _append(self, dfd: int, up: Upload, data: bytes) -> int:
        try:
            fd = os.open(stage_name(up.id), _O_STAGE, dir_fd=dfd)
        except OSError:
            self._drop(dfd, up.id)
            raise UploadRejected(409, "上传中的临时文件不见了(收件目录被清理过?):请重新上传这个文件") from None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or (st.st_dev, st.st_ino) != (up.dev, up.ino) or st.st_nlink != 1:
                self._drop(dfd, up.id)
                raise UploadRejected(409, "上传中的临时文件被改动过,这次上传作废:请重新上传这个文件")
            os.ftruncate(fd, up.received)                 # 上一片写到一半断了的残余
            os.lseek(fd, up.received, os.SEEK_SET)
            try:
                _write_all(fd, data)
            except OSError as exc:
                os.ftruncate(fd, up.received)
                if exc.errno == errno.ENOSPC:
                    raise UploadRejected(507, "收件目录所在的磁盘写满了:请先清理收件目录里处理完的文件") from None
                raise
            received = up.received + len(data)
            if received == up.size:
                os.fchmod(fd, FILE_MODE)                  # 0644:没有执行位
                os.fsync(fd)
            return received
        finally:
            os.close(fd)

    def _publish(self, dfd: int, up: Upload) -> str:
        """临时文件挂到正式名字上,**不覆盖**已有文件。"""
        stage = stage_name(up.id)
        for cand in candidates(up.name):
            try:
                os.link(stage, cand, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
            except FileExistsError:
                continue
            except OSError as exc:
                if exc.errno not in _NO_HARDLINK:
                    raise
                if _exists(dfd, cand):                    # 不支持硬链接:锁内先查、再改名(本进程内串行)
                    continue
                os.rename(stage, cand, src_dir_fd=dfd, dst_dir_fd=dfd)
                return cand
            os.unlink(stage, dir_fd=dfd)
            return cand
        raise UploadRejected(409, "收件目录里叫 %s 的文件太多了:请先清理收件目录" % up.name)

    # -- 清理 -------------------------------------------------------------------------------------

    def _remember(self, upload_id: str, out: Dict[str, object]) -> None:
        self._finished = dict(list(self._finished.items())[-(FINISHED_KEEP - 1):], **{upload_id: out})

    def _drop(self, dfd: int, upload_id: str) -> None:
        self._active.pop(upload_id, None)
        try:
            os.unlink(stage_name(upload_id), dir_fd=dfd)
        except OSError:
            pass

    def _expire(self, dfd: int) -> None:
        """闲置太久的上传作废;别的进程留下、很久没动过的临时文件删掉(只删 .upload-<编号>.part 这种名字)。"""
        now = self.clock()
        for up in [u for u in self._active.values() if now - u.touched > IDLE_S]:
            self.log("上传:%s 闲置超过 %d 分钟,作废" % (up.name, IDLE_S // 60))
            self._drop(dfd, up.id)
        for name in fdtree.listdir(dfd):
            if not _is_stage(name) or name[len(STAGE_PREFIX):-len(STAGE_SUFFIX)] in self._active:
                continue
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                if time.time() - st.st_mtime > ORPHAN_S:          # 文件时间是墙上时间
                    os.unlink(name, dir_fd=dfd)
            except OSError:
                pass


def _mb(n: int) -> str:
    return "%.1f MB" % (n / 1048576.0) if n < (1 << 30) else "%.2f GB" % (n / float(1 << 30))
