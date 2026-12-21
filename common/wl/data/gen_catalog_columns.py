#!/usr/bin/env python3
"""生成系统视图列字典 catalog_columns.json(白名单检索用:列名反查视图、SELECT * 展开、视图纠错)。

来源:一个 openGauss 实例里 pg_catalog、information_schema、dbe_perf 三个模式下全部视图与表的列(按列序)。
只存名字:视图 → 列、列 → 视图;pg_catalog 下的写不带模式的名字,另外两个模式写成「模式.名字」。

两种用法(只用标准库):
  # 1) 直接从容器里导(用容器里的 gsql,以 omm 身份本地连接;不映射端口、不需要口令)
  python3 gen_catalog_columns.py --container <容器 ID> --out catalog_columns.json
  # 2) 已经导出的文本(每行 模式|名字|列|列序,与 --print-sql 的输出格式一致)
  python3 gen_catalog_columns.py --from-text rows.txt --product "openGauss-lite 5.0.3" --out catalog_columns.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
from typing import Dict, Iterable, List, Sequence, Tuple

SCHEMAS = ("pg_catalog", "information_schema", "dbe_perf")
SQL = ("SELECT n.nspname, c.relname, a.attname, a.attnum FROM pg_class c "
       "JOIN pg_namespace n ON n.oid = c.relnamespace JOIN pg_attribute a ON a.attrelid = c.oid "
       "WHERE n.nspname IN ('pg_catalog', 'information_schema', 'dbe_perf') AND c.relkind IN ('r', 'v') "
       "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY 1, 2, 4;")
VERSION_SQL = "SELECT version();"
Row = Tuple[str, str, str, int]
# 返回结果集的系统函数(审计类):不在 pg_class 里,按 GaussDB 产品文档「安全函数」一节的输出列手工登记(按列序)。
# 只用于列名核对(草稿里的列在不在这个来源里、可能写错的提示)与列名反查,不进「与现象相关的系统视图」。
FUNCTIONS: Dict[str, Tuple[str, ...]] = {
    "pg_query_audit": ("time", "type", "result", "userid", "username", "database", "client_conninfo", "object_name",
                       "detail_info", "node_name", "thread_id", "local_port", "remote_port"),
    "login_audit_messages": ("username", "database", "logintime", "mytype", "result", "client_conninfo"),
    "login_audit_messages_pid": ("username", "database", "logintime", "mytype", "result", "client_conninfo",
                                 "backendid"),
}


def _gsql(container: str, sql: str) -> str:
    cmd = ["docker", "exec", "-i", "-u", "omm", container, "bash", "-lc",
           "gsql -d postgres -A -t -F '|' -v ON_ERROR_STOP=1"]
    done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=120)
    if done.returncode != 0:
        raise SystemExit("gsql 失败(rc=%d):%s" % (done.returncode, done.stderr.strip()[:500]))
    return done.stdout


def _product(version_text: str) -> str:
    """version() 的输出去掉括号、折叠空白,例如 openGauss-lite 5.0.3 build 89d144c2 compiled at …。"""
    return " ".join(version_text.replace("(", " ").replace(")", " ").split())


def parse_rows(text: str) -> List[Row]:
    rows: List[Row] = []
    for line in text.splitlines():
        parts = line.strip().split("|")
        if len(parts) != 4 or not parts[3].strip().isdigit():
            continue
        rows.append((parts[0].strip(), parts[1].strip(), parts[2].strip(), int(parts[3])))
    return rows


def view_name(schema: str, rel: str) -> str:
    return rel.lower() if schema == "pg_catalog" else "%s.%s" % (schema.lower(), rel.lower())


def build(rows: Iterable[Row], product: str) -> Dict[str, object]:
    views: Dict[str, List[str]] = {}
    for schema, rel, col, _num in sorted(rows, key=lambda r: (r[0], r[1], r[3])):
        name = view_name(schema, rel)
        cols = views.get(name, [])
        views[name] = cols if col.lower() in cols else cols + [col.lower()]
    columns: Dict[str, List[str]] = {}
    for name in sorted(views):
        for col in views[name]:
            columns[col] = columns.get(col, []) + [name]
    source = {"product": product, "schemas": list(SCHEMAS), "relkinds": "视图与表(r、v)",
              "generated_at": datetime.date.today().isoformat(), "generator": "gen_catalog_columns.py",
              "views": len(views), "columns": len(columns), "functions": len(FUNCTIONS)}
    return {"source": source, "views": dict(sorted(views.items())), "columns": dict(sorted(columns.items())),
            "functions": {name: list(cols) for name, cols in sorted(FUNCTIONS.items())}}


def _args(argv: Sequence[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="生成系统视图列字典 catalog_columns.json")
    p.add_argument("--container", help="openGauss 容器 ID(用容器里的 gsql 导出)")
    p.add_argument("--from-text", help="已导出的文本:每行 模式|名字|列|列序")
    p.add_argument("--product", default="", help="来源版本说明(用 --container 时自动取 version())")
    p.add_argument("--out", default="catalog_columns.json")
    p.add_argument("--print-sql", action="store_true", help="只打印导出用的 SQL")
    return p.parse_args(argv)


def main(argv: Sequence[str]) -> int:
    a = _args(argv)
    if a.print_sql:
        print(SQL)
        return 0
    if bool(a.container) == bool(a.from_text):
        raise SystemExit("--container 与 --from-text 二选一")
    if a.container:
        text, product = _gsql(a.container, SQL), a.product or _product(_gsql(a.container, VERSION_SQL))
    else:
        with open(a.from_text, encoding="utf-8") as fh:
            text, product = fh.read(), a.product
    rows = parse_rows(text)
    if not rows:
        raise SystemExit("没有读到任何列(检查导出结果)")
    data = build(rows, product)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, separators=(",", ":"), sort_keys=False)
        fh.write("\n")
    print("写入 %s:视图 %d 个、列名 %d 个" % (a.out, data["source"]["views"], data["source"]["columns"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
