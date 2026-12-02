-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 一个普通的小订单库:订单 2 万行、顾客 2000 行,统计信息已收集,不造任何异常。
create schema app;
create table app.customers(id int primary key, name varchar(64) not null, city varchar(32), created_at timestamp default now());
create table app.orders(id int primary key, customer_id int not null, status varchar(16) not null,
                        amount numeric(12,2), created_at timestamp default now());
insert into app.customers(id, name, city) select g, 'cust-' || g, 'city-' || (g % 30) from generate_series(1, 2000) g;
insert into app.orders(id, customer_id, status, amount) select g, 1 + g % 2000, case when g % 10 = 0 then 'PAID' else 'NEW' end, (g % 97) * 10
  from generate_series(1, 20000) g;
create index idx_orders_customer on app.orders(customer_id);
analyze app.customers;
analyze app.orders;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
