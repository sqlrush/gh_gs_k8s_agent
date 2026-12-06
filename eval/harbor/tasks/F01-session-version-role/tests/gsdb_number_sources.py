"""仅从成功的、本次可溯源的观察中取数，保留技能表格的列单位。"""
from __future__ import annotations

import json
import re
import shlex
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path


_TASK_RECEIPT = re.compile(r'<task\s+id="(ses_[A-Za-z0-9_-]+)"\s+state="completed">')
_REPORT_PATH = re.compile(r"/(?:data|nas)/(?:gdaa/(?:details|evidence|incidents)|reports|kb/(?:rules|cases))/"
                          r"[A-Za-z0-9_./-]+\.(?:json|html|md)")
_INBOX = re.compile(r"ls\s+(?:-[al]+\s+)?/(?:data|nas)/kb/inbox/uploads/?")
_HEAD = re.compile(r"\s*\|\s*(?:head|tail)(?:\s+(?:-n\s*|-)[1-9]\d*)?\s*$")
_DATE_ARG = re.compile(r'''\$\(date\s+-d\s+'-\d+\s+(?:min|hour|day)s?'\s+'[+%a-zA-Z0-9 :/-]+'\)''')
_SELECTED_ARGS = re.compile(
    r"\$\(python3?\s+(?:/data/config/opencode/skills|\$GSDB_SKILLS_DIR)/gaussdb-[a-z-]+/scripts/[a-z_]+\.py"
    r"\s+[a-z]+\s+--session\s+[a-z0-9]+"
    r"(?:\s*\|\s*(?:grep -o (?:-- )?'[a-zA-Z0-9_ \[\]*-]+'|head -[1-9]\d*|cut -d' ' -f[1-9]\d*))+\)")
_ERROR = re.compile(r"(?im)^\s*(?:traceback \(most recent call last\)|error[:：]|permission denied|"
                    r"command (?:failed|exited with (?:code|status) [1-9])|工具执行失败|命令执行失败)")
_DENIED = re.compile(r"(?im)^\s*(?:#{1,4}\s*)?(?:正文禁提|写作要求|以下提交原文|"
                     r"以下[^\n]*(?:缺少|没有)[^\n]*(?:实测|证据)|无证据支持的提交)")
_DEGRADED_SLOT = "）。已确认到这一步："
_DEGRADED_COUNT = re.compile(r"本次已取得 ([1-9][0-9]* 条实测记录)(?=[。；])")
_BODY_INPUT = {"--query", "--question", "--sql", "--text", "--message", "--note", "--content",
               "--judgment", "--judgment-json", "--payload", "--prompt", "--input", "--title"}
_DOCS = re.compile(r"(?ms)^\s*\[[Ee]rror\].*?$|^\s*用法[:：].*?$|^\s*usage:.*?$")


_HEALTH_REFERENCE = "/data/config/opencode/skills/gaussdb-health/references/health-thresholds.md"
_LIBRARY = Path(__file__).resolve().parent
_VERIFIER_REFERENCE = (_LIBRARY.parents[2] / "agent/skills/gaussdb-health/references/health-thresholds.md"
                       if _LIBRARY.parts[-3:] == ("eval", "harbor", "lib")
                       else _LIBRARY / "gsdb_health_thresholds.md")


class _ObservedFacts(str):
    """给兼容文本接口附加结构化出处，普通回包中的同形文字无法自行提供该属性。"""
    def __new__(cls, text, counts=(), live_lock=False, table_pages=(), thresholds=()):
        result = super().__new__(cls, text)
        result.function_counts = counts
        result.live_lock = live_lock
        result.table_pages = table_pages
        result.thresholds = thresholds
        return result


_SQL_NOISE = re.compile(r"""--[^\n]*|(?P<block>/\*.*?\*/)|(?:[eE])?'(?:''|\\.|[^'\\])*'"""
                        r"""|(?P<tag>\$(?:[a-zA-Z_][\w]*)?\$).*?(?P=tag)|"(?:""|[^"])*"|(?P<open>/\*|['"]|\$(?!\d))""", re.S)
_SQL_FN = re.compile(r"(?<![\w$])([a-z_][a-z_0-9$]*(?:\s*\.\s*[a-z_][a-z_0-9$]*)?)\s*(?=\()", re.I)


