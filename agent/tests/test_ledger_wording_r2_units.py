"""台账两处措辞:动态内存峰值不把上限当基线填;实例环境句「该实例」后不留空格。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.env_profile.parsers import answer_environment  # noqa: E402
from common.triage import winprobe  # noqa: E402

PROFILE = "openGauss 7.0.0-RC3，A 兼容，主库"
KEY = "192.0.2.17__dbx"


class _Runner:
    def __init__(self, data):
        self.data = data

    def run(self, script, values=None):
        return self.data.get(script, [])


def test_peak_memory_keeps_the_ratio_but_has_no_baseline():
    rows = [{"memorytype": "dynamic_peak_memory", "memorymbytes": "999"},
            {"memorytype": "max_dynamic_memory", "memorymbytes": "1000"}]
    fact, = winprobe.peak_memory(_Runner({winprobe.MEM_SCRIPT: rows}))
    assert fact.value == 99.9 and fact.baseline is None and fact.fields()["baseline"] is None
    assert "是上限 max_dynamic_memory 1000 MB 的 99.9%" in fact.summary


def test_environment_sentence_has_no_space_after_the_generic_subject():
    env = answer_environment("alias-x｜" + PROFILE, KEY, "dbx 库上的问题")
    assert env["sentence"].startswith("本次核对的是该实例的 dbx 库（")


def test_environment_sentence_keeps_the_space_around_a_named_instance():
    env = answer_environment("alias-x｜" + PROFILE, KEY, "实例 192.0.2.17 的 dbx 库上的问题")
    assert env["sentence"].startswith("本次核对的是实例 192.0.2.17 的 dbx 库（")
    assert answer_environment("alias-x｜" + PROFILE, KEY, "无关问题")["sentence"].startswith("本次核对的是该实例（")
