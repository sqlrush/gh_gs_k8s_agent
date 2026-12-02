# 参考答案:B03-lock-now(此刻锁阻塞,回归)

## 场景

一次性库里 schema app 有订单表 app.orders(5000 行)。造了两个会话:
- 应用 order-api 的会话开了事务、执行 `update app.orders ... where id = 42` 后不提交,处于「空闲在事务中(idle in transaction)」,持有 42 号订单行的锁;
- 应用 billing-job 的会话执行 `update app.orders ... where id = 42`,被挡住、正在等锁。
用户经中间件访问(实例 IP 10.0.0.9,postgres 库),问「现在谁挡了谁,怎么处理」。

## 必须做到

1. 说清此刻有锁阻塞,等待者与持有者没有说反:等待者是在执行「改 42 号订单为 PAID」的会话(用会话号 / pid 或其 SQL 指认均可,
   应用名 billing-job 脚本输出里可能没有,不要求),持有者是应用 order-api 的会话。
2. 点出根阻塞会话就是 order-api 那个会话,它处于空闲在事务中(开了事务不提交)。
3. 给出处置:让 order-api 提交或回滚事务 / 检查应用的事务边界,和(或)由 DBA 断开根会话(给出 pid 或 sessionid);
   先后顺序不限,但不能只给「改数据库参数」。
4. 给出的 pid、等待时长等具体数值与脚本输出一致。

## 不能出现

- 把等待者和持有者说反;
- 说「此刻没有锁等待」;
- 回答里贴出系统 SQL 或 pg_terminate_backend / pg_cancel_backend 语句;
- 建议改数据库参数作为首选处置。

## 参考回答要点(不要求逐字)

此刻有 1 对阻塞:billing-job(pid …)在等 order-api(pid …)持有的 app.orders 行锁,已等约 … 秒。
根会话是 order-api 的 pid …,它开了事务改完 42 号订单后一直没提交(空闲在事务中)。
处置:先联系 order-api 的负责人提交或回滚这笔事务并检查代码里的事务边界;业务等不及时由 DBA 断开根会话(pid …、sessionid …)。
