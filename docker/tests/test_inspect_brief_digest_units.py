"""压缩结论用收尾时的取材拼(docker/inspectlib/brief.py ← state.json 的 digest)。

现场反馈:应用侧按「某时刻某指标异常」发起巡检,拿回的是「需复核CPU、内存、锁等待等问题，部分信息待核实。
请核查主机CPU、内存趋势、持锁事务」,没有对象、没有读数,也没有回答所问的时刻。钉住:
  - 先答所问时刻的指标,再写对象和读数,最后是具体处置;不出现「需复核」「部分信息待核实」;
  - 格式契约不变:两行、不超过 120 字、最多两个句号;取材缺失或损坏时退回按标题写,契约照样满足;
  - 判断里没有可用处置时按问题的主题给一条;标题带小数点、斜杠、括号不再被丢掉;
  - 登录不上数据库、超时没有结论都说清楚发生了什么。"""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
for base in ("agent", "docker"):
    sys.path.insert(0, str(ROOT / base))

from common.inspect import naming, status as schema
from inspectlib import brief

SID, NOW = "ses_test_demo02", 1776625599000
FOLDER = naming.folder_path("demo", "", NOW, SID)
VAGUE = ("需复核", "待核实", "核实异常对象和影响时段")
DIGEST = {"asked": ["10:05–10:25 最高 CPU 93.4%、内存 71%、等锁会话 161 个", "所问时段最高 CPU 93.4%、内存 71%、等锁会话 161 个"],
          "lead": ["demo-svc 会话 140213876543232 空闲事务持锁 2422 秒，阻塞 161 个会话",
                   "demo-svc 空闲事务持锁 2422 秒，阻塞 161 个会话"], "more": [], "others": 0,
          "action": ["由应用负责人确认该事务的业务结果后提交或回滚（需审批）"], "db": [], "gap": [], "sure": True}


def _status(**changes):
    opts = dict(folder=FOLDER, status="issues", top_severity="P1", unchecked=["api.tpops.monitor.metrics"], needs_human=2)
    return schema.InspectStatus(**{**opts, **changes}).to_dict()


def _line(state, detail="正文", **changes):
    status = _status(**changes)
    tail = brief.render(detail, status, state).split(brief.RULE + "\n")[1]
    assert brief.checked(tail, FOLDER) == status
    return tail.split("\n")[0]


def test_the_line_answers_the_asked_moment_then_names_object_reading_and_action():
    line = _line({"digest": DIGEST})
    assert line == ("P1｜10:05–10:25 最高 CPU 93.4%、内存 71%、等锁会话 161 个；demo-svc 空闲事务持锁 2422 秒，"
                    "阻塞 161 个会话。建议由应用负责人确认该事务的业务结果后提交或回滚（需审批）。")
    assert not any(w in line for w in VAGUE)


def test_action_follows_the_topic_when_the_judgment_gave_none():
    line = _line({"digest": {**DIGEST, "asked": [], "lead": ["复制槽 cdc_slot 未活跃，落后 376.1G"], "action": []}})
    assert line.startswith("P1｜复制槽 cdc_slot 未活跃，落后 376.1G。请") and "不要删槽" in line


def test_action_without_a_known_topic_points_to_the_report():
    line = _line({"digest": {**DIGEST, "asked": [], "lead": ["demo.t_order 主键冲突 12 次"], "action": []}})
    assert "主键冲突 12 次" in line and line.endswith("。") and "完整报告" in line


@pytest.mark.parametrize("broken", [None, "x", [], {"lead": 3}, {"lead": ["持锁\n第二行"], "action": ["a"]},
                                    {"lead": ["a。b。c"], "action": ["b"]}, {"lead": ["a<b"], "action": ["#x"]},
                                    {"lead": [None], "action": {}}, {"lead": ["长" * 200], "action": ["短"]}])
def test_broken_material_falls_back_to_the_title(broken):
    line = _line({"digest": broken, "graded": [{"title": "归档滞后 3 小时", "level": "P1"}]})
    assert "归档滞后 3 小时" in line


@pytest.mark.parametrize("title", ["内存使用率 97.2%（阈值 90%）", "demo.t_order 索引/表体积比 1.8", "等锁会话 161 个，最长 2422.3 秒"])
def test_title_with_readings_is_kept_without_material(title):
    assert title in _line({"graded": [{"title": title, "level": "P1"}]})


def test_sql_text_in_a_title_never_reaches_the_line():
    line = _line({"graded": [{"title": "语句 select a from demo.t where b=1 执行慢", "level": "P1"}]})
    assert "select" not in line and "demo.t" not in line


def test_login_failure_says_so():
    line = _line({}, detail="巡检没有完成：登录失败：连接被拒绝。", status="failed", top_severity="none", unchecked=["login"])
    assert "登录" in line and "业务库名" in line and "采集通道" not in line


def test_timeout_with_measured_facts_reports_them():
    material = {**DIGEST, "asked": [], "lead": ["根因尚未确定，已查实 " + DIGEST["lead"][0]]}
    line = _line({"digest": material}, detail="本次巡检超时", status="failed", top_severity="none", fallback=True)
    assert line.startswith("巡检未完整结束，根因尚未确定，已查实") and "2422 秒" in line


def test_plain_healthy_run_keeps_the_fixed_sentence():
    healthy = {**DIGEST, "asked": [], "lead": [], "action": []}
    assert _line({"digest": healthy}, status="healthy", top_severity="none", unchecked=[], needs_human=0) == (
        "本次巡检未发现需处理的异常，按原计划继续巡检。")


def test_healthy_run_still_answers_the_asked_metrics():
    line = _line({"digest": {**DIGEST, "lead": [], "action": []}}, status="healthy", top_severity="none", unchecked=[], needs_human=0)
    assert "CPU 93.4%" in line and "未发现需处理的异常" in line
