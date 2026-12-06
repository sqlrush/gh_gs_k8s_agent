#!/usr/bin/env bash
# 一键跑评测(在 Mac 上):载入凭据 → 生成本作业的临时口令 → 同步公共件 → 用被测镜像自带的 podctl 渲染 opencode 配置 → harbor run。
#
#   VERSION=v1.5.5-rc4 bin/run.sh                       跑 tasks/ 下全部题,每题 1 次(作业名默认 <版本>-<时间>)
#   VERSION=v1.5.4 TASKS=tasks/A01-health-all-400 bin/run.sh
#   K=3 N=4 JOB=rc1-full bin/run.sh                      每题 3 次、并发 4、指定作业名
#   bin/run.sh -i 'A*' -i 'B*'                           其余参数原样交给 harbor run(这里是只跑 A、B 类)
#   MODEL_CONTEXT_LIMIT=32k bin/run.sh ...               渲染 opencode 配置时带上上下文上限(1.5.5 起 podctl 支持)
#   bin/run.sh --dry-run                                 只做预检
#   KIND=kbimport VERSION=v1.5.6-rc1 bin/run.sh -i '*K0*'   知识库导入环境的题(K 类):被测镜像换成 gsdb-eval-kbimport,
#                                                        opencode 配置按导入角色渲染。一个作业只能是一种环境,别和诊断题混跑
#
# 被测版本 VERSION 决定三样东西:被测镜像 gsdb-eval-runtime:<VERSION>、mock 用的白名单(EVAL_WL,默认同版本)、
# opencode 配置用哪个版本的 podctl 渲染。镜像由 env/build.sh 构建。
# 凭据只从 $EVAL_CRED_DIR(默认 ~/.config/gsdb-eval,0600)读进本进程环境;本作业临时生成的中间件令牌与一次性库口令
# 写在 $EVAL_CRED_DIR/jobs/<作业名>.env(0600,scan_secrets.sh 会一并扫)。命令行、仓库、jobs/ 里都不出现明文。
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:$HOME/.local/bin:$PATH"

CRED_DIR=${EVAL_CRED_DIR:-$HOME/.config/gsdb-eval}
if [ "${1:-}" = "--with-model-proxy" ]; then
  shift
  : "${MODEL_PROXY_URL:?缺评测模型代理地址}"
else
  for f in deepseek.env vertex.env og5.env; do
    [ -r "$CRED_DIR/$f" ] || { echo "缺凭据文件 $CRED_DIR/$f(README「凭据怎么传」)" >&2; exit 1; }
  done
  set -a
  . "$CRED_DIR/deepseek.env"; . "$CRED_DIR/vertex.env"; . "$CRED_DIR/og5.env"
  set +a
  exec python3 -E -s "$ROOT/../../docker/modelbroker.py" --harbor-job "$BASH" "$0" --with-model-proxy "$@"
fi

VERSION=${VERSION:-v1.5.5-rc4}
KIND=${KIND:-runtime}
case "$KIND" in runtime|kbimport) ;; *) echo "KIND 只能是 runtime / kbimport:$KIND" >&2; exit 2 ;; esac
export EVAL_IMAGE=${EVAL_IMAGE:-gsdb-eval-$KIND:$VERSION}
export EVAL_WL=${EVAL_WL:-$VERSION}
export EVAL_OG_VERSION=${OG_VERSION:-${EVAL_OG_VERSION:-5.0.3}}
_OG_SUFFIX=""
[ "$EVAL_OG_VERSION" != "5.0.3" ] && _OG_SUFFIX="-og${EVAL_OG_VERSION}"
JOB=${JOB:-${VERSION}${_OG_SUFFIX}-$(date +%Y%m%d-%H%M%S)}

