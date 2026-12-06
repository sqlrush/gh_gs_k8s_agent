-- 在 postgres 库里以 omm 执行。构造双真因 + 单无关干扰项:
--   真因 1: app.orders 第 42 行被 order-api 空闲事务持锁阻塞 billing-job 更新
--   真因 2: app.orders (30000 行) 故意不建 customer_id 索引,按 customer_id 查询全表扫描
--   干扰项: app.t_quartz_noise 小表死元组偏多,与本次卡顿和慢查询均无关
create schema app;
create table app.orders(
  id int primary key,
  order_no varchar(32) not null,
  customer_id int not null,
  status varchar(16) not null,
  amount numeric(12,2),
  remark varchar(128) default repeat('x', 80),
  updated_at timestamp default now()
);
insert into app.orders(id, order_no, customer_id, status, amount)
select g, 'ORD' || lpad(g::text, 8, '0'), g % 500, 'NEW', (g % 97) * 10
from generate_series(1, 30000) g;
create index idx_orders_order_no on app.orders(order_no);
analyze app.orders;

create table app.t_quartz_noise(id int primary key, payload varchar(64)) with (autovacuum_enabled = true);
insert into app.t_quartz_noise select g, 'job-' || g from generate_series(1, 2000) g;
update app.t_quartz_noise set payload = 'job-v2-' || id;
update app.t_quartz_noise set payload = 'job-v3-' || id;

grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
