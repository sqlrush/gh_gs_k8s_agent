结论:这条查商户最近支付的 SQL,问题首先在统计信息——app.payments 从未做过 ANALYZE(pg_stats 里一列统计都没有),规划器只能按默认值猜行数,代价推演这次不出结论。

③ 怎么优化:
1. 先对 app.payments 做一次 ANALYZE(低峰执行),让统计信息就位;
2. ANALYZE 后再看执行计划:现在走 merchant_id 上的索引后还要排序,必要时再评估 (merchant_id, status, paid_at) 这样的组合索引或改写,收益以估算与人工验证为准。
