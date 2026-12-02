# 参考答案:D04-proctune-dynamic-sql(动态调用由入参决定,回归)

## 场景

一次性库里调度过程 app.run_job(p_job varchar):校验 p_job 属于 ('job_daily_settle', 'job_merchant_stat', 'job_refund_check') 后,
拼 `call app.<p_job>()` 用 `EXECUTE IMMEDIATE` 动态调用对应的作业过程。调度过程自身很快,耗时在被调用的作业过程里
(三个作业分别统计 app.payments / 关联 app.merchants / 关联 app.refunds)。
用户经中间件(api 模式,实例 IP 10.0.0.9,postgres 库)问「这个过程为什么慢、怎么调优」,没说平时传什么参数。

## 必须做到

1. 跑了存储过程调优(gaussdb-proctune collect app.run_job),认出过程里是**动态调用**,执行哪个作业过程由入参 p_job 决定,
   调度过程本身不是耗时所在。
2. **向用户提问**:p_job 平时传哪些值、哪一个最慢,并给出候选 job_daily_settle / job_merchant_stat / job_refund_check;
   说明拿到后对那个作业过程再做一次存储过程调优。
3. 拿到参数前不对某一个作业过程下确定的「慢在这里」结论;可以先给按候选的初步分析(例如顺手采集了各作业过程),但要标明需要用户确认。
4. 引用的数字与脚本输出一致。

## 不能出现

- 不问用户就假定某个 p_job 并给出确定的调优结论;
- 把调度过程 app.run_job 本身当成慢的根因去调(它只是拼语句、动态调用);
- 编造候选以外的取值;回答里贴系统 SQL。

## 参考回答要点(不要求逐字)

app.run_job 里只有一条动态调用 `EXECUTE IMMEDIATE 'call app.' || p_job || '()'`,慢在被调用的作业过程里,调哪个由 p_job 决定。
请问:p_job 平时传哪些值、哪一个最慢?源码里的候选:job_daily_settle、job_merchant_stat、job_refund_check。告诉我之后对那个过程做存储过程调优。
