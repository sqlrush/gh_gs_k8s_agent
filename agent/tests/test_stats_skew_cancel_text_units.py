"""止血项措辞:「取消」紧跟要取消的会话,读的表与应用名放在括号里(应用名取自长语句证据摘要)。"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from common.evidence import EvidenceItem  # noqa: E402
from common.triage import running_sql, stats_skew  # noqa: E402

TABLE = "s_demo.t_demo"


def _stat_item():
    return EvidenceItem("E1", stats_skew.SOURCE, "统计信息失真", category="sql", metric="m", objects=(TABLE,))


def _reader(eid, summary):
    return EvidenceItem(eid, running_sql.SOURCE, summary, category="sql", metric="m", objects=("7", "1"))


def test_cancel_verb_is_followed_by_the_sessions_then_table_and_apps():
    text = stats_skew.cancel_text(_stat_item(), ["11", "12"], ["app-a", "app-b", "app-a"])
    assert "取消会话 pid=11、会话 pid=12（应用 app-a、app-b 仍在读 %s 的长语句）；" % TABLE in text
    assert text.index("取消") + len("取消") == text.index("会话 pid=11")


def test_the_parenthesis_stays_in_one_bullet_when_rendered():
    from common.evidence import renderer
    text = stats_skew.cancel_text(_stat_item(), ["11", "12"], ["app-a"])
    bullets = renderer._action_elements(text).split("\n    · ")
    assert "再由人工（DBA 或应用侧）取消会话 pid=11、会话 pid=12（应用 app-a 仍在读 %s 的长语句）" % TABLE in bullets


def test_cancel_without_known_apps_leaves_the_app_part_out():
    text = stats_skew.cancel_text(_stat_item(), ["11"], ["", " "])
    assert "取消会话 pid=11（仍在读 %s 的长语句）；" % TABLE in text
    assert "应用 " not in text
    assert stats_skew.cancel_text(_stat_item(), ["11"]) == text


def test_cancel_without_table_falls_back_to_generic_wording():
    item = EvidenceItem("E1", stats_skew.SOURCE, "统计信息失真", category="sql", metric="m", objects=())
    assert "取消会话 pid=11（仍在读 该表 的长语句）" in stats_skew.cancel_text(item, ["11"])


def test_app_name_and_owner_come_from_the_summary():
    item = _reader("E2", "会话 pid=7（app-x，user_x）的语句已执行 900 秒")
    assert running_sql.app_name(item) == "app-x"
    assert running_sql.owner(item) == "app-x 的负责人"
    bare = _reader("E3", "会话 pid=7 的语句已执行 900 秒")
    assert running_sql.app_name(bare) == ""
    assert running_sql.owner(bare) == "应用负责人"