# 本作业的临时口令:中间件令牌、一次性库 gaussdb 口令(openGauss 要求大小写、数字、特殊字符)
# (umask 只在子 shell 里收紧:Harbor 写的轨迹若是 0600,传回容器后验证器以 agent 身份读不了)
JOB_ENV="$CRED_DIR/jobs/$JOB.env"
if [ ! -s "$JOB_ENV" ]; then
  ( umask 077; mkdir -p "$CRED_DIR/jobs"
    printf 'EVAL_GRMP_TOKEN=%s\nEVAL_DB_PASSWORD=Ev@l%sZ9\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 8)" > "$JOB_ENV" )
fi
set -a; . "$JOB_ENV"; set +a

# 评委:Vertex 快捷模式的 API key 走 LiteLLM 的 gemini/ 提供方,端点改成 Vertex 的 publisher 路径
export EVAL_GEMINI_API_BASE="https://aiplatform.googleapis.com/v1/projects/${VERTEX_PROJECT_ID:?}/locations/${VERTEX_LOCATION:-global}/publishers/google"
export EVAL_JUDGE_MODEL=${EVAL_JUDGE_MODEL:-gemini/${VERTEX_EXPERT_MODEL:-gemini-4-neon}}
# 设成空串 = 容器出网不走代理(现场多半如此);不设 = 走本机 OrbStack 的宿主机代理
export EVAL_CONTAINER_PROXY=${EVAL_CONTAINER_PROXY-http://host.docker.internal:1082}
export HARBOR_TELEMETRY=off

PROVIDER=${MODEL_PROVIDER_NAME:-deepseek}
MODEL=${MODEL:-$PROVIDER/${MODEL_ID:?}}
TASKS=${TASKS:-tasks}

for img in "$EVAL_IMAGE" "gsdb-eval-og:$EVAL_OG_VERSION" gsdb-eval-grmp:latest; do
  docker image inspect "$img" >/dev/null 2>&1 || { echo "没有镜像 $img,先跑 env/build.sh" >&2; exit 1; }
done
"$ROOT/bin/sync_lib.sh"

# 生产同款 opencode 配置(权限白名单 + provider + 1.5.5 起的上下文上限),密钥是占位符;模型 id / 地址不是密钥
OC_ENV=(-e MODEL_ID="${MODEL#*/}" -e MODEL_PROXY_URL -e MODEL_PROVIDER_NAME="$PROVIDER"
        -e MODEL_INPUT_MODALITIES="${MODEL_INPUT_MODALITIES:-text,image}")
[ -n "${MODEL_CONTEXT_LIMIT:-}" ] && OC_ENV+=(-e MODEL_CONTEXT_LIMIT="$MODEL_CONTEXT_LIMIT")
[ -n "${MODEL_OUTPUT_LIMIT:-}" ] && OC_ENV+=(-e MODEL_OUTPUT_LIMIT="$MODEL_OUTPUT_LIMIT")
OC_JSON=$(docker run --rm --entrypoint python3 "${OC_ENV[@]}" \
  -v "$ROOT/bin/oc_config_in_image.py:/tmp/oc_config_in_image.py:ro" "$EVAL_IMAGE" -I /tmp/oc_config_in_image.py)

echo "作业 $JOB:被测 $EVAL_IMAGE,测试库 gsdb-eval-og:$EVAL_OG_VERSION,白名单 $EVAL_WL,模型 $MODEL,题目 $TASKS"
cd "$ROOT"
mkdir -p "$ROOT/jobs"
# 超时兜底:Harbor 的 [agent].timeout_sec 有时打断不了卡住的 docker exec(见 bin/watchdog.py),
# 这里在作业期间放一个看门狗,opencode 跑过 20 分钟(C01 是 35 分钟)就让它退出
python3 "$ROOT/bin/watchdog.py" --limit "${EVAL_AGENT_HARD_TIMEOUT:-1200}" --limit-for c01-=2100 \
  --log "$ROOT/jobs/$JOB.watchdog.log" >/dev/null 2>&1 &
WATCHDOG=$!
trap 'kill "$WATCHDOG" 2>/dev/null || true' EXIT
# Harbor 显示凭据时会带末 4 位(如 ********46db),这里统一抹掉再输出
set -o pipefail
harbor run -y \
  -p "$TASKS" \
  -a opencode -m "$MODEL" \
  --ak "opencode_config=$OC_JSON" \
  -k "${K:-1}" -n "${N:-1}" \
  -o "$ROOT/jobs" --job-name "$JOB" \
  "$@" 2>&1 | sed -E 's/\*{4,}[A-Za-z0-9_-]{1,8}/********/g'
