内存高是报表作业 report-job 的一个会话在跑订单明细自连接(unique_sql_id {{re:unique_sql_id (\d+)}}):哈希连接把约 1.3GB 的哈希表留在内存里(会话级 work_mem 设了 2GB)。

处置:让报表作业改写或分批这条 SQL、把会话级 work_mem 调回合理值、错开高峰;急需释放内存时由 DBA 取消这条语句。
