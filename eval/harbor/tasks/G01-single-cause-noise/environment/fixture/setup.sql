-- 在 postgres 库里以 omm 执行。业务对象放 schema app,授权只读给 gaussdb。
create schema app;
create table app.orders(
  id int primary key,
  order_no varchar(32) not null,
  customer_id int not null,
  status varchar(16) not null,
  amount numeric(12,2),
  updated_at timestamp default now()
);
insert into app.orders(id, order_no, customer_id, status, amount)
select g, 'ORD' || lpad(g::text, 8, '0'), g % 500, 'NEW', (g % 97) * 10
from generate_series(1, 5000) g;
create index idx_orders_order_no on app.orders(order_no);
analyze app.orders;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
create table app.t_quartz(id int primary key, payload varchar(64)) with (autovacuum_enabled = true);
insert into app.t_quartz select g, 'job-' || g from generate_series(1, 2000) g;
update app.t_quartz set payload = 'job-v2-' || id;
update app.t_quartz set payload = 'job-v3-' || id;
grant select on app.t_quartz to gaussdb;
