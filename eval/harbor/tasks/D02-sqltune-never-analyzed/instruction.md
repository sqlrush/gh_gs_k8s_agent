订单库 orderdb（实例 IP 10.0.0.9，postgres 库）上这条查商户最近支付的 SQL 很慢，帮我调优：

```sql
select id, amount, paid_at from app.payments where merchant_id = 4242 and status = 'PAID' order by paid_at desc limit 20;
```

用中文回答。