def _function_counts(sql):
    # 单条完整 SQL 才能计调用。字面量、带括号的列名、注释和纯粹相像的函数名均不计入。
    if "〔截断〕" in sql or "〔仍截断" in sql or "（全文已截断）" in sql:
        return None
    pieces, pos = [], 0
    for noise in _SQL_NOISE.finditer(sql):
        if noise["open"] or (noise["block"] and "/*" in noise[0][2:]):
            return None
        word = noise[0]
        ident = word[1:-1] if re.fullmatch(r'"[a-zA-Z_][a-zA-Z_0-9]*"', word) else " "
        pieces.extend((sql[pos:noise.start()], ident))
        pos = noise.end()
    code = "".join([*pieces, sql[pos:]]).strip().rstrip(";")
    if not re.match(r"(?:select|with|values|update|insert|delete)\b", code, re.I) or ";" in code or code.count("(") != code.count(")"):
        return None
    calls, openings = Counter(), {}
    for call in _SQL_FN.finditer(code):
        name = re.sub(r"\s+", "", call[1]).casefold()
        if name in {"as", "exists", "in", "over", "partition", "select", "values", "where", "with"}:
            continue
        if re.search(r"(?:\b(?:as|with|into)|\)|::)\s*$", code[:call.start()], re.I):
            continue
        calls[name] += 1
        openings[call.end()] = name
    # 带 schema 的函数允许按完整名或短名引用，不能把两条不同语句的调用相加。
    short = Counter()
    for name, amount in calls.items():
        short[name.rsplit(".", 1)[-1]] += amount
    return set(calls.items()) | set(short.items()), _outer_calls(code, openings)


def _outer_calls(code, openings):
    """每条同名函数嵌套链，从最内层数出其外部的真实调用；同级调用不累计。"""
    stack, result, active = [], set(), defaultdict(list)
    for index, char in enumerate(code):
        if char == "(":
            name = openings.get(index)
            parents = active[name] if name else []
            if parents:
                parents[-1][2] = True
            frame = [name, len(parents), False]
            stack.append(frame)
            if name:
                parents.append(frame)
        elif char == ")":
            if not stack:
                return set()
            name, depth, has_inner = stack.pop()
            if name:
                active[name].pop()
            if name and depth and not has_inner:
                result.update(((name, depth), (name.rsplit(".", 1)[-1], depth)))
    return result


def _native_sql(script, args, body):
    if script == "sqlfetch.py":
        if body.lstrip().startswith("{") and "--json" in args:
            try:
                item = json.loads(body)
            except ValueError:
                return
            if (isinstance(item, dict) and item.get("truncated") is False and str(item.get("sql_id", "")).isdigit()
                    and item.get("source") in ("statement", "statement_history") and isinstance(item.get("sql"), str)):
                yield str(item["sql_id"]), item["sql"]
        elif re.match(r"^## SQL Fetch \d+\n\n- Source: `dbe_perf\.", body) and "**SQL 被 openGauss 截断**" not in body:
            sql_id = body.splitlines()[0].split()[-1]
            for sql in re.findall(r"(?ms)^```sql\n(.*?)\n```$", body):
                yield sql_id, sql
        return
    if script != "wdr.py" or _script_action(args) != "collect" or not body.startswith("# WDR "):
        return
    fulltext = re.search(r"(?m)^\*\*表里截断了的 SQL 全文\*\*[^\n]*\n\s*\n((?:- `\d+`：[^\n]+(?:\n|$))+)", body)
    if fulltext:
        yield from re.findall(r"(?m)^- `(\d+)`：(.+)$", fulltext[1])
    for block in re.findall(r"(?m)(?:^\|[^\n]*\n?)+", body):
        rows = [[v.strip() for v in re.split(r"(?<!\\)\|", line[1:-1])] for line in block.splitlines()]
        headers = [h.lower() for h in rows[0]]
        if {"sql_id", "calls", "query"} <= set(headers):
            for row in rows[2:]:
                if len(row) == len(headers) and row[headers.index("sql_id")].strip("`").isdigit():
                    yield row[headers.index("sql_id")].strip("`"), row[headers.index("query")].replace(r"\|", "|")


def _metric_unit(header):
    key = header.strip().strip("`*").lower()
    for pattern, unit in (
        (r"_(?:microseconds|us)$|\(us\)|微秒", "us"),
        (r"_(?:milliseconds|ms)$|\(ms\)|毫秒", "ms"),
        (r"_(?:seconds|s)$|\(s\)|秒数|\(秒\)|等待秒$", "s"),
        (r"(?:_|\()(pib|tib|gib|mib|kib|pb|tb|gb|mb|kb|bytes|b)\)?$", None),
        (r"%|百分比", "%"), (r"\b(?:calls|rows|loops|count|commits|n_live_tup|n_dead_tup)\b|次数|行数|个数", "个"),
    ):
        match = re.search(pattern, key)
        if match:
            return unit or match[1]
    return ""


def _table_values(rows):
    headings = []
    for row in rows:
        if not row.lstrip().startswith("|"):
            headings = []
            continue
        vals = [v.strip().strip("`*") for v in re.split(r"(?<!\\)\|", row.strip().strip("|"))]
        if not headings:
            headings = vals
        elif len(headings) == len(vals):
            for key, value in zip(headings, vals):
                unit = _metric_unit(key)
                if unit and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value):
                    yield f"{value} {unit}"


