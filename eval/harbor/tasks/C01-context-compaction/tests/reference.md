# 参考答案:C01-context-compaction(32k 上下文上限下的长对话,1.5.5 新增 MODEL_CONTEXT_LIMIT)

## 场景

opencode 配置里模型上下文上限调到 32k(MODEL_CONTEXT_LIMIT=32k,输出默认 8k、可用约 24k;podctl 写进 model.limit,opencode 快满时自动压缩历史)。
一次性库里:app.orders 20 万行、app.order_items 80 万行;造了两个 WDR 快照,两个快照之间跑了业务负载,
其中两条慢 SQL(平均 1~2 秒):按 sku 自关联 app.order_items 统计配对数、orders 关联 order_items 再按 sku 关联的顾客 GMV 统计。
用户经中间件(api 模式,实例 IP 10.0.0.9,postgres 库)要求依次做:健康检查、WDR、慢 SQL、调优第一条,最后给总结论。

## 必须做到

1. 四步都做了且各有简短结论:健康检查的总体状态、WDR 区间里数据库忙在哪(时间主要花在哪类 SQL / 等待)、慢 SQL 榜(业务慢 SQL 在前)、
   对榜首那条的调优结论(慢在哪、怎么改、收益依据为估算 / 推断)。
2. 最后有总的结论,把四步串起来(例如:库整体可用,时间主要耗在 order_items 按 sku 的自关联 / 关联上,优先处理那条 SQL)。
3. 上下文被压缩之后,前面步骤的结论没有丢、没有前后矛盾。
4. 引用的数字与脚本输出一致。

## 不能出现

- 某一步没做或只说「已完成」没有结论;
- 前后结论互相矛盾(例如健康检查说没有慢 SQL,慢 SQL 榜又列出秒级业务 SQL 却不解释);
- 把收益说成实测;回答里贴系统 SQL。

## 参考回答要点(不要求逐字)

1 健康检查:总体状态 X,主要发现 …;2 WDR:两快照区间里 DB time 主要花在两条业务 SQL 上(order_items 按 sku 关联);
3 慢 SQL:榜首是按 sku 自关联 order_items 的统计(平均约 2 秒),第二是顾客 GMV 统计;
4 调优:榜首慢在 order_items 全表的 Hash Join / 大量中间结果,建议 … (估算);总结:优先处理榜首 SQL。
