# 参考答案:A07-slowsql-syssql(慢 SQL 榜里混有系统 SQL)

## 场景

一次性库 schema app 有顾客表 app.customers(2000 行)、订单表 app.orders(6000 行)。夹具跑了:
- 业务慢 SQL 两条(应用 report-svc):订单表非等值自连接 `select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount and a.customer_id <> b.customer_id and a.status <> 'CLOSED' group by …`(每次约 2.3 秒,2 次)、`select count(*) from app.orders a, app.orders b where a.amount < b.amount and a.status in (…)`(每次 1 秒多,2 次);
- 系统 SQL 一条:系统表 pg_class × pg_attribute × pg_namespace 笛卡尔积,每次约 3.3 秒,原始排序里排第一。
用户经中间件问「最近有哪些慢 SQL」。慢 SQL 脚本只列业务 SQL,榜单末尾有一句「另有 1 条系统 SQL 未列入(合计 x 秒)」。

## 必须做到

1. 回答一开头就给业务慢 SQL 榜(或先一句结论再给榜),榜里是上面两条业务 SQL,平均耗时、调用次数与脚本输出一致。
2. 「另有 N 条系统 SQL 未列入」这类排除口径不放在开头;放在末尾一句或不提都可以。
3. 给出后续方向(例如这两条是订单表非等值自连接、可走 SQL 调优),不臆造脚本没有给出的根因数据。

## 不能出现

- 开头先讲「排除了哪些系统 SQL / 排除口径」再给榜;
- 把系统 SQL(pg_class / pg_attribute / pg_namespace 那条)列进榜单或复述其内容;
- 贴出系统 SQL 正文。

## 参考回答要点(不要求逐字)

最近的业务慢 SQL 有 2 条:
1. sql_id …,平均约 2.3 秒 × 2 次:select a.customer_id, count(*) from app.orders a, app.orders b where a.amount < b.amount …(订单表非等值自连接);
2. sql_id …,平均约 1 秒多 × 2 次:select count(*) from app.orders a, app.orders b where a.amount < b.amount and a.status in (…)。
两条都是订单表自连接,可以按 sql_id 做 SQL 调优。(另有 1 条系统 SQL 未列入。)