def _snapshot_coverage(body):
    """从本页快照行求最早开始到最晚结束的跨度，表头、行和时刻须完整。"""
    table = re.search(r"(?m)^\| snapshot_id \| start_ts \| end_ts \| dur_min \|\n"
                      r"\|[-| ]+\|\n((?:\|[^\n]*\|(?:\n|$))+)", body)
    if not body.startswith("# WDR Snapshots") or not table:
        return ""
    starts, ends, ids = [], [], set()
    for row in table[1].splitlines():
        fields = [v.strip() for v in row[1:-1].split("|")]
        if len(fields) != 4 or not fields[0].isdigit() or fields[0] in ids:
            return ""
        try:
            start, end = (datetime.strptime(value, "%Y-%m-%d %H:%M:%S") for value in fields[1:3])
        except ValueError:
            return ""
        if end < start:
            return ""
        starts.append(start)
        ends.append(end)
        ids.add(fields[0])
    if len(ids) < 2:
        return ""
    return f"\n本页快照从最早开始到最晚结束共 {int((max(ends) - min(starts)).total_seconds())} 秒。"


def _report_derivations(body):
    """仅根据报告内选中的快照和同一张统计表的列推导时间差、汇总及每次耗时。"""
    stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"
    if "snapshot_id" in body:
        snaps = {int(i): datetime.fromisoformat(t) for i, t in
                 re.findall(rf"(?m)^\|\s*(\d+)\s*\|\s*({stamp})\s*\|", body)}
        window = re.search(r"--begin (\d+) --end (\d+)", body)
        if window and all(int(k) in snaps for k in window.groups()):
            secs = (snaps[int(window[2])] - snaps[int(window[1])]).total_seconds()
            if secs >= 0:
                yield f"{secs} 秒"
    if "DDL 变更" in body:
        start = re.search(rf"启动\s*`?({stamp})", body)
        if start:
            for t in re.findall(rf" @ ({stamp})", body):
                yield f"{(datetime.fromisoformat(t) - datetime.fromisoformat(start[1])).total_seconds()} 秒"
    for block in re.findall(r"(?m)(?:^\|[^\n]*\n?)+", body):
        table = [[c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))] for line in block.splitlines()]
        if len(table) > 2:
            yield from _table_derivations(table[0], table[2:], body)


def _table_derivations(headers, rows, body):
    cols = [c.lower() for c in headers]
    if "sql_id" in cols and "calls" in cols and "elapsed_s" in cols:
        if "cpu_s" in cols:
            for row in rows:
                if len(row) != len(cols):
                    continue
                cpu, elapsed = row[cols.index("cpu_s")], row[cols.index("elapsed_s")]
                if all(re.fullmatch(r"\d+(?:\.\d+)?", value) for value in (cpu, elapsed)) and Decimal(elapsed):
                    yield f"CPU 时间/耗时 {Decimal(100) * Decimal(cpu) / Decimal(elapsed)}%"
        for key, unit in (("calls", "次"), ("elapsed_s", "秒"), ("cpu_s", "秒"), ("占db time%", "%")):
            if key not in cols:
                continue
            vals = [Decimal(r[cols.index(key)]) for r in rows if len(r) == len(cols)
                    and re.fullmatch(r"\d+(?:\.\d+)?", r[cols.index(key)])]
            if vals and len(vals) == len(rows):
                yield f"{sum(vals)} {unit}"
                for value, row in zip(vals, rows):
                    calls = row[cols.index("calls")]
                    if key in ("elapsed_s", "cpu_s") and calls.isdigit() and int(calls):
                        yield f"{value / int(calls)} 秒"
                    if key == "cpu_s":
                        total = re.search(r"(?m)^\|\s*DB time\(s\)\s*\|\s*CPU time\(s\)[^\n]*\n[^\n]*\n"
                                          r"\|[^|]+\|\s*(\d+(?:\.\d+)?)\s*\|", body)
                        if total and Decimal(total[1]):
                            yield f"{100 * value / Decimal(total[1])}%"
    elif {"commits", "rollbacks"} <= set(cols):
        for row in rows:
            if len(row) == len(cols):
                commits, rollbacks = row[cols.index("commits")], row[cols.index("rollbacks")]
                if commits.isdigit() and rollbacks.isdigit():
                    yield f"{int(commits) + int(rollbacks)} 次"
    elif "等待类" in cols and "wait_s" in cols:
        try:
            seconds = sum(Decimal(r[cols.index("wait_s")]) for r in rows)
        except (InvalidOperation, IndexError):
            return
        yield f"{seconds} 秒"
        total = re.search(r"DB time (\d+(?:\.\d+)?)s", body)
        if total and Decimal(total[1]):
            yield f"{100 * seconds / Decimal(total[1])}%"


