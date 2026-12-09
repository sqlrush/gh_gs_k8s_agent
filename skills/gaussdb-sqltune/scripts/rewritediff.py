"""别名:实现已挪到 common/rewritediff.py(2026-12-01 v1.5.5)。

sqltune 与 proctune 的改写验证共用(common/rewrite_cost.py)。这里把本模块换成 common 那一个(同一个模块对象),
sqltune 各处 `import rewritediff` 不用改。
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

from common import rewritediff as _impl  # noqa: E402

# 按路径加载本文件的(单测 spec_from_file_location)拿到的是本模块对象本身:把名字也带过来
globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})
sys.modules[__name__] = _impl
