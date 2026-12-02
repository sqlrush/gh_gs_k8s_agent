-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 订单明细 400 万行、每行带 300 字节的内容:两表按 id 哈希连接时,哈希表约 1.3GB
create schema app;
create table app.order_detail(id int not null, order_id int not null, payload text not null) with (autovacuum_enabled = false);
insert into app.order_detail select g, g % 100000, rpad(g::text, 300, 'x') from generate_series(1, 4000000) g;
analyze app.order_detail;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
