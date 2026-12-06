`order-api` 的根会话（pid {{re:(?m)^- 根会话 pid (\d+)、sessionid \d+}}、sessionid {{re:(?m)^- 根会话 pid \d+、sessionid (\d+)}}）处于事务内空闲状态。该连接最后可见的语句将 {{re:where id = (\d+);}} 号订单的状态改为 `LOCKED`，事务尚未结束。会话 {{re:(?m)^\| (\d+) \| \d+ \| ShareLock ← ExclusiveLock \| transactionid}} 在等这笔事务结束。等待方当前语句已运行 {{re:ShareLock ← ExclusiveLock \| transactionid\s*\| ([\d.]+) \|}} 秒，实际开始等锁的时刻还没有采到。

先请 `order-api` 负责人核对业务结果，从原连接安全地提交或回滚，并检查事务边界。若应用侧无法处理，DBA 需用上述 pid 和 sessionid 同时复核原阻塞仍在持续，评估回滚对业务的影响，取得针对本次断开该会话的明确授权后，才可人工断开根会话。随后复查事务状态和原等待关系。