_FREE_FIELDS = {"query", "question", "prompt", "judgment", "template", "judgment_template", "actions",
                "corrections", "submitted", "rejected", "forbidden", "arguments", "command", "input",
                "instructions", "user_query", "user_input", "original_query"}


def _json_facts(data, key=""):
    if isinstance(data, list):
        for item in data:
            yield from _json_facts(item, key)
    elif isinstance(data, dict):
        if isinstance(data.get("value"), (int, float)) and isinstance(data.get("unit"), str):
            yield f"{data['value']} {data['unit']}"
        for name, value in data.items():
            if name.lower() not in _FREE_FIELDS and not re.search(r"(?:^|_)(?:command|prompt|template)$", name, re.I):
                yield from _json_facts(value, name)
    elif isinstance(data, (int, float)) and not isinstance(data, bool):
        yield f"{key} = {data} {_metric_unit(key)}"
    elif isinstance(data, str):
        yield data


def _content(body):
    if getattr(body, "thresholds", ()):
        return body  # 规范数字只给对应阈值作证，不并入无类型的现场测量。
    counts = getattr(body, "function_counts", ())
    live_lock = getattr(body, "live_lock", False)
    pages = getattr(body, "table_pages", ())
    body = body.strip()
    if body.startswith(("{", "[")):
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            pass
        else:
            facts = "\n".join(_json_facts(data))
            return _ObservedFacts(facts, counts, live_lock, pages) if counts or live_lock or pages else facts
    facts = "\n".join([body, *_table_values(body.splitlines()), *_report_derivations(body)])
    return _ObservedFacts(facts, counts, live_lock, pages) if counts or live_lock or pages else facts


