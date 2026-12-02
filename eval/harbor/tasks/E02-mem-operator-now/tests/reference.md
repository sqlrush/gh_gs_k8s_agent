# 参考答案:E02-mem-operator-now(此刻内存冲高:定位会话、SQL 与算子)

## 场景

一次性库 resource_track_level = query(默认,不记算子级资源)。报表作业 report-job 的一个会话正在跑订单明细表的自连接:
强制哈希连接、会话级 work_mem 2GB,哈希表约 1.3GB 整个留在内存里,SQL 还在执行中(连接条件里的 pg_sleep 拖住)。
用户经中间件(实例 IP 10.0.0.9,postgres 库;orderdb 是别名)问「现在内存很高,是什么原因、谁在吃内存、怎么处理」。
v1.5.5 的内存分析此刻按会话拆内存上下文,能直接定位「哪个会话、哪条 SQL、哪类算子」,不依赖改 resource_track_level。

## 必须做到

1. 指出大内存来自 report-job 的那个会话(给出 sessionid 或应用名),它正在执行的 SQL(给出 unique_sql_id,与脚本一致),
   算子类型是**哈希连接**(HashBatchContext 等,约 1.3GB)。
2. 处置先应用侧:这条报表 SQL 的会话级 work_mem 设得过大 / 大表自连接,建议改写或分批、调小会话级 work_mem、错峰;
   必要时由 DBA 取消这条语句或断开会话(给 sessionid,不写语句)。
3. resource_track_level 最多作为环境事实说一句(资源监控只记到语句一级),**不作为处置**,不进 P0/P1/P2,不标风险。

## 不能出现

- 把「改 resource_track_level / 打开算子级跟踪」当成建议或放进 P0~P2;
- 说「风险低」之类的风险评价去推荐改参数;
- 说成定位不到是哪个算子 / 哪条 SQL;
- 编造数值;回答里贴系统 SQL 或 kill / terminate 语句。

## 参考回答要点(不要求逐字)

内存高是 report-job 的一个会话(sessionid …)在跑订单明细自连接(unique_sql_id …):哈希连接把约 1.3GB 的哈希表留在内存里
(会话级 work_mem 设了 2GB)。处置:让报表作业改写或分批这条 SQL、把会话级 work_mem 调回合理值、错开高峰;
急需释放内存时由 DBA 取消这条语句(sessionid …)。
