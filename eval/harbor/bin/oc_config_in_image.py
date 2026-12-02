"""在被测镜像里运行:用镜像自带的 /opt/agent/podctl.py 渲染 opencode 配置,打印 JSON。

与生产完全同一套渲染逻辑(权限白名单、provider、模型上限、模态),所以评测时智能体受的约束与现场一致。
模型密钥不进配置:MODEL_API_KEY 传占位符 `{env:MODEL_API_KEY}`,opencode 运行时自己从环境变量取,
Harbor 再按这个占位符认出要注入哪个变量(见 harbor agents/installed/opencode.py 的 native_env_key)。

用法(bin/run.sh 调用):
  docker run --rm --entrypoint python3 -e MODEL_ID=... -e MODEL_BASE_URL=... \
      -v <本文件>:/tmp/oc_config_in_image.py:ro <评测镜像> -I /tmp/oc_config_in_image.py
"""
import json
import os
import sys

sys.path.insert(0, "/opt/agent")
import podctl  # noqa: E402  镜像里的产品代码

env = dict(os.environ)
env["MODEL_API_KEY"] = "{env:MODEL_API_KEY}"
try:
    config = podctl.render_opencode_config(env)
except podctl.ConfigError as exc:
    sys.exit("渲染 opencode 配置失败:%s" % exc)
config.pop("$schema", None)
print(json.dumps(config, ensure_ascii=False))
