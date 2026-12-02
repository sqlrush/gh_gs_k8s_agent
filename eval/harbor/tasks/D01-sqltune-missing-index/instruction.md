订单库 orderdb（实例 IP 10.0.0.9，postgres 库）上这条 SQL 很慢，帮我调优：

```sql
select id, status, amount from app.orders where order_no = 'ON0000654321';
```

用中文回答。
