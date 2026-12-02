-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 订单 20 万行、订单明细 80 万行;明细的 sku 没有索引。负载与快照在 scenario.sh 里造。
create schema app;
create table app.orders(id bigint primary key, customer_id int not null, status varchar(16) not null,
                        amount numeric(12,2) not null, created_at timestamp not null);
insert into app.orders
select g, g % 3000, (array['NEW','PAID','SHIPPED','DONE'])[1 + g % 4], (g % 997) * 3.5,
       timestamp '2026-11-01' + (g % 2592000) * interval '1 second'
from generate_series(1, 200000) g;
create table app.order_items(id bigint primary key, order_id bigint not null, sku varchar(20) not null,
                             qty int not null, price numeric(10,2) not null);
insert into app.order_items
select g, 1 + g % 200000, 'SKU-' || (g % 5000), 1 + g % 5, (g % 300) * 1.1 from generate_series(1, 800000) g;
analyze app.orders;
analyze app.order_items;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
