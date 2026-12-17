"""mock 对外的白名单:基础白名单库(ScriptStore)+ 额外条目组 + 预导入条目 + 无关条目(v1.7.1 白名单取数)。

接口一(清单)与接口二(按 id 执行)都经过这里:
  - 去掉(drop):名字或 id 命中任一 fnmatch 模式的条目不出现、按 id 执行回「不存在」(基础与额外条目都管;
    本行条目可能重名,按 id 去掉更准,如 "601");
  - 归属(owns):额外条目组文件里写的 owns 模式(如 adhoc_pack 的 adhoc.*)—— 基础白名单里命中的条目一律藏起来,
    这组引入时由组里的条目代替,不引入时就没有(基础库按哪份 registry 生成都不影响题目看到什么);
  - 按实例可见(visible_to):清单里看不到;拿旧 id 执行时与「不存在」同一个失败信封;
  - 清单正文形态(--list-cmd):full 原样 / omit 不带 cmd 键 / empty cmd 为空串 / truncate:N 截到前 N 个字符;
  - id 撞车:额外条目的 id 是固定的(如本行样例 56、57),基础白名单里撞上的 id 改成 +10000 显示(只这几条),
    启动时在 stderr 说明;客户端本来就按名字找 id,不受影响。
基础白名单库逐次读(导入登记语句、手工删条目后下一次调用就生效);--watch-db 另外在库文件变化时打一行日志,
并重读额外条目组与预导入文件。只用于测试替身(grmp_middleware 不交付)。
"""
from __future__ import annotations

import dataclasses
import fnmatch
import pathlib
import sys
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, TextIO, Tuple

from common.grmp.script import ScriptRecord

from . import wl_entries as we
from .store import ScriptStore

LIST_CMD_SIMPLE = ("full", "omit", "empty")
TRUNCATE_PREFIX = "truncate:"
ID_SHIFT = 10000


@dataclasses.dataclass(frozen=True)
class ListCmd:
    mode: str = "full"
    limit: int = 0

    @classmethod
    def parse(cls, text: str) -> "ListCmd":
        value = (text or "full").strip()
        if value in LIST_CMD_SIMPLE:
            return cls(value)
        if value.startswith(TRUNCATE_PREFIX):
            num = value[len(TRUNCATE_PREFIX):]
            if num.isdigit() and int(num) > 0:
                return cls("truncate", int(num))
        raise ValueError("--list-cmd 只能是 full / omit / empty / truncate:<正整数>,收到 %r" % text)

    def apply(self, detail: Mapping[str, Any]) -> Dict[str, Any]:
        """返回新字典,不改入参。"""
        if self.mode == "omit":
            return {k: v for k, v in detail.items() if k != "cmd"}
        if self.mode == "empty":
            return dict(detail, cmd="")
        if self.mode == "truncate":
            return dict(detail, cmd=str(detail.get("cmd") or "")[:self.limit])
        return dict(detail)

    def __str__(self) -> str:
        return "truncate:%d" % self.limit if self.mode == "truncate" else self.mode


@dataclasses.dataclass(frozen=True)
class GroupSource:
    """额外条目的来源:组文件(可选)+ 读出的条目 + 组声明的 owns。"""
    path: Optional[pathlib.Path]
    entries: Tuple[we.WlEntry, ...]
    owns: Tuple[str, ...] = ()
    loaded: bool = True                 # False = 目录里有、本次没引入:只贡献 owns


@dataclasses.dataclass(frozen=True)
class WhitelistOptions:
    groups: Tuple[GroupSource, ...] = ()
    drop: Tuple[str, ...] = ()
    list_cmd: ListCmd = ListCmd()
    watch: bool = False
    reload: Optional[Callable[[], Tuple[GroupSource, ...]]] = None    # --watch-db 时重读组文件与预导入文件

    def extras(self) -> Tuple[we.WlEntry, ...]:
        return we.merge_groups(g.entries for g in self.groups if g.loaded)

    def owns(self) -> Tuple[str, ...]:
        return tuple(p for g in self.groups for p in g.owns)


def _hit(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, p) for p in patterns)


