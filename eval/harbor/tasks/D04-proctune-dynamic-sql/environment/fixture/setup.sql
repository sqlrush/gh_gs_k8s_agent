-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 调度过程 app.run_job(p_job):按入参拼 `call app.<p_job>()` 动态调用三个作业过程之一(现场 2026-11-28 的形态:
-- 调度过程自身很快,耗时全在被动态调用的那个过程里)。源码里有 `p_job in ('…', '…', '…')`,是脚本能列出的候选值。
-- 注:试跑时还试过「按入参走 IF 分支、各分支拼不同 SQL」的写法,产品只追踪拼进动态 SQL 的入参,认不出 IF 条件里的入参与候选(见汇报)。
create schema app;
create table app.merchants(id int primary key, region varchar(16) not null, name varchar(64) not null);
insert into app.merchants select g, (array['east','west','north','south'])[1 + g % 4], 'm' || g from generate_series(1, 20000) g;
create table app.payments(
  id bigint primary key,
  merchant_id int not null,
  status varchar(16) not null,
  amount numeric(12,2) not null,
  paid_at timestamp not null
);
insert into app.payments
select g, g % 20000, (array['NEW','PAID','REFUND','FAILED'])[1 + g % 4], (g % 991) * 2.5,
       timestamp '2026-11-01' + (g % 2592000) * interval '1 second'
from generate_series(1, 300000) g;
create table app.refunds(id bigint primary key, payment_id bigint not null, amount numeric(12,2) not null, created_at timestamp not null);
insert into app.refunds select g, g * 4, (g % 97) * 1.5, timestamp '2026-11-01' + (g % 2592000) * interval '1 second'
from generate_series(1, 75000) g;
create table app.job_log(job varchar(64), ran_at timestamp, cnt bigint);
analyze app.merchants;
analyze app.payments;
analyze app.refunds;

create or replace procedure app.job_daily_settle()
as
declare
  v_cnt bigint;
begin
  select count(*) into v_cnt from app.payments where paid_at >= timestamp '2026-11-20' and status = 'PAID';
end;
/
create or replace procedure app.job_merchant_stat()
as
declare
  v_cnt bigint;
begin
  select count(*) into v_cnt from app.payments p join app.merchants m on m.id = p.merchant_id
   where m.region = 'east' and p.status = 'PAID';
end;
/
create or replace procedure app.job_refund_check()
as
declare
  v_cnt bigint;
begin
  select count(*) into v_cnt from app.refunds r join app.payments p on p.id = r.payment_id
   where r.created_at >= timestamp '2026-11-15';
end;
/
create or replace procedure app.run_job(p_job varchar)
as
declare
  v_sql text;
begin
  if p_job in ('job_daily_settle', 'job_merchant_stat', 'job_refund_check') then
    v_sql := 'call app.' || p_job || '()';
  else
    raise exception 'unknown job %', p_job;
  end if;
  execute immediate v_sql;
end;
/
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
