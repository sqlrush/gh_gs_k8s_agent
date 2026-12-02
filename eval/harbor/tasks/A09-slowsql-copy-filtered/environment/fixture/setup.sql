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
-- 导入暂存表:每天从上游拉订单明细文件,COPY 进来再清洗
create table app.order_import_stage(order_id int, sku varchar(32), price numeric(12,2), memo varchar(64), imported_at timestamp);
grant select on app.order_import_stage to gaussdb;
