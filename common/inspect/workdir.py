"""巡检工作目录与会话信息(对接约定 1、2)。

工作目录:$INSPECT_WORK/<opencode 会话 ID>/(INSPECT_WORK 默认 /var/lib/gsdb/inspect,由 entrypoint 导出),里面:
  trigger.json   触发原文,原样(原文本身是 JSON 就逐字写;是一句话就写成 JSON 字符串,内容不变)
  state.json     编排各轮之间的状态(级别、七槽、核实结论、查不了的部分……),也给落盘守护进程组装 report.json
  status.json    与正文末尾状态注释同内容(status.py)
  ledger/        证据台账主文件与首诊明细的副本(每次台账更新后重新拷一份:台账是整文件原子替换,硬链会指向旧版本)
被拒、繁忙时也建目录并写 status.json,落盘守护进程据此保证「每次触发有且只有一个文件夹」。

会话信息由插件 inspect-turn.js 注入 INSPECT_SESSION_ID / INSPECT_SESSION_TITLE / INSPECT_SESSION_CREATED_MS;
本地直接跑没有这些变量时,自生成会话号、取当前时刻。
"""
from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import secrets
import shutil
import tempfile
import time
from typing import Any, Mapping, Optional

ENV_WORK = "INSPECT_WORK"
DEFAULT_WORK = "/var/lib/gsdb/inspect"
ENV_SESSION_ID = "INSPECT_SESSION_ID"
ENV_SESSION_TITLE = "INSPECT_SESSION_TITLE"
ENV_SESSION_CREATED_MS = "INSPECT_SESSION_CREATED_MS"
ENV_TRIGGER_TEXT = "INSPECT_TRIGGER_TEXT"      # 插件转来的用户消息原文(有它时以它为准,模型抄写走样也不影响 trigger.json)

TRIGGER_FILE = "trigger.json"
STATE_FILE = "state.json"
STATUS_FILE = "status.json"
LEDGER_DIR = "ledger"
FILE_MODE = 0o640              # 落盘守护进程按同组读取
DIR_MODE = 0o750
LOCAL_PREFIX = "ses_local_"
_SESSION_RE = re.compile(r"^[A-Za-z0-9_\-]{4,128}$")
MAX_TITLE_CHARS = 200


@dataclasses.dataclass(frozen=True)
class SessionInfo:
    id: str
    title: str
    created_ms: int
    local: bool = False        # True:没有插件注入,会话号自生成

    @property
    def created_s(self) -> float:
        return self.created_ms / 1000.0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def session_info(env: Mapping[str, str] = os.environ, now_ms: Optional[int] = None) -> SessionInfo:
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    sid = str(env.get(ENV_SESSION_ID) or "").strip()
    title = str(env.get(ENV_SESSION_TITLE) or "").strip()[:MAX_TITLE_CHARS]
    created = _created_ms(env.get(ENV_SESSION_CREATED_MS), now_ms)
    if sid and _SESSION_RE.match(sid):
        return SessionInfo(sid, title, created)
    return SessionInfo(LOCAL_PREFIX + secrets.token_hex(6), title, created, local=True)


def _created_ms(raw: Any, now_ms: int) -> int:
    """会话创建时刻:取不到、不是正整数或晚于此刻时按此刻(计时宁可从晚处算,不让时限提前到期)。"""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return now_ms
    return value if 0 < value <= now_ms else now_ms


def work_root(env: Mapping[str, str] = os.environ) -> pathlib.Path:
    return pathlib.Path(str(env.get(ENV_WORK) or DEFAULT_WORK))


def work_dir(root: pathlib.Path, session_id: str) -> pathlib.Path:
    if not _SESSION_RE.match(session_id or ""):
        raise ValueError("会话号不合法")
    return pathlib.Path(root) / session_id


def ensure(work: pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(work)
    path.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    return path


def write_text(path: pathlib.Path, content: str) -> pathlib.Path:
    """原子写:同目录临时文件 fsync 后 rename,落盘守护进程读不到半截。"""
    target = pathlib.Path(path)
    target.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s." % target.name, dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return target


def write_json(path: pathlib.Path, data: Any) -> pathlib.Path:
    return write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def read_json(path: pathlib.Path) -> Optional[Any]:
    """读不到(不存在)返回 None;存在但坏了抛 ValueError,调用方决定怎么降级(不静默当成没有)。"""
    target = pathlib.Path(path)
    if not target.is_file():
        return None
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("%s 不是合法的 JSON:%s" % (target.name, exc)) from exc


def trigger_payload(raw: str) -> str:
    """trigger.json 的内容:原文是 JSON 就逐字保存;是一句话就保存成 JSON 字符串(内容不变,文件仍是合法 JSON)。"""
    try:
        json.loads(raw)
        return raw if raw.endswith("\n") else raw + "\n"
    except (json.JSONDecodeError, TypeError):
        return json.dumps(raw, ensure_ascii=False) + "\n"


def save_trigger(work: pathlib.Path, raw: str) -> pathlib.Path:
    """trigger.json 只写一次:同一会话重复 start 时保留第一次的原文。"""
    path = pathlib.Path(work) / TRIGGER_FILE
    if path.exists():
        return path
    return write_text(path, trigger_payload(raw))


def load_state(work: pathlib.Path) -> dict:
    data = read_json(pathlib.Path(work) / STATE_FILE)
    return dict(data) if isinstance(data, Mapping) else {}


def save_state(work: pathlib.Path, state: Mapping[str, Any]) -> pathlib.Path:
    return write_json(pathlib.Path(work) / STATE_FILE, dict(state))


def updated_state(work: pathlib.Path, **changes: Any) -> dict:
    """读出 state.json,合入改动,写回并返回新的状态(不改调用方手里的旧字典)。"""
    state = {**load_state(work), **changes}
    save_state(work, state)
    return state


def copy_ledger(work: pathlib.Path, ledger_file: str, detail_file: str = "") -> int:
    """把台账主文件(与首诊明细)拷进 ledger/。返回拷成功的文件数;源文件不在就跳过并如实返回 0。"""
    target = ensure(pathlib.Path(work) / LEDGER_DIR)
    copied = 0
    for src in (ledger_file, detail_file):
        source = pathlib.Path(src) if src else None
        if source is None or not source.is_file():
            continue
        dest = target / source.name
        tmp = target / (".%s.tmp" % source.name)
        shutil.copyfile(source, tmp)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, dest)
        copied += 1
    return copied
