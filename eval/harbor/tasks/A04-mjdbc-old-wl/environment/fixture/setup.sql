-- 以 omm 执行(ON_ERROR_STOP)。与现场一致:实例默认库 postgres 是 A/PG 兼容,业务库 appdb 是 B 兼容
-- (现场是 M 兼容;本地 openGauss lite 没有 M,用 B 代替 —— 中间件替身 --m-jdbc 对 B / M 一视同仁)。
-- health.unused_index 属于业务库类脚本,带 dbName 切到 appdb 执行;旧白名单里它的 indisprimary / indisunique 是布尔列,
-- 经 --m-jdbc 取回来就是 [B@…。这里造一张带「大而未用」二级索引的明细表(unused_index 只看 >10MB 的索引)。
create database appdb dbcompatibility 'B';
\c appdb
create schema app;
create table app.customers(id int primary key, name varchar(64) not null, city varchar(32), created_at timestamp default now());
create table app.orders(id int primary key, customer_id int not null, status varchar(16) not null,
                        amount numeric(12,2), created_at timestamp default now());
create table app.order_items(id int primary key, order_id int not null, sku varchar(40) not null, qty int not null);
insert into app.customers(id, name, city) select g, concat('cust-', g), concat('city-', g % 30) from generate_series(1, 2000) g;
insert into app.orders(id, customer_id, status, amount) select g, 1 + g % 2000, case when g % 10 = 0 then 'PAID' else 'NEW' end, (g % 97) * 10
  from generate_series(1, 20000) g;
insert into app.order_items(id, order_id, sku, qty) select g, 1 + g % 20000, md5(g::text), 1 + g % 5 from generate_series(1, 400000) g;
create index idx_orders_customer on app.orders(customer_id);
create index idx_items_sku on app.order_items(sku);
analyze app.customers;
analyze app.orders;
analyze app.order_items;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
