# 系统视图列字典

`catalog_columns.json`：白名单检索用的系统视图列字典（通用知识，只存名字）。

- `views`：视图或表 → 列名（按列序）；`pg_catalog` 下的写不带模式的名字，`information_schema`、`dbe_perf` 下的写成「模式.名字」。
- `columns`：列名 → 含这一列的视图或表。
- `functions`：返回结果集的系统函数（审计类：`pg_query_audit`、`login_audit_messages`、`login_audit_messages_pid`）→ 输出列（按列序）。它们不在 `pg_class` 里，按 GaussDB 产品文档「安全函数」一节手工登记在 `gen_catalog_columns.py` 的 `FUNCTIONS`；加载时并进视图与列名反查，用于列名核对（「可能写错」的提示）与反查，不进「与现象相关的系统视图」。
- `source`：来源版本与生成信息。

来源：openGauss-lite 5.0.3（build 89d144c2）实例中 `pg_catalog`、`information_schema`、`dbe_perf` 三个模式下全部视图与表（relkind r、v）的列，共 487 个视图或表、1793 个列名，生成于 2026-12-17。
GaussDB 与之同源，个别视图的列可能有出入，所以字典只用来**补充**匹配：列名反查视图、展开条目里的 `SELECT *`、提示「列 X 属于视图 Y」，不据此判定某个条目不能执行。

重新生成（只用标准库；`--container` 用容器里的 gsql 以 omm 身份本地连接，不映射端口、不需要口令）：

```bash
docker run -d --name <临时名> -e GS_PASSWORD=<临时口令> enmotech/opengauss-lite:5.0.3
python3 gen_catalog_columns.py --container <容器 ID> --out catalog_columns.json
docker stop <容器 ID> && docker rm <容器 ID>
```

也可以先用 `--print-sql` 打出导出 SQL，在任一实例上以 `gsql -A -t -F '|'` 执行，再用 `--from-text <导出文本> --product "<版本说明>"` 生成。
