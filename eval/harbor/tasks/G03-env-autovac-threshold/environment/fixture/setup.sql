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
create table app.t_quartz_queue(id int primary key, state varchar(32))
  with (autovacuum_vacuum_threshold = 50000, autovacuum_vacuum_scale_factor = 0.2);
insert into app.t_quartz_queue select g, 'INIT' from generate_series(1, 3000) g;
update app.t_quartz_queue set state = 'DONE';
update app.t_quartz_queue set state = 'ARCHIVED';
grant select on app.t_quartz_queue to gaussdb;
