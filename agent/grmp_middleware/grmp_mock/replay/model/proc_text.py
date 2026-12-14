"""过程源码在各视图里的样子:pg_proc.prosrc、pg_get_function_arguments、ADM_SOURCE 的逐行记录。

- prosrc:A 兼容写法 `CREATE PROCEDURE p(…) AS <正文>` 存进 pg_proc 时是 " DECLARE " + 正文去掉开头空白、去掉最后的分号
  (基线录像 procinfo.proc_def 实测:" DECLARE BEGIN\\n        UPDATE …;\\n    END")。
- 形参:pg_get_function_arguments 按 format_type 规范化类型名(varchar → character varying);A 兼容库里 date 是
  timestamp(0) without time zone,函数形参不带 typmod,显示成 timestamp without time zone(openGauss 语法层行为,待核实)。
- ADM_SOURCE:一行源码一条记录,第一行是 `PROCEDURE 名(形参)`(Oracle 视图写法,不带 CREATE OR REPLACE 与 schema;
  GaussDB 505 的具体形态待核实);包内过程不单独成行,只有整个 package body。
"""
from __future__ import annotations

import re
from typing import Dict, List, Sequence, Tuple

from .proc_world import Proc

_TYPE_MAP = {
    "varchar": "character varying", "varchar2": "character varying", "nvarchar2": "nvarchar2",
    "character varying": "character varying", "char": "character", "character": "character", "bpchar": "character",
    "int": "integer", "integer": "integer", "int4": "integer", "int8": "bigint", "bigint": "bigint",
    "smallint": "smallint", "int2": "smallint", "number": "numeric", "numeric": "numeric", "decimal": "numeric",
    "text": "text", "clob": "clob", "boolean": "boolean", "bool": "boolean", "timestamp": "timestamp without time zone",
    "timestamptz": "timestamp with time zone", "float8": "double precision", "double precision": "double precision",
    "refcursor": "refcursor", "record": "record",
}
_MODES = ("in", "out", "inout")


def _split_top(text: str, sep: str = ",") -> List[str]:
    out, depth, cur = [], 0, []
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return out


def format_type(raw: str, compat: str = "A") -> str:
    """源码里的类型写法 → format_type 的输出(形参不带 typmod)。"""
    base = re.sub(r"\(.*\)", "", raw.strip()).strip().lower()
    if base == "date":
        return "timestamp without time zone" if compat == "A" else "date"
    if base.endswith("%type") or base.endswith("%rowtype"):
        return base
    return _TYPE_MAP.get(base, base)


def function_arguments(args_src: str, compat: str = "A") -> str:
    """'p_org_no varchar, p_date date' → 'p_org_no character varying, p_date timestamp without time zone'。"""
    out = []
    for item in _split_top(args_src or ""):
        words = item.strip().split()
        if not words:
            continue
        mode = ""
        if len(words) > 2 and words[1].lower() in _MODES:          # p_x IN varchar(Oracle 写法)
            mode, words = words[1].upper(), [words[0]] + words[2:]
        elif words[0].lower() in _MODES:
            mode, words = words[0].upper(), words[1:]
        name, rest = words[0], " ".join(words[1:])
        default = ""
        m = re.search(r"\s+(default|:=)\s+(.+)$", rest, re.I)
        if m:
            rest, default = rest[:m.start()], " DEFAULT " + m.group(2).strip()
        typ = format_type(rest, compat)
        out.append("%s%s %s%s" % (mode + " " if mode and mode != "IN" else "", name, typ, default))
    return ", ".join(out)


def prosrc(proc: Proc) -> str:
    body = proc.body.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    if body.endswith("/"):
        body = body[:-1].rstrip()
    return " DECLARE " + body


def _header(proc: Proc) -> str:
    head = "%s %s" % (proc.kind.upper(), proc.name)
    if proc.args:
        head += "(%s)" % proc.args
    if proc.kind == "function" and proc.returns:
        head += " RETURN %s" % proc.returns
    return head


def standalone_lines(proc: Proc) -> List[str]:
    """独立过程 / 函数在 ADM_SOURCE 里的逐行源码。"""
    lines = [_header(proc), "AS"]
    lines.extend(proc.body.rstrip("\n").split("\n"))
    return lines


def _indent(lines: Sequence[str], pad: str = "    ") -> List[str]:
    return [pad + x if x.strip() else x for x in lines]


def package_lines(package: str, members: Sequence[Proc]) -> List[str]:
    """包体在 ADM_SOURCE 里的逐行源码:PACKAGE BODY 头,各子程序(头 + AS + 正文,END 后带子程序名),END 包名。"""
    lines = ["PACKAGE BODY %s AS" % package]
    for proc in members:
        body = proc.body.rstrip("\n").split("\n")
        if body and re.match(r"^\s*END\s*;\s*$", body[-1], re.I):
            body[-1] = re.sub(r"END\s*;", "END %s;" % proc.name, body[-1], flags=re.I)
        lines.append("")
        lines.extend(_indent([_header(proc), "AS"] + body))
    lines.extend(["", "END %s;" % package])
    return lines


def adm_source(procs: Sequence[Proc], name: str) -> List[Tuple[str, str, str, int, str]]:
    """ADM_SOURCE 里 lower(name) = lower(:name) 且类型是过程 / 函数 / 包体的行:(owner, name, type, line, text)。

    排序同脚本:owner, type, line。"""
    key = name.lower()
    out: List[Tuple[str, str, str, int, str]] = []
    for proc in procs:
        if not proc.package and proc.name == key:
            out.extend((proc.owner, proc.name, proc.kind, i + 1, text)
                       for i, text in enumerate(standalone_lines(proc)))
    groups: Dict[Tuple[str, str], List[Proc]] = {}
    for proc in procs:
        if proc.package == key:
            groups.setdefault((proc.owner, proc.package), []).append(proc)
    for (owner, pkg), members in groups.items():
        out.extend((owner, pkg, "package body", i + 1, text) for i, text in enumerate(package_lines(pkg, members)))
    out.sort(key=lambda r: (r[0], r[2], r[3]))
    return out
