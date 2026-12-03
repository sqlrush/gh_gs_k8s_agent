结论:这条 SQL 本身只是调用函数 `app.calc_settlement`,慢在函数内部,要按**存储过程调优**来看,单看这条 SELECT 调不出东西。

函数里逐行循环 `select amount, status from app.payments where merchant_id = p_merchant`,在过程里一条条累加 PAID / REFUND 的金额——行数一多就慢。

建议(先应用侧):
1. 把循环改成一条聚合:`sum(case when status = 'PAID' then amount when status = 'REFUND' then -amount else 0 end)`,由数据库一次算完;
2. 确认 app.payments 在 merchant_id 上有合适的索引,统计信息是新的;
3. 改写后按存储过程调优再对比一次耗时。
