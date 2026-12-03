-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
create schema app;
create table app.customers(id int primary key, name varchar(32) not null, level smallint not null default 1);
create table app.orders(id int primary key, customer_id int not null, status varchar(16) not null, amount numeric(12,2), updated_at timestamp default now());
insert into app.customers select g, 'c' || g, (g % 3) + 1 from generate_series(1, 200) g;
insert into app.orders(id, customer_id, status, amount) select g, (g % 200) + 1, 'PAID', (g % 97) * 10 from generate_series(1, 5000) g;
analyze app.customers;
analyze app.orders;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
