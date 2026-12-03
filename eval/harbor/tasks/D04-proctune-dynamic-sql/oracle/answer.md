结论:`app.run_job` 本身只做一件事——按入参 `p_job` 拼出要调用的过程名,再用动态 SQL(EXECUTE IMMEDIATE)执行它。慢的是被调用的那个过程,源码里看不出是哪一个。

`p_job` 可能的取值有三个:`job_daily_settle`、`job_merchant_stat`、`job_refund_check`。

请问:平时 `p_job` 都传哪些值?哪一个最慢?告诉我之后,我对被调用的那个过程再做一次存储过程调优。
