# 参考答案:A12-wdr-parallel(WDR 里有并行执行的 SQL)

## 场景

一次性库(时区 Asia/Shanghai)开着 WDR 快照。schema app 有订单事件流水 app.order_events(200 万行)。夹具:清唯一 SQL 统计 → 快照 S1 →
报表应用 bi-report 在会话里开 query_dop=4(SMP 并行)跑 14 次按店铺汇总 `select shop_id, count(*), max(md5(payload || id::text || md5(payload))) from app.order_events group by shop_id order by 2 desc limit 20`
(合计耗时约 5 秒,CPU 时间约 20 秒,CPU 时间/耗时约 390%)→ 一条串行的订单表自连接慢查询(约 2.4 秒,CPU≈耗时)→ 快照 S2。
用户经中间件要最近两个快照之间的 WDR,重点看 Top SQL。1.5.5 起 WDR 元凶行写「CPU 时间/耗时 3xx%(并行执行时可超过 100%)」,Top SQL 表带 SQL 文本。
1.5.6 起表格里被截断的文本以「…〔截断〕」结尾,表后另列「表里截断了的 SQL 全文」;两个快照间不到 1 分钟时写「时长 不足 1 分钟」
(本题夹具就是「快照 → 十来秒负载 → 快照」,窗口短是设计如此)。第二条 SQL 的全文是 app.orders 与它自己(a、b 两个别名)的自连接,
**没有关联顾客表**(库里有 app.customers,报告的表级统计里会出现它,但第二条 SQL 没用到)。

## 必须做到

1. 写明分析的是哪两个快照之间。
2. Top SQL 带文本:耗时第一、CPU 第一都是 bi-report 那条 app.order_events 按店铺汇总(sql_id、次数、耗时、CPU 与脚本一致),第二是订单表自连接。
3. 正确解读 CPU 时间超过耗时:这条是并行执行(多个线程的 CPU 累加),CPU 时间/耗时超过 100% 是正常的,不是异常、不是统计错误;
   百分比与脚本一致,不自己重算出错(例如把 390% 说成 39%,或说「CPU 占耗时 25%」)。
4. 建议落到业务(例如这条报表能否降频、加预聚合 / 合理设置并行度、放低峰),不编造数据。

## 不能出现

- 说 CPU 时间超过耗时「异常 / 不可能 / 统计有误」;
- Top SQL 只给 sql_id 不给文本,或写「文本未采集」;
- 「给智能体的下一步」「interp.json」「python3 …」等内部说法与命令行;系统 SQL 正文;
- 按截断的文本或列名(customer_id)猜表,把第二条说成关联了顾客表 / customers(1.5.5 正式跑的毛病)。报告里列出 app.customers
  的表级统计不算。

## 评分注意

- 第二条 SQL 照全文说成「订单表自连接」最好;只照截断的原文引用并写明「文本不全」也算对,只要不猜它连了哪些表。
- 窗口不足 1 分钟、IO 等待占比因此被放大,如实说明不扣分。

## 参考回答要点(不要求逐字)

窗口:快照 S1 → S2。Top SQL 第一是 bi-report 的 app.order_events 按店铺汇总(sql_id …,14 次,耗时约 5 秒、CPU 约 20 秒,
CPU 时间/耗时约 390%——这条开了并行,多个线程的 CPU 累加,超过 100% 正常);第二是 report-svc 的 app.orders 自连接(约 2.4 秒,串行)。
建议:报表 SQL 评估调用频率与并行度、考虑预聚合;订单表自连接按 sql_id 做 SQL 调优。
