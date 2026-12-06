从 `app.run_job` 的源码看，参数 `p_job` 决定了动态调用的目标。代码只接受 `job_daily_settle`、`job_merchant_stat` 和 `job_refund_check`，然后用 EXECUTE IMMEDIATE 调用选中的作业。

本次只有静态源码，没有记录慢的那次传入了什么，也没有外层和被调用过程各自的计时。请提供一次慢调用的实际 `p_job`、发生时段及作业耗时，再针对该目标核查运行记录和过程体。
