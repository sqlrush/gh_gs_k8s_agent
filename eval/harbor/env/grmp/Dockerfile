# syntax=docker/dockerfile:1.7
# 评测用 grmp_mock sidecar:仓库 agent/ 下的 grmp_middleware + common(命名构建上下文 agent,见 build.sh)
# + 每个被测版本一份白名单 sqlite(用该版本产品镜像里的 registry 生成,对应「现场按该版本导入了白名单」)。
# 运行时用产品 runtime 镜像的 Python(自带 psycopg2 / PyYAML / cryptography)。
ARG MOCK_BASE=gaussdb-agent-runtime:agent-v1.5.5-rc1-oc1.18.27
ARG REG_V154=gaussdb-agent-runtime:agent-v1.5.4-oc1.18.27
ARG REG_V155RC1=gaussdb-agent-runtime:agent-v1.5.5-rc1-oc1.18.27
ARG REG_V155RC3=gaussdb-agent-runtime:agent-v1.5.5-rc3-oc1.18.27
ARG REG_V155RC4=gaussdb-agent-runtime:agent-v1.5.5-rc4-oc1.18.27
FROM ${REG_V154} AS reg_v154
FROM ${REG_V155RC1} AS reg_v155rc1
FROM ${REG_V155RC3} AS reg_v155rc3
FROM ${REG_V155RC4} AS reg_v155rc4

FROM ${MOCK_BASE}
USER root
COPY --from=agent grmp_middleware /src/agent/grmp_middleware
COPY --from=agent common /src/agent/common
COPY --from=reg_v154 /opt/agent/config/opencode/skills/scripts/registry /wl/src/v1.5.4
COPY --from=reg_v155rc1 /opt/agent/config/opencode/skills/scripts/registry /wl/src/v1.5.5-rc1
COPY --from=reg_v155rc3 /opt/agent/config/opencode/skills/scripts/registry /wl/src/v1.5.5-rc3
COPY --from=reg_v155rc4 /opt/agent/config/opencode/skills/scripts/registry /wl/src/v1.5.5-rc4
RUN cd /src/agent && for v in v1.5.4 v1.5.5-rc1 v1.5.5-rc3 v1.5.5-rc4; do \
      python3 -m grmp_middleware.grmp_register --registry /wl/src/$v --db /wl/$v.db >/tmp/reg-$v.log 2>&1 \
        || { cat /tmp/reg-$v.log; exit 1; }; \
      echo "$v: $(python3 -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('select count(*) from script_config').fetchone()[0])" /wl/$v.db) 条"; \
    done
COPY mock-entry.sh /usr/local/bin/mock-entry.sh
RUN chmod 0755 /usr/local/bin/mock-entry.sh && mkdir -p /eval-share
HEALTHCHECK --interval=2s --timeout=3s --start-period=5s --retries=60 \
  CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 8765), timeout=2).close()"
ENTRYPOINT ["/usr/local/bin/mock-entry.sh"]
