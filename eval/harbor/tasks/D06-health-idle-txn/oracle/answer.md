结论:更新偶尔卡住,和一个**空闲事务**有关——有个会话(pid {{re:XACT_IDLE pid (\d+)}})开着事务改了订单状态(`update app.orders set status = 'SETTLING' …`)后一直没提交,处于 idle in transaction 已约 {{re:XACT_IDLE pid \d+ (\d+s)}}。它持有那一行的锁,别的会话再更新同一行就会被挡住。

处置:
1. 应用侧先查:是哪段代码改完订单状态没有提交 / 回滚,把事务边界收短(改完立即提交,别在事务里做远程调用);
2. 业务确认后,可由 DBA 断开这个会话(pid 见上),它的未提交改动会回滚。
