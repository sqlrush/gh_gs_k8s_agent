-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
create schema app;
create table app.customers(id int primary key, name varchar(40) not null, region varchar(16) not null, level int not null);
insert into app.customers select g, 'cust_' || g, (array['east','west','north','south'])[1 + g % 4], g % 5 from generate_series(1, 2000) g;
create table app.orders(id int primary key, customer_id int not null, status varchar(16) not null, amount numeric(12,2) not null, created_at timestamp not null default now());
insert into app.orders(id, customer_id, status, amount) select g, 1 + g % 2000, (array['NEW','PAID','SHIPPED','CLOSED'])[1 + g % 4], (g % 97) * 10 + 5 from generate_series(1, 6000) g;
analyze app.customers;
analyze app.orders;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
-- 订单事件流水 200 万行:报表按店铺汇总时开并行(query_dop=4),CPU 时间会超过耗时
create table app.order_events(id int primary key, shop_id int not null, payload text not null);
insert into app.order_events select g, g % 1000, md5(g::text) from generate_series(1, 2000000) g;
analyze app.order_events;
grant select on app.order_events to gaussdb;
