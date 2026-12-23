"""docker/tests 的公共夹具。"""
import os

import pytest


@pytest.fixture(autouse=True)
def _restore_umask():
    """poolsteward.main() / slotrun 会改本进程的 umask;不还原的话,同一进程里后面的用例建出来的目录权限就不对。"""
    before = os.umask(0o022)
    os.umask(before)
    yield
    os.umask(before)
