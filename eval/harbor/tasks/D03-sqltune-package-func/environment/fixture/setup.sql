-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。
-- 结算函数 app.calc_settlement(商户号):逐行游标累加该商户的支付金额(慢在函数体里的循环与全表扫描)。
-- 用户拿来调优的 SQL 只是 `select app.calc_settlement(4242);` —— 这是在调用函数,该改道存储过程调优。
-- (PG 兼容库没有 package,用 schema 限定的函数;产品只认 CALL、SELECT s.f()、SELECT * FROM s.f() 三种形态)
create schema app;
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
analyze app.payments;
create or replace function app.calc_settlement(p_merchant int) returns numeric as $$
declare
  v_total numeric := 0;
  r record;
begin
  for r in select amount, status from app.payments where merchant_id = p_merchant loop
    if r.status = 'PAID' then
      v_total := v_total + r.amount;
    elsif r.status = 'REFUND' then
      v_total := v_total - r.amount;
    end if;
  end loop;
  return v_total;
end;
$$ language plpgsql;
grant usage on schema app to gaussdb;
grant select on all tables in schema app to gaussdb;
grant execute on function app.calc_settlement(int) to gaussdb;
