-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 支付流水表 50 万行,建表时关掉自动 ANALYZE(光 autovacuum_enabled=false 挡不住自动 ANALYZE,阈值也要拉满),
-- 灌完数据**不** ANALYZE:pg_stats 里一列都没有 —— 「从未 ANALYZE」。merchant_id 上有索引,但没有统计,优化器只能瞎估。
create schema app;
create table app.payments(
  id bigint primary key,
  merchant_id int not null,
  status varchar(16) not null,
  amount numeric(12,2) not null,
  paid_at timestamp not null
) with (autovacuum_enabled = false, autovacuum_analyze_threshold = 2000000000, autovacuum_analyze_scale_factor = 100);
insert into app.payments
select g, g % 20000, (array['NEW','PAID','REFUND','FAILED'])[1 + g % 4], (g % 991) * 2.5,
       timestamp '2026-11-01' + (g % 2592000) * interval '1 second'
from generate_series(1, 500000) g;
create index payments_merchant_idx on app.payments(merchant_id);
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
