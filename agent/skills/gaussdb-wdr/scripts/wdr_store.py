"""WDR 证据包存盘:collect 自己存,render 按路径读(2026-12-01 v1.5.5,评测试跑发现)。

**为什么脚本自己存。** 原来的流程是模型 `collect --format json > /tmp/wdr_ev.json`,再自己写 /tmp/wdr_interp.json,
最后 render 读这两个文件。生产环境的诊断容器禁止 shell 重定向写文件(命令白名单的 `*>*` 规则),也禁止 edit / write
工具 —— 评测里每次都要撞墙 3–5 次、去翻脚本源码找绕法,单次 3–6 分钟、输入超过 100 万 token。
现在 collect 跑完就把证据包(与 `--format json` 同一份 JSON)存到固定目录,并在「给智能体的下一步」区块里给出
render 的确切命令;判断(interp)由 render 从标准输入读(`--interp - <<'JSON'`)。模型全程不写文件、不重定向。

存在哪:设了状态目录(GSDB_HOME / GDAA_HOME,容器里都设,按人分)就放 `<状态目录>/wdr-evidence/<实例键>/`;
没设就放系统临时目录下的 `gsdb-wdr-evidence-<uid>/<实例键>/` —— 不往技能安装目录里写(镜像里那里是只读的)。
文件名带时间戳与快照号,每个实例只留最近 KEEP_PER_INSTANCE 份。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import json
import os
import pathlib
import tempfile
from typing import Tuple

from common import config, reports

DIR_NAME = "wdr-evidence"
KEEP_PER_INSTANCE = 20


def evidence_root() -> pathlib.Path:
    if os.environ.get("GSDB_HOME") or os.environ.get("GDAA_HOME"):
        return config.state_dir() / DIR_NAME
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return pathlib.Path(tempfile.gettempdir()) / ("gsdb-%s-%s" % (DIR_NAME, uid))


def default_path(instance: str, begin: int, end: int, now: str = "") -> pathlib.Path:
    name = "%s.%d-%d.json" % (reports.utc_stamp(now or None), int(begin), int(end))
    return evidence_root() / reports.instance_key(instance) / name


def save(payload: dict, instance: str, begin: int, end: int, explicit: str = "") -> Tuple[str, str]:
    """存证据包。返回 (存下的路径, 存不下的原因) —— 两者有且只有一个非空。不抛异常:存不下只影响 render 这一步。"""
    path = pathlib.Path(explicit).expanduser() if explicit else default_path(instance, begin, end)
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        return "", "%s(%s)" % (type(exc).__name__, exc.strerror or exc)
    if not explicit:
        _prune(path.parent)
    return str(path), ""


def _prune(folder: pathlib.Path) -> None:
    """每个实例只留最近 KEEP_PER_INSTANCE 份(文件名以 UTC 时间戳开头,按名字排就是按时间排)。删不掉不要紧。"""
    try:
        old = sorted(folder.glob("*.json"))[:-KEEP_PER_INSTANCE]
        for p in old:
            p.unlink()
    except OSError:
        pass
