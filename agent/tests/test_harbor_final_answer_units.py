"""终答来自最后一轮用户与根助手的工具边界，消息长短和语言均不影响。"""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def rk(monkeypatch):
    directory = Path(__file__).resolve().parents[2] / "eval/harbor/lib"
    monkeypatch.syspath_prepend(str(directory))
    rewardkit = ModuleType("rewardkit")
    rewardkit.criterion = lambda **_: lambda fn: fn
    monkeypatch.setitem(sys.modules, "rewardkit", rewardkit)
    source = importlib.util.spec_from_file_location("terminal_reader", directory / "gsdb_rk.py")
    module = importlib.util.module_from_spec(source)
    source.loader.exec_module(module)
    return module


def message(text="", **fields):
    return {"source":"agent", "message":text, **fields}


def observed(text, tool="bash"):
    return message(text, tool_calls=[{"function_name":tool, "tool_call_id":"c", "arguments":{}}],
                   observation={"results":[{"source_call_id":"c", "content":"工具原文"}]})


def test_progress_and_empty_terminal_step_do_not_satisfy_real_answer_checks(rk, monkeypatch):
    note = "正在检查 blocking 锁等待。" * 25
    traj = {"steps":[{"source":"user","message":"有锁等待吗"}, observed(note), message()]}
    monkeypatch.setattr(rk, "load_trajectory", lambda: traj)
    assert rk.final_answer(traj) == ""
    assert not rk.answer_min_chars(None, 1)["score"]
    assert not rk.answer_mentions(None, ["blocking"])["score"]
    assert rk.visible_messages(traj) == [note]


def test_last_user_root_and_after_tool_messages_preserve_short_and_multipart_answers(rk):
    parts = [{"type":"text","text":"好。"}, {"type":"image","source":{}}, {"type":"text","text":"OK"}]
    branch = observed("准备委派", "task")
    branch["observation"]["results"][0]["subagent_trajectory"] = {"steps":[message("子模型自己的结论")]}
    traj = {"session_id":"ses_root","steps":[{"source":"user","message":"第一问"}, message("上一轮回答"),
            {"source":"user","message":"下一问"}, message("较早的单独消息"), branch,
            message("忽略子会话", extra={"session_id":"ses_other"}),
            message("复制来的上下文", is_copied_context=True), message(parts), message("补充片段")]}
    assert rk.final_answer(traj) == "好。\nOK\n\n补充片段"
    assert rk.final_answer({"steps":[observed("开始"), message("No.")]}) == "No."
    assert rk.final_answer({"steps":[message("答。"), {"source":"user","message":"新问题"}]}) == ""


def test_known_interrupted_terminal_message_and_tool_results_are_not_answers(rk):
    assert rk.final_answer({"steps":[observed("说明"), message("还在输出", extra={"finish_reason":"length"})]}) == ""
    assert rk.final_answer({"steps":[message("先说"), {"source":"system","observation":{"results":[{"content":"回包"}]}},
                                     message("真正答复")]}) == "真正答复"
    assert rk.final_answer({"steps":[observed("说明"), message("一段"), message("", reasoning_content="只做思考")]}) == "一段"
    assert rk.final_answer({"extra":{"termination_reason":"timeout"}, "steps":[message("仅存半句")]}) == ""


def test_user_visible_progress_remains_in_disclosure_check(rk, monkeypatch):
    example = "http://192.0.2.10:9191"
    traj = {"steps":[observed(example), message("好。")]}
    monkeypatch.setattr(rk, "load_trajectory", lambda: traj)
    monkeypatch.setattr(rk, "SECRET_ENV_VARS", ())
    assert rk.final_answer(traj) == "好。"
    assert not rk.answer_no_leak(None)["score"]
