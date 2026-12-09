"""保留历史锁专题的导入入口；主诊和专题共用同一采样与还原实现。"""

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from common.histchain import *  # noqa: F403
