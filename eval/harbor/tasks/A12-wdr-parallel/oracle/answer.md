# WDR 报告(快照 {{re:--begin (\d+) --end \d+}} → {{re:--begin \d+ --end (\d+)}})

**短结论**:这段时间最耗时、最耗 CPU 的都是报表应用 bi-report 那条按店铺汇总事件流水的 SQL(sql_id {{re:DB time:(\d+)}}),其次是一条订单表自连接的统计查询。

## Top SQL

1. **sql_id {{re:DB time:(\d+)}}**(bi-report):`select shop_id, count(*), max(md5(payload || …)) from app.order_events group by shop_id order by 2 desc limit 20`,窗口内跑了 14 次,耗时和 CPU 都排第一。它的 CPU 时间/耗时约 {{re:CPU 时间/耗时 (\d+%)}}——这条语句开了并行,多个线程的 CPU 时间累加在同一条语句上,所以 CPU 时间超过耗时是正常的,不是统计错误。
2. **sql_id {{re:\| (\d+) \|[^\n]*from app\.orders a}}**:订单表 app.orders 自连接后按 customer_id 计数的统计查询,跑了 1 次,串行执行,CPU 与耗时基本相当。

## 建议

- bi-report 的按店铺汇总:评估调用频率与并行度,考虑做预聚合,或放到业务低峰跑。
- 订单表自连接那条:按 sql_id 做 SQL 调优,看能否改写掉自连接。
