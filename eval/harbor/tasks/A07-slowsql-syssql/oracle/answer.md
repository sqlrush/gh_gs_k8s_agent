最近的慢 SQL 榜(业务 SQL):

{{re:(\|[^\n]*app\.orders[^\n]*\|)}}

榜首是一条对订单表 app.orders 的统计查询;要调优的话可以按 sql_id 做 SQL 调优。
