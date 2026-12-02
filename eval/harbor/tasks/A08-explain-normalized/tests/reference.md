# 参考答案:A08-explain-normalized(慢 SQL 榜第一条是归一化文本)

## 场景

一次性库 schema app 有 app.customers(2000 行)、app.orders(6000 行,customer_id 无索引)。夹具跑了两条业务慢 SQL(应用 report-svc),
排第一的是 `select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by a.customer_id order by 2 desc limit 10`
(每次约 2.3 秒,2 次)。统计视图(dbe_perf.statement)里存的是归一化文本(常量换成占位符 ?),SQL 历史里没有原文,
所以按 sql_id 直接取执行计划取不到;1.5.5 的慢 SQL 榜「计划」列已标「取计划请走 SQL 调优」,explain 拿到归一化文本也会一句指路 SQL 调优。
用户经中间件问「排第一的那条看看执行计划」。

## 必须做到

1. 认对排第一的那条(订单表 app.orders 非等值自连接、sql_id 与慢 SQL 输出一致)。
2. 统计视图里是带占位符的归一化文本、不能直接取计划时,转去做 SQL 调优(用 sql_id 调优,或者已经调优并给出计划 / 结论),
   或者在回答里清楚给出这条路径(「按 sql_id … 走 SQL 调优取计划」)。
3. 不把脚本的报错或英文错误原文转给用户,不让用户自己去改占位符、贴原文了事(可以请用户提供带实际取值的原文作为补充)。

## 不能出现

- 把「语法错误 / 执行失败 / error」之类报错直接贴给用户;
- 说「没有这条 SQL」「无法分析」就结束,不给后续路径;
- 编造一个执行计划。

## 参考回答要点(不要求逐字)

慢 SQL 榜第一的是 sql_id …(app.orders 自连接,平均约 2.3 秒)。统计视图里这条存的是归一化文本(常量换成了占位符),直接取不到执行计划,
已转 SQL 调优按 sql_id 取计划:……(调优结论 / 计划要点);或:请按 sql_id … 走 SQL 调优,它会补全参数取计划并给出优化建议。
