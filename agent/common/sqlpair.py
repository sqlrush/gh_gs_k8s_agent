"""改写验证要的一对 SQL(原 / 改写)从标准输入读 —— sqltune 与 proctune 的 verify.py 共用(2026-12-01 v1.5.5)。

**为什么。** 生产环境的命令白名单按通配符匹配,`*>*` 分不清引号里的 `>`:原来的写法
`verify.py --original '… a >= ? …' --rewrite '…'` 把 SQL 内联在命令行里,改写建议里常见的 `>=`、`<>` 一出现
整条命令就被拦。加引号的 heredoc 正文现在放行了(命令白名单已改),所以改成从标准输入读一个 JSON:

    python3 <技能路径>/gaussdb-sqltune/scripts/verify.py -c <conn> --pair-stdin <<'JSON'
    {"original": "SELECT … a >= 1 …", "rewrite": "SELECT …", "indexes": ["CREATE INDEX ON s.t(c)"]}
    JSON

  · original / rewrite 必填,非空字符串;indexes 可省(与命令行的 --index 合并,部分索引的 WHERE 里也常有 `>`);
  · 按 strict=False 解析:SQL 里的换行、制表符可以原样写在 JSON 字符串里,不必写成 \\n;双引号仍要写成 \\";
  · 老写法 `--original '…' --rewrite '…'` 照样能用;两种写法不能混着给。
"""
from __future__ import annotations

import json
import sys
from typing import List, NamedTuple, Optional

PAIR_STDIN = "--pair-stdin"
USAGE = ("用 --pair-stdin 从标准输入给一个 JSON:"
         "`verify.py … --pair-stdin <<'JSON'`,下一行起是 {\"original\": \"…\", \"rewrite\": \"…\"},最后一行单独写 JSON")


class PairError(ValueError):
    """一对 SQL 给得不对(空、不是 JSON 对象、两种写法混用……)。调用方按参数错误处理。"""


class SqlPair(NamedTuple):
    original: str
    rewrite: str
    indexes: tuple = ()          # 从 JSON 的 indexes 来的 CREATE INDEX(命令行 --index 的由调用方合并)


def add_args(ap) -> None:
    """--original / --rewrite(老写法,不再必填)与 --pair-stdin(新写法)。"""
    ap.add_argument("--original", default=None, help="原 SQL(老写法;SQL 里有 > 会被命令白名单拦,改用 --pair-stdin)")
    ap.add_argument("--rewrite", default=None, help="改写后的 SQL(老写法,同上)")
    ap.add_argument("--pair-stdin", dest="pair_stdin", action="store_true",
                    help="从标准输入读 {\"original\": …, \"rewrite\": …, \"indexes\": […]}(用 <<'JSON' … JSON 传)")


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PairError("JSON 里的 %s 必须是非空字符串。%s" % (key, USAGE))
    return value


def _indexes(data: dict) -> tuple:
    raw = data.get("indexes", [])
    items = [raw] if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(x, str) for x in items):
        raise PairError("JSON 里的 indexes 要写成字符串列表,如 [\"CREATE INDEX ON s.t(c)\"]")
    return tuple(x for x in items if x.strip())


def parse(text: str) -> SqlPair:
    """标准输入的正文 → SqlPair。"""
    if not (text or "").strip():
        raise PairError("标准输入是空的。" + USAGE)
    try:
        data = json.loads(text, strict=False)
    except json.JSONDecodeError as exc:
        raise PairError("标准输入不是合法 JSON(%s);SQL 里的双引号要写成 \\\"。%s" % (exc, USAGE)) from None
    if not isinstance(data, dict):
        raise PairError("标准输入要是一个 JSON 对象。" + USAGE)
    return SqlPair(_text(data, "original"), _text(data, "rewrite"), _indexes(data))


def resolve(args, stdin=None) -> SqlPair:
    """按命令行取这一对 SQL:--pair-stdin 读标准输入;否则用 --original / --rewrite。两种不能混用。"""
    if getattr(args, "pair_stdin", False):
        if args.original is not None or args.rewrite is not None:
            raise PairError("--pair-stdin 与 --original / --rewrite 不能一起给")
        return parse((stdin or sys.stdin).read())
    for flag, value in (("--original", args.original), ("--rewrite", args.rewrite)):
        if not (value or "").strip():
            raise PairError("%s must not be empty(或者:%s)" % (flag, USAGE))
    return SqlPair(args.original, args.rewrite)


def merged_indexes(cli_indexes: Optional[List[str]], pair: SqlPair) -> List[str]:
    """命令行 --index 与 JSON 里 indexes 合并(去重、保持先后),返回新列表。"""
    out: List[str] = []
    for ddl in list(cli_indexes or []) + list(pair.indexes):
        if ddl not in out:
            out.append(ddl)
    return out
