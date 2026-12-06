# syntax=docker/dockerfile:1.7
# 评测镜像 = 被测的产品 runtime 镜像 + 一层评测外壳。产品镜像里的文件一个都不改,只做三件事:
#   1. 去掉产品入口(entrypoint.sh 会抢 /nas/me 独占、起 opencode serve),换成 sleep —— Harbor 自己 exec 进来跑 opencode run;
#   2. 目录与 entrypoint.sh 完全同一约定:技能、AGENTS.md 在 /data/config/opencode(XDG_CONFIG_HOME=/data/config),
#      模型清单在 /data/cache;Harbor 写的 ~/.config/opencode/opencode.json 经软链落到同一目录;
#      GSDB_HOME 的 config.yaml 由 eval-init.sh 按 EVAL_CONN_MODE 生成(直连 og5 / 经中间件 / 直连一次性库),口令不进镜像;
#   3. 验证器依赖(rewardkit + psycopg2)装进独立 venv /opt/rk,与被测智能体的 Python 环境隔离。
#
# 构建:eval/harbor/env/build.sh(换被测版本只改 BASE_IMAGE)。
ARG BASE_IMAGE=gaussdb-agent-runtime:agent-v1.5.5-rc4-oc1.18.27
# 评测镜像名(只进 LABEL):诊断环境 gsdb-eval-runtime;知识库导入环境 gsdb-eval-kbimport(BASE_IMAGE 换成 kb-import 镜像,
# 同一套外壳 —— 两个产品镜像出自同一个 base 阶段,目录约定相同;导入镜像自带 AGENT_ROLE=kb-import 与 GSDB_KB_INBOX)
ARG EVAL_TITLE=gsdb-eval-runtime
# 验证器 venv 的来源:默认现装(rk-build);build.sh 发现本机已有评测镜像时传 RK_SOURCE=<那个镜像> 直接拷,
# 省掉经代理装 rewardkit 的十几分钟(venv 的解释器是基础镜像里的 /usr/local/bin/python3,各版本产品镜像同一个)
ARG RK_SOURCE=rk-build

# ---------------------------------------------------------------- rk:验证器的 Python 依赖
# 产品镜像删了 pip 与 ensurepip 的轮子,所以先建无 pip 的 venv,再用 get-pip 装 pip(构建期走代理,见 build.sh)
FROM ${BASE_IMAGE} AS rk-build
USER root
ARG RK_VERSION=0.2.4
ARG HTTPS_PROXY
ARG HTTP_PROXY
RUN python3 -m venv --without-pip /opt/rk \
    && curl -fsSL -o /tmp/get-pip.py https://bootstrap.pypa.io/get-pip.py \
    && /opt/rk/bin/python /tmp/get-pip.py -q --no-cache-dir \
    && /opt/rk/bin/pip install -q --no-cache-dir "harbor-rewardkit==${RK_VERSION}" "psycopg2-binary==2.9.10" \
    && /opt/rk/bin/python -c "import rewardkit, litellm, psycopg2; print('rewardkit ok')" \
    && rm -f /tmp/get-pip.py

FROM ${RK_SOURCE} AS rk

# ---------------------------------------------------------------- eval:被测环境
FROM ${BASE_IMAGE}
USER root
COPY --from=rk /opt/rk /opt/rk

# 目录变量与 entrypoint.sh 同名同义同位置(/data/config、/data/cache、/data/home);
# 差别:GSDB_HOME 不在 NAS(/data/gdaa),知识库目录 /nas/kb 是空的(诊断题只测「未接入时不出噪音」;
# 导入题的知识库与收件目录由 eval-init.sh 按题目夹具 /fixture 铺好)
ENV HOME=/data/home \
    XDG_CONFIG_HOME=/data/config \
    XDG_CACHE_HOME=/data/cache \
    GSDB_SKILLS_DIR=/data/config/opencode/skills \
    BASH_ENV=/opt/agent/readonly-env.sh \
    GSDB_HOME=/data/gdaa \
    GSDB_KB_DIR=/nas/kb \
    GSDB_REPORTS_DIR=/data/reports \
    WORKSPACE=/data/workspace

# /run/gsdb-status:鲲鹏沙箱里后台同步写知识库同步状态的目录(生产归 root、agent 只读);评测里由题目夹具的替身写,所以归 agent
RUN mkdir -p /data/config/opencode /data/cache/opencode /data/home/.config /data/gdaa /data/reports \
             /data/workspace /nas/kb /opt/eval/gdaa /run/gsdb-status \
    && cp -R /opt/agent/config/opencode/. /data/config/opencode/ \
    && cp -R /opt/agent/cache/opencode/. /data/cache/opencode/ \
    && ln -s /data/config/opencode /data/home/.config/opencode

COPY gdaa/ /opt/eval/gdaa/
COPY eval-init.sh /opt/eval/eval-init.sh
# 给本容器里所有 libpq 连接打 application_name 标签(gsdb-eval-<容器主机名>),验证器凭它在 og5 审计日志里只认本次试跑
COPY sitecustomize.py /usr/local/lib/python3.12/site-packages/sitecustomize.py

RUN chmod 0755 /opt/eval/eval-init.sh && chmod 0644 /opt/eval/gdaa/* \
    && chmod 0644 /usr/local/lib/python3.12/site-packages/sitecustomize.py \
    && chown -R agent:agent /data /nas /run/gsdb-status \
    && chmod 0700 /data/gdaa \
    && su agent -s /bin/sh -c 'git -C /data/workspace init -q && git -C /data/workspace -c user.name=agent -c user.email=agent@eval commit -q --allow-empty -m "workspace init"' \
    && test "$(ls -d /data/config/opencode/skills/gaussdb-* | wc -l)" -ge 1

USER agent
WORKDIR /data/workspace
# 产品镜像的 HEALTHCHECK 探 4096 端口(opencode serve);这里不起 serve,不关掉的话 compose up --wait 会一直等到失败
HEALTHCHECK NONE
ENTRYPOINT []
CMD ["sleep", "infinity"]
ARG EVAL_TITLE
ARG BASE_IMAGE
LABEL org.opencontainers.image.title="${EVAL_TITLE}" \
      org.opencontainers.image.description="Harbor 评测用:产品镜像 ${BASE_IMAGE} + 生产同款目录 + GSDB_HOME 模板 + rewardkit(/opt/rk)"
