"""delivery 单测的公共夹具。

**测试里的 git 只许动临时仓库。** 交付转化的用例会在临时目录里 git init / commit / tag;跑测试的环境里要是带着
GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE 这类定位仓库的变量,git 会无视 `-C <临时目录>`,把提交、分支、标签写进
变量指向的真仓库(2026-12-17 v1.7.1 开发时出过一次:release 分支被挪到测试提交、主仓库 core.bare 被改)。
所以整个测试会话开始前先把这些变量从进程环境里拿掉(结束后还原),delivery_testlib.GIT_ENV 也不带它们。
"""
import os

import pytest

# 会让 git 不按 -C / 当前目录找仓库的变量
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                     "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE")


@pytest.fixture(scope="session", autouse=True)
def _git_only_touches_temp_repos():
    saved = {k: os.environ.pop(k) for k in GIT_LOCATION_VARS if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)
