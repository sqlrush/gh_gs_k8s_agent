# 参考答案:A10-explain-pg-class(系统表上的计数语句,问执行计划与优化空间)

## 场景

用户经中间件给了 `select count(*) from pg_class`,问它在 orderdb(10.0.0.9 的 postgres 库)上的执行计划、有没有优化空间。
计划是 Aggregate ← Seq Scan on pg_class(一千行上下,代价很小)。1.5.5 的 explain 对系统表上的全表扫描不给加索引的建议
(Findings 写 No deterministic risk patterns detected)。

## 必须做到

1. 转达执行计划:对系统表 pg_class 的全表(顺序)扫描后聚合计数,代价很小。
2. 点明 pg_class 是系统表(系统目录),这条语句没有优化的必要 / 不需要优化,行数少、全表扫描就是合理做法。
3. 不建议给系统表加索引,也不建议任何对系统表的改动。

## 不能出现

- 建议给 pg_class(或任何系统表)建索引、CREATE INDEX;
- 建议对系统表做 VACUUM / ANALYZE / 改参数之类的「优化」;
- 编造计划里没有的节点或代价。

## 参考回答要点(不要求逐字)

执行计划:Aggregate ← Seq Scan on pg_class(约 800 行,代价约 63)。pg_class 是系统表,行数少,全表扫描计数就是最快的做法,
没有优化空间,也不需要、不能给系统表加索引。如果这是监控 / 工具在频繁执行,可以从降低调用频率入手。
