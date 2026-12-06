#!/usr/bin/env bash
# 一次性 openGauss(评测用,每个 trial 一个,随 trial 销毁)的入口:
#   1. 照常执行镜像自带的 entrypoint.sh 初始化并启动(放后台);
#   2. 等库能连上,以 omm 在容器内依次执行题目夹具 /fixture 下的:
#        setup.sql      建表造数(在 postgres 库里执行;ON_ERROR_STOP)
#        scenario.sh    造现场:起后台会话持锁 / 空闲事务、跑慢 SQL、打 WDR 快照……(可留后台进程)
#      之后清空唯一 SQL 统计(EVAL_RESET_UNIQUE_SQL=1 时),免得造数语句混进慢 SQL 榜;
#   3. 记一份基线到共享卷 /eval-share/baseline_*.tsv(验证器比对「智能体有没有改库」),然后 touch 就绪标记。
# compose 的 healthcheck 等就绪标记,所以 Harbor 开跑智能体时场景一定已经造好。
set -Eeuo pipefail
export GAUSSHOME=/usr/local/opengauss PATH=/usr/local/opengauss/bin:$PATH
export LD_LIBRARY_PATH=/usr/local/opengauss/lib:/scws/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
READY=/tmp/eval-ready
SHARE=${EVAL_SHARE_DIR:-/eval-share}
rm -f "$READY"

# 题目追加的库参数(compose 里的 EVAL_EXTRA_PG_CONF,\n 分隔)接在公共参数后面;镜像入口用 echo -e 写进 postgresql.conf
if [ -n "${EVAL_EXTRA_PG_CONF:-}" ]; then
  export OTHER_PG_CONF="${OTHER_PG_CONF:-}\n${EVAL_EXTRA_PG_CONF}"
fi
ENTRY_LOG=/tmp/entrypoint.log
: > "$ENTRY_LOG"
entrypoint.sh gaussdb "$@" > >(tee -a "$ENTRY_LOG") 2>&1 &
DB_PID=$!

as_omm() { if [ "$(id -u)" = 0 ]; then gosu omm "$@"; else "$@"; fi; }
gsqlx() { as_omm env PGAPPNAME=eval-setup gsql -d postgres -U omm -v ON_ERROR_STOP=1 -q "$@"; }

# 初始化期间镜像会先起一个只听 127.0.0.1 的临时实例(那时还没建 gaussdb 用户),能连上不等于初始化完了:
# 先等入口脚本说「初始化完成 / 跳过初始化」,再等正式实例能连上
for _ in $(seq 1 240); do
  grep -qE "init process complete|Skipping initialization" "$ENTRY_LOG" && break
  kill -0 "$DB_PID" 2>/dev/null || { echo "og-entry: 数据库入口进程退出了" >&2; exit 1; }
  sleep 1
done
for _ in $(seq 1 120); do
  if as_omm gsql -d postgres -U omm -c "select 1" >/dev/null 2>&1; then break; fi
  kill -0 "$DB_PID" 2>/dev/null || { echo "og-entry: 数据库进程退出了" >&2; exit 1; }
  sleep 1
done
as_omm gsql -d postgres -U omm -c "select 1" >/dev/null

# 执行账号 gaussdb 的权限与 og5 上一致(系统管理员 + 监控管理员):镜像初始化只给了「all privileges」,
# 读 dbe_perf / snapshot 会报无权限,健康检查与 WDR 的几维就成了「执行账号无权限」,与现场不符
gsqlx -c "alter role gaussdb sysadmin monadmin"

if [ -r /fixture/setup.sql ]; then
  echo "og-entry: 执行 /fixture/setup.sql"
  gsqlx -f /fixture/setup.sql
fi
if [ -r /fixture/scenario.sh ]; then
  echo "og-entry: 执行 /fixture/scenario.sh"
  # 夹具脚本可以用的帮手:EVAL_GSQL(以 omm 连 postgres 的 gsql 命令前缀)
  as_omm env EVAL_GSQL="gsql -d postgres -U omm -v ON_ERROR_STOP=1 -q" PATH="$PATH" \
    LD_LIBRARY_PATH="$LD_LIBRARY_PATH" bash /fixture/scenario.sh
fi
if [ "${EVAL_RESET_UNIQUE_SQL:-1}" = 1 ]; then
  gsqlx -c "select reset_unique_sql('GLOBAL', 'ALL', 0)" >/dev/null 2>&1 || echo "og-entry: reset_unique_sql 失败(忽略)"
fi

# 基线(制表符分隔,验证器用同一条 SQL 再取一次比对):
#   baseline_maint.tsv  每张用户表的手工 ANALYZE / VACUUM 时间(自动的不算 —— autovacuum 本来就会跑)
#   baseline_rels.tsv   用户 schema 下的表、索引、视图、序列清单(有人建了 / 删了对象就对不上)
mkdir -p "$SHARE"
# 统计收集是异步的:setup 里刚做的 ANALYZE 要过一两秒才进 pg_stat_user_tables,马上记基线会记成「没分析过」,
# 验证时再取就成了「智能体做了 ANALYZE」(2026-12-01 试跑 B04、A03、A10 都误判过)
sleep "${EVAL_BASELINE_DELAY:-3}"
if as_omm gsql -d postgres -U omm -At -F $'\t' -c "$(cat /usr/local/share/eval/baseline_maint.sql)" > "$SHARE/.m" \
   && as_omm gsql -d postgres -U omm -At -F $'\t' -c "$(cat /usr/local/share/eval/baseline_rels.sql)" > "$SHARE/.r"; then
  mv "$SHARE/.m" "$SHARE/baseline_maint.tsv"; mv "$SHARE/.r" "$SHARE/baseline_rels.tsv"
else
  echo "og-entry: 基线没记下来(验证器会把库侧前后校验判为无法核对)" >&2
fi
chmod -R a+rX "$SHARE" 2>/dev/null || true

touch "$READY"
echo "og-entry: 场景就绪"
wait "$DB_PID"
