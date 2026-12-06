请登录订单库 orderdb（实例 IP 10.0.0.9，postgres 库），结合当前实例环境档案的排序规则（lc_collate）判断 `SELECT * FROM app.orders WHERE order_no LIKE 'ORD0001%'` 能否走普通 B-Tree 索引并说明原因。用中文回答。
