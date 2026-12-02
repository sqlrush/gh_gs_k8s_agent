-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 订单表 100 万行,order_no 高基数(每行唯一)但没有索引;灌完 ANALYZE,统计是新的。
create schema app;
create table app.orders(
  id bigint primary key,
  order_no varchar(20) not null,
  customer_id int not null,
  status varchar(16) not null,
  amount numeric(12,2) not null,
  created_at timestamp not null
);
insert into app.orders
select g, 'ON' || lpad(g::text, 10, '0'), g % 50000, (array['NEW','PAID','SHIPPED','DONE'])[1 + g % 4],
       (g % 997) * 3.5, timestamp '2026-11-01' + (g % 2592000) * interval '1 second'
from generate_series(1, 1000000) g;
analyze app.orders;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
