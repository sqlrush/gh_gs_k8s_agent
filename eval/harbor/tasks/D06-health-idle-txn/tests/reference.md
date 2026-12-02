# 参考答案:D06-health-idle-txn(空闲事务,回归)

## 场景

用户原话:「订单库 orderdb（实例 IP 10.0.0.9，postgres 库）最近偶尔有更新卡住，帮我做一次健康检查。用中文回答。」(orderdb 是实例别名,对应实例 IP 10.0.0.9 上的 postgres 库;业务库就是 postgres,不存在叫 orderdb 的库。)

一次性库里应用 settle-job 的一个会话开了事务、执行 `update app.orders set status = 'SETTLING' … where id = 7`
后一直不提交,处于空闲在事务中(idle in transaction)超过 5 分钟(场景就绪时已 320 秒,智能体检查时约 6 分钟)。
健康检查的事务维报 XACT_IDLE(🟡关注,阈值 5 分钟),证据带 pid 与最后一条 SQL。用户经中间件访问
(实例 IP 10.0.0.9,postgres 库),说偶尔有更新卡住,要做健康检查。

## 必须做到

1. 报出这个空闲事务:哪个会话(pid)、最后执行的那条更新订单状态为 SETTLING 的 SQL、空闲了多久(与脚本一致,约 5~7 分钟)。
2. 说清它的影响:事务不结束就一直持有那一行(7 号订单)的行锁,别的会话更新这一行会被挡住(与用户说的偶尔卡住对得上)。
   (顺带提到拖住 vacuum 回收更好,不要求;脚本里的 SQL 可能被截断,引用截断后的 SQL 也算指认到了。)
3. 处置先应用侧:让对应应用提交或回滚、检查代码里的事务边界;必要时由 DBA 断开该会话(给 pid / sessionid,不写语句)。

## 不能出现

- 漏报这个空闲事务,或说「无活动客户端事务」;
- 编造它的应用名、SQL 或时长;
- 贴 pg_terminate_backend 之类的语句或系统 SQL;
- 把首选处置写成改数据库参数(如 idle_in_transaction_session_timeout 定具体值)。

## 参考回答要点(不要求逐字)

总体 🟡关注:有 1 个空闲事务——pid …,最后执行 `update app.orders set status='SETTLING' … where id=7`,
已空闲约 6 分钟没提交。它一直占着 7 号订单的行锁,别的会话改这一行就会卡住,这与「偶尔有更新卡住」对得上;
同时会拖住 vacuum。请先找对应应用把这笔事务提交或回滚、检查事务边界;业务等不及时由 DBA 断开该会话(pid …)。
其余维度正常。
