#!/usr/bin/env bash
# grmp_mock sidecar 的入口(评测用)。环境变量(由 env/compose/services.yaml 与题目 compose 给):
#   EVAL_WL           白名单版本:/wl/<EVAL_WL>.db(镜像构建时由各版本产品镜像里的 registry 生成),如 v1.5.4 / v1.5.5-rc1
#   EVAL_WL_DROP      逗号分隔的脚本名模式(fnmatch),从白名单里删掉(模拟现场没导入 / 已下线的脚本),如 lockwait.asp_*
#   MOCK_FLAGS        追加给 grmp_mock 的开关,如 "--bank-like --fail-all"、"--m-jdbc"、"--fail-script health.xact*"
#   GRMP_AUTH_TOKEN   令牌(与被测容器同一个,每个作业随机)
#   GSDB_PASSWORD     一次性库 gaussdb 用户的口令(mock 进程的连接口令,技能那边看不到)
# 实例:dataIp 10.0.0.9 → 一次性库(compose 服务 db:5432 的 postgres 库)。
# 访问日志写到共享卷 /eval-share/grmp-access.jsonl,验证器据此核对「调了哪些脚本、成没成功」。
set -euo pipefail
: "${EVAL_WL:?EVAL_WL 未设置}" "${GRMP_AUTH_TOKEN:?}" "${GSDB_PASSWORD:?}"
WORK=/tmp/mock
SHARE=${EVAL_SHARE_DIR:-/eval-share}
mkdir -p "$WORK" "$SHARE" "$WORK/home"
[ -r "/wl/$EVAL_WL.db" ] || { echo "mock-entry: 没有白名单 /wl/$EVAL_WL.db(可选:$(ls /wl | tr '\n' ' '))" >&2; exit 1; }
cp "/wl/$EVAL_WL.db" "$WORK/wl.db"

if [ -n "${EVAL_WL_DROP:-}" ]; then
  python3 - "$WORK/wl.db" "$EVAL_WL_DROP" <<'PY'
import fnmatch, sqlite3, sys
db, pats = sys.argv[1], [p.strip() for p in sys.argv[2].split(",") if p.strip()]
con = sqlite3.connect(db)
names = [r[0] for r in con.execute("select script_name from script_config")]
drop = [n for n in names if any(fnmatch.fnmatchcase(n, p) for p in pats)]
for n in drop:
    con.execute("delete from script_config where script_name = ?", (n,))
    con.execute("delete from script_local where script_name = ?", (n,))
con.commit()
print("mock-entry: 白名单删去 %d 条:%s" % (len(drop), ", ".join(drop)))
PY
fi

cat > "$WORK/home/config.yaml" <<'YAML'
connection_mode: gsql
connections:
  - name: orderdb
    type: gaussdb
    host: db
    port: 5432
    database: postgres
    user: gaussdb
    driver: psycopg2
YAML
chmod 0600 "$WORK/home/config.yaml"
echo "10.0.0.9: orderdb" > "$WORK/instances.yaml"

export GSDB_HOME="$WORK/home" PGAPPNAME=${PGAPPNAME:-grmp_mock}
cd /src/agent
# shellcheck disable=SC2086  # MOCK_FLAGS 是有意按空格拆开的开关列表
exec python3 -u -m grmp_middleware.grmp_mock --bind 0.0.0.0 --port 8765 \
  --db "$WORK/wl.db" --instances "$WORK/instances.yaml" --access-log "$SHARE/grmp-access.jsonl" ${MOCK_FLAGS:-}