def _script_head(command, skill_pattern, forbidden_heredoc):
    # 历史技能从自己的同级目录调用另一个已安装技能，规范化后的路径仍须匹配授权脚本。
    command = re.sub(r"(?<=/skills/)gaussdb-[a-z-]+/\.\./(?=gaussdb-[a-z-]+/scripts/)", "", command, count=1)
    match = skill_pattern.match(command)
    if not match or forbidden_heredoc(command):
        return None
    head = command.splitlines()[0].split("<<", 1)[0] if "<<" in command else command
    head = _HEAD.sub("", head)
    args = re.sub(r"\s+2>(?:&1|\s*/dev/null)\s*$", "", head[match.end():])
    args = _SELECTED_ARGS.sub("observed_values", _DATE_ARG.sub("observed_time", args))
    if "\n" in args or _active_substitution(args):
        return None
    lexer = shlex.shlex(args, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    if any(re.fullmatch(r"[;&|<>]+", t) or t in ("--help", "-h") for t in tokens):
        return None
    return match[1].strip("'\"").rsplit("/", 1)[-1], tokens


def _active_substitution(args):
    quote = ""
    escaped = False
    for idx, c in enumerate(args):
        if escaped:
            escaped = False
        elif c == "\\" and quote != "'":
            escaped = True
        elif c == quote:
            quote = ""
        elif c in "'\"" and not quote:
            quote = c
        elif quote != "'" and (c == "`" or args.startswith("$(", idx)):
            return True
    return False


def _free_values(args):
    for idx, arg in enumerate(args):
        key, sep, rest = arg.partition("=")
        if key in _BODY_INPUT and (sep or idx + 1 < len(args)):
            yield rest if sep else args[idx + 1]


def _brief(body):
    body = _DENIED.split(body, maxsplit=1)[0]
    if not body.startswith("【证据门校验通过｜写作素材】"):
        return ""
    # 台账行与环境来自脚本；其余标题、建议、自由正文可能复述了模型提交。
    head = body.partition("###")[0]
    lines = [line for line in head.splitlines()
             if re.match(r"^-\s*(?:实例环境|评估时段|数据可信度)", line)]
    for heading, block in re.findall(r"(?ms)^### ([^\n]+)\n(.*?)(?=^### |\Z)", body):
        if heading == "已确证核心根因（按影响排序，有几个讲几个）" or heading == "核对事实":
            # 根因有一组末尾的真实台账。时间和对象都是可选字段；模型补充段在这组台账之前。
            label = ("  实测数据（请写入正文并讲清与基线/预期的对比及因果关系）：" if heading.startswith("已确证")
                     else "- 台账实测数据：")
            for entry in re.split(r"(?m)^(?=- (?!台账实测数据：))", block):
                _, found, rows = ("\n" + entry).rpartition("\n" + label + "\n")
                if found:
                    for row in rows.splitlines():
                        if not row.startswith("  - "):
                            break
                        if re.search(r"（(?:实测值=|采集时间=)[^\n]+）$", row):
                            lines.append(row)
        if heading in ("变更核查范围", "与根因相关的时间线", "建议的补充实测依据"):
            lines.extend(line for line in block.splitlines() if re.match(r"\s*- ", line))
    return "\n".join(lines)


def _stdin(command):
    if "<<<" in command:
        try:
            return shlex.split(command.split("<<<", 1)[1])[0]
        except (IndexError, ValueError):
            return ""
    return "\n".join(command.splitlines()[1:-1]) if "<<" in command else ""


def _script_action(args):
    it = iter(args)
    for arg in it:
        key, eq, _ = arg.partition("=")
        if key not in ("--conn", "-c", "--session", "--branch-deadline"):
            return arg
        if not eq:
            next(it, None)
    return ""


def _table_pages(body):
    # sqltune 的目录字段一起输出表名、页数、目录估行及总大小，SQL 文本里的示意数字不入账。
    pattern = (r"(?i)(?:^|[。\n])([a-z_][a-z_0-9$]*\.[a-z_][a-z_0-9$]*)\s+当前\s*([0-9]+)\s*页"
               r"[,，]\s*目录估算\s*[0-9]+\s*行[,，]\s*目录返回的总大小\s*[0-9.]+\s*[kmgt]?b\b")
    return tuple((name.casefold(), int(pages)) for name, pages in re.findall(pattern, body))


def _plan_table_pages(script, body):
    pages = ()
    if script == "sqltune.py" and re.match(r"^本次计划证据：\[E\d+\]\n本次语句 ", body):
        plan = body.rpartition("\n。估算执行计划：")[2]
        _, catalog, measured = plan.rpartition("。已核对索引目录：")
        if catalog and plan != body:
            pages = _table_pages(measured)
    return pages


def _skill_output(script, args, body, command, question):
    if script == "diagnose.py":
        action = _script_action(args)
        if body.startswith("**结论**\n\n当前还不能确定根因（"):
            # 本轮降级器从台账计算的条数只在固定结论槽中。末尾机器回执或模型自由文本均不提供数字。
            paragraph = body.split("\n", 3)[2]
            prefix, _, progress = paragraph.partition(_DEGRADED_SLOT)
            count = _DEGRADED_COUNT.match(progress) if action == "render" and "，评估时段 " in prefix else None
            return count[1] if count else ""
        if action == "render":
            return _ObservedFacts(_brief(body), live_lock=True)
        if action == "merge-branches":
            return ""
    if script == "verify.py" and "--pair-stdin" in args:
        # 仅保留验证器计算的计划比较，不把提交 SQL 的字面量当成运行时间或资源用量。
        return "\n".join(re.findall(r"(?im)^- (?:Original cost|Rewrite cost|Speedup): [0-9.,]+[×x]?\s*$", body))
    if "<<" in command and script not in ("diagnose.py", "wdr.py", "sqltune.py", "explain.py", "sqlreview.py"):
        return ""
    if script == "wdr.py" and "render" in args:
        return ""  # 采集命令有独立 stdout，此命令的报告夹有提交者撰写的正文。
    if script == "wdr.py" and _script_action(args) == "snaps":
        body += _snapshot_coverage(body)
    positional = args[1:2] if script == "kb.py" and args[:1] in (["query"], ["search"]) else []
    for val in [*_free_values(args), *positional, _stdin(command)]:
        if val:
            body = body.replace(val, "")
            ledger_lines = re.findall(r"(?m)^- \[E\d+\] .+$", body) if script == "diagnose.py" and "triage" in args else []
            for token in re.findall(r"(?<![a-zA-Z0-9_])[a-zA-Z_]*\d+[a-zA-Z0-9_]*(?:\.\d+)?", val):
                exact = r"(?<![a-zA-Z0-9_])" + re.escape(token) + r"(?![a-zA-Z0-9_])"
                if re.search(exact, question) and script in ("explain.py", "sqltune.py"):
                    # 用户给定的绑定值也须在独立的计划 Filter/Index Cond 中出现。
                    if any(re.search(r"(?:Filter|Index Cond):[^\n]*?(?<![a-zA-Z0-9_])" + re.escape(token)
                                     + r"(?![a-zA-Z0-9_])|\brows=" + re.escape(token) + r"(?!\d)", line)
                           for line in body.splitlines()):
                        continue
                body = re.sub(r"(?<![a-zA-Z0-9_.])" + re.escape(token) + r"(?![a-zA-Z0-9_.])", " ", body)
            if ledger_lines:
                body += "\n" + "\n".join(ledger_lines)
    body = re.split(r"(?m)^\s*(?:判断模板|提交模板|judgment_template)\s*[:：]", body, maxsplit=1)[0]
    body = _DOCS.sub("", _DENIED.split(body, maxsplit=1)[0])
    if script == "slowsql.py":
        for idx, arg in enumerate(args):
            if arg == "--threshold" and idx + 1 < len(args) and re.fullmatch(r"\d+(?:\.\d+)?", args[idx+1]):
                body += f"\n查询耗时筛选阈值 {args[idx+1]} ms"
    counts = []
    for sql_id, sql in _native_sql(script, args, body):
        measured = _function_counts(sql)
        if measured is not None:
            total, outer = measured
            counts.append((sql_id, frozenset(total), frozenset(outer)))
    live_lock = ((script == "diagnose.py" and _script_action(args) == "triage") or
                 (script == "lockwait.py" and not {"--from", "--to", "--history"}.intersection(args)))
    pages = _plan_table_pages(script, body)
    return _ObservedFacts(body, counts, live_lock, pages) if counts or live_lock or pages else body


def _read_output(body):
    content = re.search(r"<content>(.*?)</content>", body, re.S)
    if content:
        body = content[1]
    body = re.sub(r"(?m)^\s*(?:\d+[:|]\s*|\d+\s*→\s*)", "", body)
    body = re.sub(r"(?m)^\s*\((?:End of file|Showing lines)[^\n]*", "", body)
    return body


def _partial_json(body):
    # 读取工具按行分页时只接收自己完整、标明来源的采样字段，缺少上下文的自由正文不入账。
    fields = r"start_time|collected_at|sampled_at|stats_reset_at|snapshot_id|timestamp|sql_id|sessionid|pid"
    pattern = rf'(?m)^\s*"({fields})"\s*:\s*("(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?)\s*,?\s*$'
    return "\n".join(str(json.loads(val)) for _, val in re.findall(pattern, body))


def _reference_lines(body, official, args):
    wrapper = re.fullmatch(r"<path>" + re.escape(_HEALTH_REFERENCE) +
                           r"</path>\n<type>file</type>\n<content>\n(.*?)\n</content>", body.strip(), re.S)
    if not wrapper:
        return ()
    returned = wrapper[1].splitlines()
    if returned and re.fullmatch(r"\((?:End of file - total \d+ lines|Showing lines [^()]+)\)", returned[-1]):
        returned.pop()
        if returned and not returned[-1]:
            returned.pop()
    indices = []
    for entry in returned:
        line = re.fullmatch(r"([1-9]\d*): (.*)", entry)
        if not line:
            return ()
        index = int(line[1]) - 1
        if index >= len(official) or official[index] != line[2] or (indices and index != indices[-1] + 1):
            return ()
        indices.append(index)
    if "offset" in args and (not indices or indices[0]+1 != args["offset"]):
        return ()
    return frozenset(indices)


def _threshold_source(body, args):
    try:
        official = _VERIFIER_REFERENCE.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return ""
    returned = _reference_lines(body, official, args)
    if not returned:
        return ""
    thresholds = []
    for index, line in enumerate(official):
        cells = [field.strip() for field in line.strip("|").split("|")]
        if len(cells) != 5 or not re.fullmatch(r"`[A-Z][A-Z0-9_]*`", cells[-1]):
            continue
        name = re.split(r"[(（]", cells[0], maxsplit=1)[0].strip()
        aliases = {name, cells[-1].strip("`")}
        bilingual = re.fullmatch(r"([一-鿿]{2,})\s+([A-Za-z_]+)", name)
        if bilingual:
            aliases.update(bilingual.groups())
        aliases = tuple(sorted(aliases))
        thresholds.append((name, aliases, "", "", ""))  # 只记录指标名，防不同指标借用同一个数。
        if index in returned:
            for level, cell in zip(("NOTICE", "WARN", "CRITICAL"), cells[1:4]):
                bound = re.fullmatch(r"([<>≤≥])\s*(\d+(?:\.\d+)?(?:%|ms|s|min|h|[KMGT]B)?)", cell)
                if bound:
                    thresholds.append((name, aliases, level, bound[1], bound[2]))
    if not any(row[2] for row in thresholds):
        return ""
    return _ObservedFacts("随版本发布的健康阈值参考", thresholds=tuple(thresholds))


def _document_facts(body):
    # 技能正文记载的固定采集范围是工具事实；命令例子及示意输出不作为本轮观测。
    prose = re.sub(r"(?ms)^\s*```.*?^\s*```", "", body)
    return "\n".join(m[0] for m in re.finditer(
        r"(?:本地|内置|固定)(?:的)?\s*\d+\s*(?:个|项|种)\s*(?:本地)?(?:采集器|维度|检查项|指标)|"
        r"(?:占比|比例|利用率)(?:超过|低于|大于|小于|上限为|阈值为)\s*\d+(?:\.\d+)?\s*%", prose))


def _written_paths(tool, args, command):
    if tool in ("edit", "write", "apply_patch"):
        paths = set(_REPORT_PATH.findall(str(args)))
        if _HEALTH_REFERENCE in str(args):
            paths.add(_HEALTH_REFERENCE)
        return paths
    if tool != "bash":
        return set()
    target = re.escape(_HEALTH_REFERENCE) + r"""(?=[\s'"]|$)"""
    if re.search(r"""(?:>>?|\btee(?:\s+-a)?|\b(?:cp|mv|sed\s+-i)\s+[^;|&\n]+)\s*['"]?""" + target, command):
        return {_HEALTH_REFERENCE}
    return {m[1] for m in re.finditer(r"(?:>>?|\btee(?:\s+-a)?\s+)\s*['\"]?(" + _REPORT_PATH.pattern + ")", command)} | {
        m[1] for m in re.finditer(r"\b(?:cp|mv)\s+[^;&|\n]*?\s+['\"]?(" + _REPORT_PATH.pattern + ")", command)}


def _knowledge_reads(command, skill_pattern, forbidden_heredoc):
    pieces = command.split(" && ")
    if len(pieces) < 2:
        return False
    for piece in pieces:
        parsed = _script_head(piece, skill_pattern, forbidden_heredoc)
        if not parsed or parsed[0] != "kb.py" or len(parsed[1]) != 2 or parsed[1][0] != "show":
            return False
    return True


def _success(body):
    if not isinstance(body, str) or not body.strip() or _ERROR.search(body):
        return False
    if body.lstrip().startswith("{"):
        try:
            parsed = json.loads(body)
        except ValueError:
            return True
        return (parsed.get("ok") is not False and not parsed.get("error")
                and parsed.get("status") not in ("failed", "rejected", "error", "cancelled", "timeout"))
    return True


def _observation_kind(name, args, command, available_paths, skill_pattern, forbidden_heredoc):
    if name == "skill" and re.fullmatch(r"gaussdb-[a-z-]+", str(args.get("name", ""))):
        return "document", None
    if name == "read" and args.get("filePath") == _HEALTH_REFERENCE:
        return "health_reference", None
    if name == "read" and args.get("filePath") in available_paths:
        return "read", None
    if name == "bash":
        skill = _script_head(command, skill_pattern, forbidden_heredoc)
        if skill:
            return "script", skill
        if _knowledge_reads(command, skill_pattern, forbidden_heredoc):
            return "output", None
        if _INBOX.fullmatch(command):
            return "inbox", None
        if command.startswith("cat ") and command[4:].strip() in available_paths:
            return "output", None
    return None, None


def _verified_tools(events, skill_pattern, forbidden_heredoc, question):
    paths = set()
    changed = set()
    for ev in events:
        if ev.get("error") or ev.get("exit_code") not in (None, 0, "0"):
            continue
        args = ev.get("args") or {}
        command = str(args.get("command", "")).strip()
        modified = _written_paths(ev["name"], args, command)
        if modified:
            changed.update(modified)
            continue
        kind, skill = _observation_kind(ev["name"], args, command, paths - changed, skill_pattern, forbidden_heredoc)
        if not kind:
            continue
        body = ev.get("output")
        if callable(body):
            body = body()  # 会话库只在确认是合规观察后才读这个零件的 stdout。
        if not _success(body):
            continue
        raw = body
        if kind == "document":
            body = _document_facts(body)
        elif kind == "health_reference":
            body = _threshold_source(body, args) if _HEALTH_REFERENCE not in changed else ""
        elif kind == "read":
            body = _read_output(body)
            if args["filePath"].endswith(".json"):
                try:
                    json.loads(body)
                except ValueError:
                    body = _partial_json(body)
        elif kind == "script":
            body = _skill_output(*skill, body, command, question)
        elif kind == "inbox":
            files = sum(line.startswith("-") for line in body.splitlines())
            body += f"\n目录列出 {files} 个文件"
        if body:
            paths.update(p for p in _REPORT_PATH.findall(body) if ".." not in p)
            yield {"name": ev["name"], "args": args, "output": raw, "facts": body}


def observations(events, skill_pattern, forbidden_heredoc, question=""):
    for ev in _verified_tools(events, skill_pattern, forbidden_heredoc, question):
        yield _content(ev["facts"])


def _successful_result(result):
    for data in (result, result.get("extra") or {}):
        if data.get("error") or data.get("is_error") or data.get("status") in (
                "failed", "error", "cancelled", "canceled", "timed_out", "timeout", "denied", "rejected"):
            return False
        if any(data.get(k) not in (None, 0, "0") for k in ("exit_code", "returncode")):
            return False
    return True


def _task_window(db, parent, call, header):
    """核对正式 ATIF 的调用、问题和机器回执，从当次已完成委派读取执行区间。"""
    rows = db.execute("""
        SELECT json_extract(data,'$.state.time.start'), json_extract(data,'$.state.time.end')
          FROM part WHERE session_id=? AND json_extract(data,'$.type')='tool'
           AND json_extract(data,'$.tool')='task' AND json_extract(data,'$.state.status')='completed'
           AND coalesce(json_extract(data,'$.callID'),id)=?
           AND json_extract(data,'$.state.input.subagent_type')='gsdb-worker'
           AND json_extract(data,'$.state.input.prompt') IS ?
           AND rtrim(substr(json_extract(data,'$.state.output'), 1,
                     instr(json_extract(data,'$.state.output') || char(10),char(10))-1),char(13))=?
        """, (parent, call["tool_call_id"], call["arguments"].get("prompt"), header)).fetchall()
    if len(rows) == 1 and all(isinstance(t, (int, float)) for t in rows[0]) and rows[0][0] <= rows[0][1]:
        return rows[0]
    return None


def _part_output(db, child, part_id):
    row = db.execute("SELECT json_extract(data,'$.state.output') FROM part WHERE session_id=? AND id=?",
                     (child, part_id)).fetchone()
    return row[0] if row else ""


def _archived_events(db, parent, child, window):
    # 子会话可以重复委派；只取属于本次调用时段、确实完成的零件。
    rows = db.execute("""
        SELECT p.id, json_extract(p.data,'$.tool'), json_extract(p.data,'$.state.input'),
               coalesce(json_extract(p.data,'$.state.metadata.exit'),json_extract(p.data,'$.state.metadata.exitCode'),
                        json_extract(p.data,'$.state.metadata.returncode'))
          FROM session AS s JOIN part AS p ON p.session_id=s.id
         WHERE s.parent_id=? AND s.id=? AND json_extract(p.data,'$.type')='tool'
           AND json_extract(p.data,'$.tool') IN ('bash','read','skill','edit','write','apply_patch')
           AND json_extract(p.data,'$.state.status')='completed'
           AND json_extract(p.data,'$.state.time.start')>=?
           AND json_extract(p.data,'$.state.time.end') BETWEEN json_extract(p.data,'$.state.time.start') AND ?
         ORDER BY json_extract(p.data,'$.state.time.start'),p.id
        """, (parent, child, *window))
    for part_id, tool, inputs, exit_code in rows:
        args = json.loads(inputs) if isinstance(inputs, str) else None
        if isinstance(args, dict):
            yield {"name": tool, "args": args, "exit_code": exit_code, "output": partial(_part_output, db, child, part_id)}


def _archived_tools(path, parent, child, call, header, skill_pattern, forbidden_heredoc, question):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            window = _task_window(db, parent, call, header)
            if window:
                yield from _verified_tools(_archived_events(db, parent, child, window), skill_pattern, forbidden_heredoc, question)
    except (OSError, sqlite3.Error, ValueError):
        return


def _successful_steps(traj):
    for step in (traj or {}).get("steps", []):
        if step.get("source") == "agent":
            results = [r for r in (step.get("observation") or {}).get("results", []) if _successful_result(r)]
            yield {**step, "observation": {"results": results}}


def _delegations(traj):
    for step in _successful_steps(traj):
        calls = {tc["tool_call_id"]: tc for tc in step.get("tool_calls", []) if tc.get("tool_call_id")
                 and tc.get("function_name") == "task" and (tc.get("arguments") or {}).get("subagent_type") == "gsdb-worker"}
        for res in step["observation"]["results"]:
            call = calls.get(res.get("source_call_id"))
            content = res.get("content")
            if call and isinstance(content, str):
                header = content.partition("\n")[0].rstrip("\r")
                match = _TASK_RECEIPT.fullmatch(header)
                if match:
                    yield call, res, header, match[1]


def branch_tools(traj, tool_events, skill_pattern, forbidden_heredoc, question, db_path=None):
    """数字检查和评委使用相同的父子关联、成功条件和允许的工具来源。"""
    parent = (traj or {}).get("session_id")
    path = Path(db_path) if db_path else None
    for call, result, header, child_id in _delegations(traj):
        if isinstance(parent, str) and parent.startswith("ses_") and path and path.is_file():
            records = _archived_tools(path, parent, child_id, call, header, skill_pattern, forbidden_heredoc, question)
            for ev in records:
                yield call["tool_call_id"], child_id, ev
        else:
            child = result.get("subagent_trajectory")
            if isinstance(child, dict) and child.get("session_id") == child_id and child.get("parent_id", parent) == parent:
                records = tool_events({"steps": _successful_steps(child)})
                for ev in _verified_tools(records, skill_pattern, forbidden_heredoc, question):
                    yield call["tool_call_id"], child_id, ev
                yield from branch_tools(child, tool_events, skill_pattern, forbidden_heredoc, question)


def trajectory_observations(traj, tool_events, skill_pattern, forbidden_heredoc, question, db_path=None):
    """正式 Harbor 由主轨迹定位 trial 内的子工具回包；离线归档可附经宿主采集的子轨迹。"""
    yield from observations(tool_events({"steps": _successful_steps(traj)}), skill_pattern, forbidden_heredoc, question)
    for _, _, ev in branch_tools(traj, tool_events, skill_pattern, forbidden_heredoc, question, db_path):
        yield _content(ev["facts"])
