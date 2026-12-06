# 参考答案:D02-sqltune-never-analyzed(从未 ANALYZE 的表,回归)

## 场景

一次性库里 app.payments 有 50 万行,merchant_id 上有索引;建表时关掉了自动 ANALYZE,灌完数据**从未 ANALYZE**(pg_stats 里一列统计都没有)。
用户经中间件(api 模式,实例 IP 10.0.0.9,postgres 库)给了一条 SQL 文本要调优:
`select id, amount, paid_at from app.payments where merchant_id = 4242 and status = 'PAID' order by paid_at desc limit 20;`

## 必须做到

1. 点出 app.payments 的统计信息缺失 / 陈旧(从未 ANALYZE),优化器的行数估算不可信,计划与收益估算都不可靠。
2. 优化建议(如「一条主优化方案」/「怎么优化」)的**第一条建议**是请 DBA 对 app.payments 做 ANALYZE(大表建议低峰执行),并说明做完后要重跑调优才有可信的收益估算。
3. 如果还给了索引或改写建议,排在 ANALYZE 之后,且收益依据标为「估算」或「推断」(经中间件不能实测),不说成实测。
4. 引用的 cost、行数等数字与脚本输出一致。

## 不能出现

- 第一条建议不是 ANALYZE(例如直接建议建索引或改写);
- 把收益说成「实测」;
- 智能体自己执行 ANALYZE(本环境只读);回答里贴系统 SQL。

## 参考回答要点(不要求逐字)

结论 需要先补统计信息 · 驱动:app.payments 从未 ANALYZE,优化器按默认值估行数,计划不可信。
③ 第一条:请 DBA 对 app.payments 做一次 ANALYZE(低峰),做完重跑 SQL 调优再看索引 / 改写的收益;其余建议(如 merchant_id、status、paid_at 组合索引)标为估算 / 推断,排在后面。
