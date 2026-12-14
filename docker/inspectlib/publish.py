"""整目录原子发布、只增不改、本地待补发区(设计 §2.4)。

  1. 先在 <根>/.staging/<名字>/ 写完全部文件,逐个 fsync,目录也 fsync;
  2. 再把整个文件夹 rename 到 <根>/<日期>/<名字>/(日期目录不存在先建)。
扫描方看到子文件夹出现,就代表文件全部写好了;点开头的 .staging 扫描方忽略。
目标已存在就不动(只增不改):同一会话重复落盘只会得到「已存在」。

本地待补发区用同一套布局(<待补发根>/<日期>/<名字>/),NAS 恢复后整目录拷过去再按同样的方式发布,发布成功才删本地那份。
"""
from __future__ import annotations

import os
import pathlib
import shutil
import time
from typing import Callable, Iterator, List, Optional

from .assemble import Archive

STAGING = ".staging"
RETRIES = 3
RETRY_SLEEP_S = (1.0, 2.0)
PUBLISHED, EXISTS = "published", "exists"

Writer = Callable[[pathlib.Path], None]


def _fsync_dir(path: pathlib.Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_file(path: pathlib.Path, data: bytes) -> None:
    with open(path, "xb") as f:          # x:绝不覆盖
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(path, 0o644)


def _copy_tree(src: Optional[pathlib.Path], dest: pathlib.Path) -> None:
    """普通文件逐个拷贝并 fsync;符号链接与特殊文件不拷(台账里不该有,有也不跟出去)。"""
    dest.mkdir(mode=0o755)
    if src is None or not src.is_dir():
        _fsync_dir(dest)
        return
    for item in sorted(src.iterdir()):
        if item.is_symlink():
            continue
        if item.is_dir():
            _copy_tree(item, dest / item.name)
        elif item.is_file():
            _write_file(dest / item.name, item.read_bytes())
    _fsync_dir(dest)


def archive_writer(archive: Archive) -> Writer:
    def write(dest: pathlib.Path) -> None:
        dest.mkdir(mode=0o755)
        for name, data in archive.files.items():
            _write_file(dest / name, data)
        _copy_tree(archive.ledger, dest / "ledger")
        _fsync_dir(dest)
    return write


def tree_writer(src: pathlib.Path) -> Writer:
    """把待补发区里一份完整的文件夹原样写过去。"""
    def write(dest: pathlib.Path) -> None:
        _copy_tree(src, dest)
    return write


def publish(root: pathlib.Path, folder: str, writer: Writer) -> str:
    """原子发布一个文件夹 → published / exists。写失败抛 OSError(staging 里的半截留到下次同名发布时清掉)。"""
    day, name = folder.split("/", 1)
    target = root / day / name
    if target.exists():
        return EXISTS
    staging = root / STAGING / name
    if staging.exists():
        shutil.rmtree(staging)                # 上次写到一半(进程被杀、NAS 断开)留下的
    staging.parent.mkdir(parents=True, exist_ok=True)
    writer(staging)
    _fsync_dir(staging.parent)
    (root / day).mkdir(mode=0o755, exist_ok=True)
    if target.exists():                       # 写的这段时间里别的线程已发布
        shutil.rmtree(staging)
        return EXISTS
    os.rename(staging, target)
    _fsync_dir(root / day)
    return PUBLISHED


def publish_with_retry(root: pathlib.Path, folder: str, writer: Writer,
                       sleep: Callable[[float], None] = time.sleep) -> str:
    """写 NAS:失败重试,共 RETRIES 次;最后一次的错误原样抛出。"""
    for attempt in range(RETRIES):
        try:
            return publish(root, folder, writer)
        except OSError:
            if attempt == RETRIES - 1:
                raise
            sleep(RETRY_SLEEP_S[min(attempt, len(RETRY_SLEEP_S) - 1)])
    raise OSError("不可达")                   # pragma: no cover  循环必然返回或抛出


def exists(root: pathlib.Path, folder: str) -> bool:
    return (root / folder).is_dir()


def pending_folders(root: pathlib.Path) -> Iterator[str]:
    """待补发区里写完整的文件夹(<日期>/<名字>),按日期与名字排序;.staging 里的半截不算。"""
    if not root.is_dir():
        return
    for day in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for item in sorted(p for p in day.iterdir() if p.is_dir()):
            yield "%s/%s" % (day.name, item.name)


def flush_pending(pending: pathlib.Path, nas: pathlib.Path, log: Callable[[str], None]) -> List[str]:
    """把待补发区逐个发布到 NAS,成功(或 NAS 上已有)才删本地那份。返回补发成功的文件夹;遇到写失败就停下等下一轮。"""
    done: List[str] = []
    for folder in list(pending_folders(pending)):
        src = pending / folder
        try:
            state = publish(nas, folder, tree_writer(src))
        except OSError as exc:
            log("补发暂停:写 NAS 失败(%s),本地仍积压 %d 份" % (exc, count_pending(pending)))
            break
        shutil.rmtree(src)
        day = src.parent
        if not any(day.iterdir()):
            day.rmdir()
        done.append(folder)
        log("补发完成:%s(%s)" % (folder, "NAS 上已有,未改动" if state == EXISTS else "已发布"))
    return done


def count_pending(pending: pathlib.Path) -> int:
    return sum(1 for _ in pending_folders(pending))
