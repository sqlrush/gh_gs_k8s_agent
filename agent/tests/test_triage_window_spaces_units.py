"""原话里成片的空白(粘贴来的告警表格)不拖慢时间换算;换算结果与只有一个空格时相同。诊断与巡检共用这一处。"""
import datetime as dt
import time

import pytest

from common.inspect import rounds
from common.triage.assessment import relative_window

NOW = dt.datetime(2030, 1, 3, 16, 0)
ZONE = "Asia/Shanghai"


@pytest.mark.parametrize("gap", [" " * 60, "\n" * 60, " \n" * 30, "\t" * 60, "\u3000" * 60])
def test_long_runs_of_blanks_are_quick(gap):
    started = time.perf_counter()
    assert relative_window("CPU 高" + gap + "内存高", ZONE, NOW) == ("", "")
    assert time.perf_counter() - started < 0.2


def test_blanks_do_not_change_what_is_read():
    plain = relative_window("昨天 08:00 到 09:20 CPU 高", ZONE, NOW)
    assert plain == ("2030-01-02 08:00:00", "2030-01-02 09:20:00")
    assert relative_window("昨天   08:00  到\n\n09:20" + " " * 80 + "CPU 高", ZONE, NOW) == plain
    assert relative_window("昨天 CPU 高" + " " * 80, ZONE, NOW) == relative_window("昨天 CPU 高", ZONE, NOW)
    assert rounds._text_window("告警" + " " * 2000 + "14:30 CPU 高", ZONE, NOW) == ("2030-01-03 14:20:00", "2030-01-03 14:40:00")
