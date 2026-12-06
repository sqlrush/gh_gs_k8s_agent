# 评测用一次性 openGauss(支持 5.0.3 / 7.0.0 等基础镜像,通过 --build-arg OG_IMAGE=... 切换) + 夹具入口 og-entry.sh。
# 每个 trial 起一个、随 trial 销毁;题目夹具(setup.sql / scenario.sh)由 compose 挂到 /fixture。
ARG OG_IMAGE=enmotech/opengauss-lite:5.0.3
FROM ${OG_IMAGE}
COPY og-entry.sh /usr/local/bin/og-entry.sh
COPY baseline_maint.sql baseline_rels.sql /usr/local/share/eval/
RUN chmod 0755 /usr/local/bin/og-entry.sh && chmod 0644 /usr/local/share/eval/*.sql && mkdir -p /eval-share /fixture
ENTRYPOINT ["/usr/local/bin/og-entry.sh"]
CMD []
HEALTHCHECK --interval=2s --timeout=3s --start-period=10s --retries=150 CMD test -f /tmp/eval-ready
