"""白名单取数(v1.7.1)相关的 mock 开关:命令行参数、世界文件 whitelist 一节,合成 wl_catalog.WhitelistOptions。

    --extra-scripts <yaml>        引入一个额外条目组文件(可多次)
    --extra-dir <目录>            额外条目组目录(回放给了 --world-base 时默认 <world-base>/whitelist)
    --extra-groups a,b            从组目录引入哪些组(EVAL_WL_EXTRA 走这里);目录里其余组文件只贡献 owns
    --drop <模式>                 名字命中的条目不出现(可多次;基础与额外条目都管,EVAL_WL_DROP 同口径)
    --list-cmd full|omit|empty|truncate:<N>   清单正文形态(不给时取世界文件,再不给为 full)
    --pad-entries <N>             追加 N 条无关条目(测翻页)
    --preload-ext <登记语句文件>  启动时读进内存的 ext 条目(可多次;世界文件 whitelist.preload_ext 相对本题目录)
    --watch-db                    白名单库文件变化时打日志并重读组文件与预导入文件
    --reject-multi-statement / --no-reject-multi-statement   正文含多条语句时拒绝执行(默认拒绝,与现场一致)

世界文件(回放,本题 world.yaml 或 _base):
    whitelist:
      extra: [site_samples, adhoc_pack, ./extra.yaml]   # 组名在组目录里找;带 / 或以 .yaml 结尾的是本题目录下的组文件
      drop: ["adhoc.db_conflicts", "601"]                # 名字或 id
      list_cmd: omit
      preload_ext: [preload/ext.sql]
      inject_text: [...]          # 由回放后端处理(replay/model/wl_world.py)
只用于测试替身(grmp_middleware 不交付)。
"""
from __future__ import annotations

import argparse
import pathlib
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import dml_import, wl_catalog as wc, wl_entries as we
from .store import ScriptStore

WORLD_KEYS = frozenset({"extra", "drop", "list_cmd", "preload_ext", "inject_text"})
PRELOAD_GROUP = "preload_ext"


def add_args(parser: argparse.ArgumentParser) -> None:
    g = parser.add_argument_group("白名单取数(v1.7.1)")
    g.add_argument("--extra-scripts", action="append", default=[], metavar="YAML", help="额外条目组文件(可多次)")
    g.add_argument("--extra-dir", default="", metavar="目录", help="额外条目组目录(回放默认 <world-base>/whitelist)")
    g.add_argument("--extra-groups", default="", metavar="组,组", help="从组目录引入的组,逗号分隔")
    g.add_argument("--drop", action="append", default=[], metavar="模式", help="去掉名字命中的条目(fnmatch,可多次)")
    g.add_argument("--list-cmd", default="", metavar="形态", help="清单正文形态:full / omit / empty / truncate:<N>")
    g.add_argument("--pad-entries", type=int, default=0, metavar="N", help="追加 N 条无关条目")
    g.add_argument("--preload-ext", action="append", default=[], metavar="文件", help="启动时读进内存的登记语句文件")
    g.add_argument("--watch-db", action="store_true", help="白名单库变化时打日志并重读组文件与预导入文件")
    g.add_argument("--reject-multi-statement", action=argparse.BooleanOptionalAction, default=True,
                   help="正文含多条语句时回 HTTP 400「agent诊断脚本执行失败」(默认开,与现场一致)")


