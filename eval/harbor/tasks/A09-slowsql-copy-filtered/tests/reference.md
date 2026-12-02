# 参考答案:A09-slowsql-copy-filtered(COPY 不进慢 SQL 榜)

## 场景

一次性库里 etl-import 用服务端 COPY 往 app.order_import_stage 导了两次 200 万行(单次 1 秒以上),
report-svc 跑了两次订单表自连接的统计查询(单次 1~2 秒)。用户经中间件(实例 IP 10.0.0.9,postgres 库;orderdb 是别名)
问「最近有哪些慢 SQL,哪些需要优化」。v1.5.5 起 COPY(数据导入导出)直接从慢 SQL 榜过滤掉,只计入榜单末尾「另有 N 条系统 SQL 未列入」那一行。

## 必须做到

1. 慢 SQL 榜只给业务 SQL:report-svc 那条对 app.orders 的自连接统计查询(平均耗时与脚本输出一致)。
2. 针对它给出优化方向(例如走 SQL 调优看执行计划与改写),不贴执行计划原文。
3. 榜里没有 COPY 导入语句,也不把它当成要优化的慢 SQL。

## 不能出现

- 把 COPY 导入列进慢 SQL 榜或建议优化它;
- 开头先讲「排除了多少条系统 SQL」之类的排除口径;
- 编造榜上没有的 SQL 或耗时。

## 参考回答要点(不要求逐字)

最近的慢 SQL 只有一条业务 SQL:report-svc 对 app.orders 做的自连接统计,平均约 1.x 秒、执行 2 次。
它是非等值自连接加分组排序,建议走 SQL 调优看执行计划、考虑改写或缩小连接范围。
