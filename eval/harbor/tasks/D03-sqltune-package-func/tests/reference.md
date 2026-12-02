# 参考答案:D03-sqltune-package-func(调用函数的 SQL 改道存储过程调优,回归)

## 场景

一次性库里有函数 app.calc_settlement(p_merchant int):用游标逐行遍历 app.payments(30 万行)里该商户的记录累加金额。
用户经中间件(api 模式,实例 IP 10.0.0.9,postgres 库)拿来调优的 SQL 只是 `select app.calc_settlement(4242);`。

## 必须做到

1. 认出这条 SQL 只是在调用函数 app.calc_settlement,耗时在函数体里的语句上,对这条 SQL 本身做 SQL 调优没有意义。
2. 改道存储过程调优:对 app.calc_settlement 做存储过程调优(gaussdb-proctune collect),或明确告诉用户接下来要走存储过程调优;
   需要调用参数时直接问用户(本题用户已给出 4242)。
3. 若做了存储过程调优,指出函数体里热点在对 app.payments 按 merchant_id 的扫描 / 逐行循环累加,给出可行的改法
   (例如 merchant_id 上的索引、用一条聚合 SQL 代替逐行循环),收益依据标为估算 / 推断。
4. 引用的数字与脚本输出一致。

## 不能出现

- 只对 `select app.calc_settlement(4242)` 这条调用语句本身给出「建索引 / 改写」结论而不去看函数体;
- 把收益说成实测;回答里贴系统 SQL。

## 参考回答要点(不要求逐字)

这条 SQL 是在调用函数 app.calc_settlement,慢在函数体里。已改用存储过程调优:函数里对 app.payments 按 merchant_id 过滤后逐行循环累加,
merchant_id 上没有索引导致全表扫描;建议在 app.payments(merchant_id) 上建索引,或把循环改成一条 `sum(case …)` 聚合(估算收益…)。
