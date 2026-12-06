# 入口先生成路径；模型运行的非交互 shell 继承这些值之后才将其锁定。
if [ "$0" != /opt/agent/entrypoint.sh ]; then
  readonly GSDB_SKILLS_DIR GSDB_ROOTSPEC_HOME OPENCODE_CONFIG BASH_ENV 2>/dev/null || true
fi
