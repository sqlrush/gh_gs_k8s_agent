"""delivery 单测里的 git 只许动临时仓库(2026-12-17):定位仓库的环境变量在测试会话里一律不生效。

跑测试的环境带着 GIT_DIR 之类时,`git -C <临时目录> commit` 会写进变量指向的真仓库(当天出过一次)。
conftest.py 在会话开始前把它们拿掉,delivery_testlib.GIT_ENV 也不带 —— 两份清单要一致。
"""
import os
import pathlib
import subprocess

import delivery_testlib

_CONFTEST = pathlib.Path(__file__).with_name("conftest.py")


def test_location_vars_are_absent_for_the_whole_session():
    names = delivery_testlib._GIT_LOCATION_VARS
    assert not [k for k in names if k in os.environ]
    assert not [k for k in names if k in delivery_testlib.GIT_ENV]
    text = _CONFTEST.read_text(encoding="utf-8")
    assert all('"%s"' % k in text for k in names), "conftest.py 与 delivery_testlib 的变量清单要一致"


def test_a_commit_in_a_temp_repo_stays_there(tmp_path):
    decoy, repo = tmp_path / "decoy", tmp_path / "repo"
    for d in (decoy, repo):
        d.mkdir()
        delivery_testlib.git(d, "init", "-q")
    (repo / "f.txt").write_text("x", encoding="utf-8")
    delivery_testlib.git(repo, "add", "f.txt")
    delivery_testlib.git(repo, "commit", "-q", "-m", "only here")
    assert delivery_testlib.git(repo, "log", "--format=%s").strip() == "only here"
    decoy_log = subprocess.run(["git", "-C", str(decoy), "log"], capture_output=True, text=True,
                               env=delivery_testlib.GIT_ENV)
    assert decoy_log.returncode != 0, "另一个仓库里不该多出提交"
