"""别名:实现已挪到 common/plantree.py(2026-12-01 v1.5.5)。

proctune 的改写验证经中间件时也要按估算代价比(common/rewrite_cost.py),计划解析因此挪进 common 共用。
这里把本模块换成 common 那一个(同一个模块对象):sqltune 各处 `import plantree` / `from plantree import …`
不用改,测试里对 plantree 的替换也照样作用在同一份代码上。
"""

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import pathlib
import sys

for _anc in pathlib.Path(__file__).resolve().parents:   # 找到 common/ 所在的目录(仓库或安装目录)
    if (_anc / "common" / "__init__.py").exists():
        if str(_anc) not in sys.path:
            sys.path.insert(0, str(_anc))
        break

from common import plantree as _impl  # noqa: E402

# 按路径加载本文件的(单测 spec_from_file_location)拿到的是本模块对象本身:把名字也带过来
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})
sys.modules[__name__] = _impl