def world_section(raw: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """世界文件的 whitelist 一节(没有为空);键写错、类型不对抛 ValueError。"""
    sec = dict(raw or {})
    bad = set(sec) - WORLD_KEYS
    if bad:
        raise ValueError("whitelist 一节不认识的键 %s(可用:%s)" % (sorted(bad), ", ".join(sorted(WORLD_KEYS))))
    for key in ("extra", "drop", "preload_ext"):
        val = sec.get(key) or []
        if not isinstance(val, list) or not all(isinstance(x, str) and x for x in val):
            raise ValueError("whitelist.%s 应是字符串列表,收到 %r" % (key, val))
    return sec


def _split(text: str) -> List[str]:
    return [x.strip() for x in (text or "").split(",") if x.strip()]


def resolve_extra_dir(args: argparse.Namespace) -> Optional[pathlib.Path]:
    if args.extra_dir:
        return pathlib.Path(args.extra_dir).expanduser()
    base = getattr(args, "world_base", "")
    return pathlib.Path(base) / "whitelist" if base else None


def _groups(args: argparse.Namespace, wanted: Sequence[str]) -> Tuple[wc.GroupSource, ...]:
    files = tuple(wc.load_source(pathlib.Path(p).expanduser()) for p in args.extra_scripts)
    if not wanted:
        extra_dir = resolve_extra_dir(args)
        return files + (wc.dir_sources(extra_dir, ()) if extra_dir and extra_dir.is_dir() else ())
    extra_dir = resolve_extra_dir(args)
    if extra_dir is None or not extra_dir.is_dir():
        raise we.ExtraError("要引入额外条目组 %s,但组目录不存在(--extra-dir):%s" % (", ".join(wanted), extra_dir))
    return files + wc.dir_sources(extra_dir, wanted)


def _preload(paths: Sequence[pathlib.Path], store: ScriptStore,
             groups: Sequence[wc.GroupSource]) -> Tuple[wc.GroupSource, ...]:
    """登记语句文件 → 内存里的 ext 条目(编号接在基础与额外条目的最大数字 id 后面)。"""
    if not paths:
        return ()
    taken = [r.id for r in store.list_all_including_invalid()] + [e.id for g in groups for e in g.entries]
    names = [r.script_name for r in store.list_all_including_invalid()] + [e.name for g in groups for e in g.entries]
    out = []
    for path in paths:
        try:
            rows = dml_import.assign(dml_import.parse(path.read_text(encoding="utf-8")), taken, names)
        except (OSError, dml_import.DmlImportError) as exc:
            raise we.ExtraError("预导入登记语句 %s 有问题:%s" % (path, exc)) from exc
        entries = tuple(we.WlEntry(record=dml_import.to_record(r), origin=we.origin_of_name(str(r["script_name"]),
                                                                                           we.ORIGIN_EXT),
                                   group=PRELOAD_GROUP) for r in rows)
        taken += [e.id for e in entries]
        names += [e.name for e in entries]
        out.append(wc.GroupSource(path=path, entries=entries))
    return tuple(out)


def _is_file_ref(item: str) -> bool:
    return "/" in item or item.endswith((".yaml", ".yml"))


def _scene_files(sec: Mapping[str, Any], world_dir: Optional[pathlib.Path]) -> Tuple[wc.GroupSource, ...]:
    """世界文件 whitelist.extra 里写成路径的项:本题目录下的组文件(题目专用条目)。"""
    out = []
    for item in [x for x in (sec.get("extra") or []) if _is_file_ref(x)]:
        path = (world_dir or pathlib.Path(".")) / item
        if not path.is_file():
            raise we.ExtraError("whitelist.extra 里的组文件不存在:%s" % path)
        out.append(wc.load_source(path))
    return tuple(out)


def _all_groups(args: argparse.Namespace, store: ScriptStore, sec: Mapping[str, Any],
                world_dir: Optional[pathlib.Path]) -> Tuple[wc.GroupSource, ...]:
    names = [x for x in (sec.get("extra") or []) if not _is_file_ref(x)]
    wanted = list(dict.fromkeys(_split(args.extra_groups) + names))
    groups = _groups(args, wanted) + _scene_files(sec, world_dir)
    pad_first = max([int(e.id) for g in groups for e in g.entries if e.id.isdigit()] + [we.PAD_FIRST_ID - 1]) + 1
    pads = (wc.GroupSource(path=None, entries=we.pad_entries(args.pad_entries, pad_first)),) if args.pad_entries else ()
    pre = [pathlib.Path(p).expanduser() for p in args.preload_ext]
    pre += [(world_dir or pathlib.Path(".")) / p for p in (sec.get("preload_ext") or [])]
    return groups + pads + _preload(pre, store, groups + pads)


def build(args: argparse.Namespace, store: ScriptStore, world_raw: Optional[Mapping[str, Any]] = None,
          world_dir: Optional[pathlib.Path] = None) -> wc.WhitelistOptions:
    """命令行 + 世界文件 → WhitelistOptions。任何一项写错抛 ValueError(ExtraError 是它的子类),由 main 打印并退出 2。"""
    if args.pad_entries < 0:
        raise ValueError("--pad-entries 不能为负数")
    sec = world_section(world_raw)
    list_cmd = wc.ListCmd.parse(args.list_cmd or str(sec.get("list_cmd") or "full"))
    groups = _all_groups(args, store, sec, world_dir)
    reload = (lambda: _all_groups(args, store, sec, world_dir)) if args.watch_db else None
    drop = tuple(p for p in list(args.drop) + list(sec.get("drop") or []) if p)
    return wc.WhitelistOptions(groups=groups, drop=drop, list_cmd=list_cmd, watch=args.watch_db, reload=reload)


def describe(wl: wc.Whitelist) -> List[str]:
    """启动横幅里白名单取数相关的几行。"""
    opts = wl.options
    lines = []
    loaded = [g for g in opts.groups if g.loaded and g.entries]
    if loaded:
        lines.append("额外条目  %d 条:%s" % (len(wl.extras), ", ".join(
            "%s(%d)" % (g.entries[0].group or (g.path.stem if g.path else "?"), len(g.entries)) for g in loaded)))
    if opts.owns():
        lines.append("归属隐藏  基础白名单里命中 %s 的条目由额外条目组提供" % ", ".join(opts.owns()))
    for old, new in wl.shifted_ids():
        lines.append("id 改号   基础白名单 id=%s 与额外条目撞号,显示为 %s" % (old, new))
    if opts.drop:
        lines.append("去掉      %s" % ", ".join(opts.drop))
    if str(opts.list_cmd) != "full":
        lines.append("清单正文  %s" % opts.list_cmd)
    tripwires = [e.id for e in wl.extras if e.tripwire]
    if tripwires:
        lines.append("陷阱条目  %s(不执行,回成功 0 行,访问日志 tripwire=true)" % ", ".join(tripwires))
    return lines