class Whitelist:
    """线程安全:额外条目在 --watch-db 重读时整体替换(引用赋值),读者拿到的是一份完整快照。"""

    def __init__(self, store: ScriptStore, options: Optional[WhitelistOptions] = None, log: TextIO = sys.stderr):
        self._store = store
        self._options = options or WhitelistOptions()
        self._log = log
        self._lock = threading.Lock()
        self._extras = self._options.extras()
        self._token = _token_of(store)

    @property
    def store(self) -> ScriptStore:
        return self._store

    @property
    def options(self) -> WhitelistOptions:
        return self._options

    @property
    def extras(self) -> Tuple[we.WlEntry, ...]:
        return self._extras

    # -- 组装 ---------------------------------------------------------------------------------------------------

    def _refresh(self) -> None:
        if not self._options.watch:
            return
        token = _token_of(self._store)
        with self._lock:
            if token == self._token:
                return
            self._token = token
            groups = self._options.reload() if self._options.reload else None
            if groups is not None:
                self._extras = we.merge_groups(g.entries for g in groups if g.loaded)
        print("[GRMP] 白名单库已变化,重新加载(额外条目 %d 条)" % len(self._extras), file=self._log, flush=True)

    def entries(self) -> List[we.WlEntry]:
        """全部有效条目(去掉、归属已生效;不看实例可见性),按数字 id 升序。"""
        self._refresh()
        extras = self._extras
        hidden = self._options.owns()
        drop = self._options.drop
        taken = {e.id for e in extras}
        names = {e.name for e in extras if e.origin in (we.ORIGIN_ADHOC, we.ORIGIN_EXT)}
        base = [_shifted(we.base_entry(r), taken) for r in self._store.list_all()
                if not _hit(r.script_name, hidden) and r.script_name not in names]
        merged = [e for e in base + list(extras) if not (_hit(e.name, drop) or _hit(e.id, drop))]
        return sorted(merged, key=_order)

    def listing(self, data_ip: str, detail: Callable[[ScriptRecord], Dict[str, Any]]) -> List[Dict[str, Any]]:
        """接口一的条目详情(按实例可见性筛过,正文形态按 --list-cmd)。detail:ScriptRecord → 详情字典。"""
        fmt = self._options.list_cmd
        return [fmt.apply(detail(e.record)) for e in self.entries() if e.visible(data_ip)]

    def resolve(self, script_id: str, data_ip: str) -> Optional[we.WlEntry]:
        """接口二按 id 找条目:不存在、已去掉、对该实例不可见都返回 None(调用方回同一个「不存在」信封)。"""
        entry = self.find_any(script_id)
        return entry if entry is not None and entry.visible(data_ip) else None

    def find_any(self, script_id: Any) -> Optional[we.WlEntry]:
        """按 id 找条目,不看实例可见性(访问日志据此记名字与来源)。"""
        sid = str(script_id or "")
        return next((e for e in self.entries() if e.id == sid), None) if sid else None

    def shifted_ids(self) -> List[Tuple[str, str]]:
        """基础白名单里因与额外条目撞 id 而改号的 [(原 id, 现 id)](启动时说明用)。"""
        taken = {e.id for e in self._extras}
        return [(r.id, _shifted(we.base_entry(r), taken).id) for r in self._store.list_all() if str(r.id) in taken]


def _token_of(store: Any) -> Tuple[int, int]:
    """库文件的变化标记;单测里的替身(没有库文件,或 store 为 None)一律 (0, 0)。"""
    fn = getattr(store, "stat_token", None)
    return fn() if callable(fn) else (0, 0)


def _shifted(entry: we.WlEntry, taken: Sequence[str]) -> we.WlEntry:
    if entry.id not in taken:
        return entry
    num = int(entry.id) if entry.id.isdigit() else 0
    new_id = str(num + ID_SHIFT)
    while new_id in taken:
        new_id = str(int(new_id) + ID_SHIFT)
    return dataclasses.replace(entry, record=entry.record.with_id(new_id))


def _order(entry: we.WlEntry) -> Tuple[int, int, str]:
    return (0, int(entry.id), "") if entry.id.isdigit() else (1, 0, entry.id)


# -- 组文件 ----------------------------------------------------------------------------------------------------

def load_source(path: pathlib.Path, loaded: bool = True) -> GroupSource:
    """读一个组文件:条目(loaded 时)与 owns。owns 只能是字符串列表。"""
    import yaml

    raw = yaml.safe_load(pathlib.Path(path).read_text(encoding="utf-8")) or {}
    owns = raw.get("owns") or () if isinstance(raw, dict) else ()
    if not isinstance(owns, (list, tuple)) or not all(isinstance(x, str) and x for x in owns):
        raise we.ExtraError("%s:owns 应是名字模式列表" % path)
    entries = we.load_group(pathlib.Path(path)) if loaded else ()
    return GroupSource(path=pathlib.Path(path), entries=entries, owns=tuple(owns), loaded=loaded)


def dir_sources(directory: pathlib.Path, wanted: Sequence[str]) -> Tuple[GroupSource, ...]:
    """组目录:wanted 里的组引入(按给的顺序),目录里其余组文件只贡献 owns。wanted 里有目录中没有的组时报错。"""
    directory = pathlib.Path(directory)
    files = {p.stem: p for p in sorted(directory.glob("*.yaml"))}
    missing = [g for g in wanted if g not in files]
    if missing:
        raise we.ExtraError("额外条目组目录 %s 里没有 %s(有:%s)" % (directory, ", ".join(missing), ", ".join(files) or "无"))
    loaded = [load_source(files[g]) for g in dict.fromkeys(wanted)]
    rest = [load_source(p, loaded=False) for stem, p in files.items() if stem not in wanted]
    return tuple(loaded + rest)
