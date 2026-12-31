"""WDR 流程与全挂一句话(2026-12-01 v1.5.5,Harbor 试跑发现的两个缺陷)。

缺陷 A:生产环境的诊断容器禁止 shell 重定向写文件(命令白名单的 `*>*`)、禁止 edit / write 工具,而原流程要模型
  `collect --format json > /tmp/wdr_ev.json`、自己写 /tmp/wdr_interp.json —— 评测里每次撞墙 3–5 次、翻源码找绕法。
  现在:collect 自己把证据包存盘,并在「给智能体的下一步」里给出 render 的确切命令;判断从标准输入读
  (`--interp - <<'JSON'`)。模型全程不写文件、不重定向。老写法(两个文件路径)照样能用。
缺陷 B:中间件对所有脚本都回 HTTP 400 时,snaps 原样输出中间件报错加单项口吻的提示,模型三次里三次复述「执行失败」;
  collect 在读快照窗口那一步就报错退出。现在两处都给实例级一句话(同因合并、带详情编号、不贴原文),退出码 0,
  区块里只说「别重试、照那句回答」。现场评测要求技能每次输出 < 1.5KB。
"""
from __future__ import annotations

import contextlib
import io
import json
import pathlib
import shlex
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-wdr" / "scripts"
for _m in ("model", "thresholds", "util", "collectors", "report", "native", "snaps", "interp", "recheck",
           "finalreport", "kbrefs", "appendix", "mdreport", "render", "ansi", "followup", "wdr",
           "wdr_topsql", "wdr_degrade", "wdr_store"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors as C  # noqa: E402
import followup  # noqa: E402
import model  # noqa: E402
import report  # noqa: E402
import snaps as S  # noqa: E402
import thresholds  # noqa: E402
import wdr  # noqa: E402
import wdr_degrade  # noqa: E402
import wdr_store  # noqa: E402
from common import access  # noqa: E402
from model import DimResult, Evidence, Finding, Severity, Window  # noqa: E402

_SKILL_MD = _ROOT / "skills" / "gaussdb-wdr" / "SKILL.md"
_RAW_400 = "调用中间件失败：HTTP 400 Bad Request；中间件返回：agent诊断脚本执行失败"
_MAX_BYTES = 1536            # Harbor A02:技能每次执行的原始输出不超过 1.5KB


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "gdaa"))
    monkeypatch.setenv("GSDB_REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(wdr.cli, "apply_session_arg", lambda args: None)
    monkeypatch.setattr(wdr.common.config, "resolved_name", lambda c: "api/10-0-0-9-postgres")


def _run(argv, stdin_text=None):
    """跑 wdr.main,返回 (退出码, stdout, stderr)。stdin_text 模拟 heredoc 传进来的正文。"""
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO(stdin_text or "")
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = wdr.main(argv)
    finally:
        sys.stdin = old_stdin
    return rc, out.getvalue(), err.getvalue()


def _ev():
    f = Finding(model.DIM_DBSTAT, "WDR_DEADLOCK", Severity.WARN, "死锁数", "6", "≥5", "e")
    dims = [DimResult(dimension=model.DIM_DBSTAT, available=True, headline="死锁 6", headers=["死锁"], rows=[["6"]],
                      findings=[f]),
            DimResult(dimension=model.DIM_TOPSQL, available=True, headline="各维度元凶 — DB time:1(60%)",
                      headers=["sql_id", "占DB time%", "query"], rows=[["1", "60.00", "select * from fl.t"]])]
    return Evidence(conn="api/10-0-0-9-postgres",
                    window=Window(begin_id=11, end_id=12, begin_ts="2026-12-01 10:00", end_ts="2026-12-01 11:00",
                                  duration_min=60, scope="node", node="dn_1", wdr_enabled=True),
                    dims=dims, findings=[f], overall=Severity.WARN)


_INTERP = {"overall": {"severity": "WARN", "driver": "死锁 6 次"}, "summary": "这段时间有 6 次死锁",
           "findings": [{"code": "WDR_DEADLOCK", "rootCause": "两个转账事务按不同顺序更新账户 > 互相等待",
                         "priority": "P0", "suggestions": [{"text": "统一更新顺序", "risk": "低", "manual": True}]}]}


def _render_command(stderr: str) -> list:
    """从「给智能体的下一步」里取出 render 那一行(heredoc 起始行),拆成 argv(去掉 python3 与脚本路径)。"""
    line = next(ln for ln in stderr.splitlines() if " render --evidence " in ln)
    assert line.startswith("python3 ") and line.endswith("--interp - <<'JSON'"), line
    words = shlex.split(line.split(" <<'JSON'")[0])
    assert words[1] == wdr.SCRIPT_PATH
    return words[2:]


# ---------------------------------------------------------------- 缺陷 A:不写文件、不重定向

def test_collect_saves_the_evidence_itself_and_hands_over_the_exact_render_command(monkeypatch, tmp_path):
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    rc, out, err = _run(["collect", "--begin", "11", "--end", "12"])
    assert rc == 0 and "# WDR Evidence" in out
    argv = _render_command(err)
    evidence = pathlib.Path(argv[argv.index("--evidence") + 1])
    assert evidence.is_file() and evidence.parent.parent == tmp_path / "gdaa" / wdr_store.DIR_NAME
    assert json.loads(evidence.read_text(encoding="utf-8"))["window"]["begin_id"] == 11
    lines = err.splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.endswith("<<'JSON'"))
    assert lines[i + 2] == "JSON", "heredoc 的收尾 JSON 要顶格单独一行"
    assert "> /tmp" not in out + err and "wdr_interp.json" not in out + err


def test_render_reads_the_judgement_from_stdin_and_writes_no_file(monkeypatch, tmp_path):
    """新流程从头走一遍:collect → render --interp - <<'JSON'。除了 collect 自己存的那一份证据,不多出任何文件。"""
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    _, _, err = _run(["collect", "--begin", "11", "--end", "12"])
    before = {p for p in tmp_path.rglob("*") if p.is_file()}
    rc, report, rerr = _run(_render_command(err), stdin_text=json.dumps(_INTERP, ensure_ascii=False))
    assert rc == 0, rerr
    assert report.startswith("# WDR 报告") and "这段时间有 6 次死锁" in report and "统一更新顺序" in report
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == before, "render 不写任何文件"


def test_overview_collect_and_render_uses_window_codes_and_only_anchored_advice(monkeypatch):
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    rc, evidence, instructions = _run(["collect", "--begin", "11", "--end", "12", "--focus", "overview"])
    assert rc == 0 and "## Deterministic Findings" in evidence
    assert "WDR_DEADLOCK：死锁数 6" in instructions and "WDR_DEADLOCK" not in evidence
    assert "vacuum.py" not in instructions and "health.py" not in instructions
    assert "数据库日志" in instructions
    draft = json.loads(instructions.split("--interp - <<'JSON'\n")[1].split("\nJSON")[0])
    assert draft["findings"] == [{"code": "WDR_DEADLOCK", "rootCause": ""}]
    submitted = json.loads(json.dumps(_INTERP))
    submitted["findings"][0]["suggestions"].append({
        "text": "未验证的改写", "validation": {"method": "cost-rewrite", "status": "failed"},
    })
    submitted["findings"].append({"code": "UNKNOWN", "rootCause": "没有实测支持的归因"})
    rc, overview, err = _run(_render_command(instructions), stdin_text=json.dumps(submitted))
    assert rc == 0, err
    assert "快照 11" in overview and "统一更新顺序" in overview and "需人工执行" in overview
    for internal in ("没有实测支持", "未验证的改写", "WDR_DEADLOCK", "判断校验", "应用视角：", "/tmp/"):
        assert internal not in overview


def test_the_old_two_file_flow_still_works(monkeypatch, tmp_path):
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    rc, ev_json, _ = _run(["collect", "--begin", "11", "--end", "12", "--format", "json"])
    assert rc == 0
    (tmp_path / "ev.json").write_text(ev_json, encoding="utf-8")
    (tmp_path / "interp.json").write_text(json.dumps(_INTERP, ensure_ascii=False), encoding="utf-8")
    rc, report, err = _run(["render", "--evidence", str(tmp_path / "ev.json"), "--interp", str(tmp_path / "interp.json")])
    assert rc == 0 and "这段时间有 6 次死锁" in report, err


def test_json_mode_also_saves_the_evidence(monkeypatch):
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    rc, out, err = _run(["collect", "--begin", "11", "--end", "12", "--format", "json"])
    assert rc == 0 and json.loads(out)["window"]["end_id"] == 12
    argv = _render_command(err)
    assert pathlib.Path(argv[argv.index("--evidence") + 1]).is_file()


def test_inline_json_is_accepted_too():
    ev_path = pathlib.Path("ev.json")
    ev_path.write_text(json.dumps(_ev().to_dict(), ensure_ascii=False), encoding="utf-8")
    rc, report, err = _run(["render", "--evidence", str(ev_path), "--interp", json.dumps(_INTERP, ensure_ascii=False)])
    assert rc == 0 and "这段时间有 6 次死锁" in report, err


@pytest.mark.parametrize("stdin_text,expect", [("", "是空的"), ("not json", "解析 interp JSON 失败"), ("[1, 2]", "JSON 对象")])
def test_bad_stdin_says_how_to_pass_it(stdin_text, expect):
    pathlib.Path("ev.json").write_text(json.dumps(_ev().to_dict(), ensure_ascii=False), encoding="utf-8")
    rc, _, err = _run(["render", "--evidence", "ev.json", "--interp", "-"], stdin_text=stdin_text)
    assert rc == 1 and expect in err and "Traceback" not in err


def test_missing_arguments_point_to_the_new_flow():
    rc, _, err = _run(["render", "--interp", "-"])
    assert rc == 1 and "--interp -" in err and "给智能体的下一步" in err


def test_store_keeps_only_the_latest_per_instance(monkeypatch):
    monkeypatch.setattr(wdr_store, "KEEP_PER_INSTANCE", 3)
    folder = wdr_store.default_path("og5", 1, 2).parent
    for i in range(5):           # 老的几份(时间戳更早)
        wdr_store.save({"n": i}, "og5", 1, 2, explicit=str(folder / ("20200101T0000%02dZ.1-2.json" % i)))
    path, err = wdr_store.save({"n": 9}, "og5", 1, 2)          # 自动路径:存完顺手清理
    names = sorted(p.name for p in folder.glob("*.json"))
    assert err == "" and len(names) == 3 and pathlib.Path(path).name in names


def test_without_a_state_dir_the_evidence_goes_to_the_temp_dir_not_the_skill_dir(monkeypatch):
    monkeypatch.delenv("GSDB_HOME", raising=False)
    monkeypatch.delenv("GDAA_HOME", raising=False)
    root = wdr_store.evidence_root()
    assert _ROOT not in root.parents and "gsdb-wdr-evidence" in root.name


def test_when_the_evidence_cannot_be_saved_the_block_says_render_cannot_run():
    text = followup.render_step("/x/wdr.py", "", "PermissionError(Permission denied)")
    assert "render 这一步跑不了" in text and "PermissionError" in text and "<<'JSON'" not in text


def test_skill_md_step_7_needs_no_redirect_and_no_file_writing():
    md = _SKILL_MD.read_text(encoding="utf-8")
    flow = md.split("## 规则")[0]
    assert "--format json > " not in flow and "写 /tmp/wdr_interp.json" not in flow
    assert "--interp - <<'JSON'" in flow and "\nJSON\n" in flow
    assert "allowed-tools: [\"exec\", \"read\"]" in md, "生产容器没有 write 工具,不再声明它"


# ---------------------------------------------------------------- 缺陷 B:全部查不了,实例级一句话

def _all400(monkeypatch):
    from common.grmp.client import user_error

    class All400:
        def run(self, name, params=None):
            raise access.QueryError(user_error(_RAW_400))

    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: All400())


def _no_raw(text: str) -> None:
    for raw in ("HTTP 400", "Bad Request", "执行失败", "这一项无法查询", "grmp-errors.log"):
        assert raw not in text, "原样贴了中间件报错 / 单项口吻 / 日志路径:%s" % raw


def test_snaps_with_everything_down_says_it_once_for_the_instance(monkeypatch):
    _all400(monkeypatch)
    rc, out, err = _run(["snaps"])
    assert rc == 0, "查明了的结论,不是脚本出错 —— 报错退出模型会一遍遍重试"
    assert wdr_degrade.NOTHING_COLLECTED in out and "这次全部 2 项都查不了,原因相同" in out
    assert wdr_degrade.MIDDLEWARE_REASON in out and "中间件团队" in out and "详情编号 E-" in out
    _no_raw(out + err)
    assert err.startswith(followup.BLOCK_TITLE) and "不要重试" in err
    assert len((out + err).encode("utf-8")) < _MAX_BYTES


def test_collect_with_everything_down_says_it_once_and_stops(monkeypatch, tmp_path):
    _all400(monkeypatch)
    rc, out, err = _run(["collect", "--begin", "1", "--end", "2"])
    assert rc == 0
    assert wdr_degrade.NOTHING_COLLECTED in out and "这次全部 10 项都查不了,原因相同" in out
    assert "snap 1 → snap 2（快照时间读不到）" in out
    assert "## Deterministic Findings" not in out and "## Top SQL" not in out
    _no_raw(out + err)
    assert err.startswith(followup.BLOCK_TITLE) and "render --evidence" not in err, "没有证据,不给 render 命令"
    assert not (tmp_path / "gdaa" / wdr_store.DIR_NAME).exists(), "一项都没取到就不存证据包"
    assert not (tmp_path / "reports").exists() or not list((tmp_path / "reports").rglob("*.json")), "也不存档"
    assert len((out + err).encode("utf-8")) < _MAX_BYTES


def test_collect_json_with_everything_down_keeps_the_contract(monkeypatch):
    _all400(monkeypatch)
    rc, out, _ = _run(["collect", "--begin", "1", "--end", "2", "--format", "json"])
    d = json.loads(out)
    assert rc == 0 and d["unavailable"]["nothing_collected"] is True
    assert d["unavailable"]["total"] == 10 and {i["kind"] for i in d["unavailable"]["items"]} == {
        "window", "dimension", "native_report"}
    assert d["window_error"] and model.Evidence.from_dict(d).window_error == d["window_error"]


class _SwitchDown:
    def run(self, name, params=None):
        from common.grmp.client import user_error
        if name == "wdr.wdr_enabled":
            raise access.QueryError(user_error(_RAW_400))
        return [{"snapshot_id": "12", "start_ts": "2026-12-01 11:00", "end_ts": "2026-12-01 11:00", "dur_min": "0"},
                {"snapshot_id": "11", "start_ts": "2026-12-01 10:00", "end_ts": "2026-12-01 10:00", "dur_min": "0"}]


def test_snaps_still_lists_snapshots_when_only_the_switch_is_unreadable():
    out = S.snaps(_SwitchDown(), 20)
    assert "enable_wdr_snapshot=未知" in out and "`--begin 11 --end 12`" in out
    assert "快照开关读不到：" + wdr_degrade.MIDDLEWARE_REASON in out
    _no_raw(out)


def test_snaps_list_failure_alone_is_an_error_in_plain_words():
    class ListDown:
        def run(self, name, params=None):
            from common.grmp.client import user_error
            if name == "wdr.wdr_enabled":
                return [{"enable_wdr_snapshot": "on"}]
            raise access.QueryError(user_error(_RAW_400))

    with pytest.raises(S.common.DBError) as e:
        S.snaps(ListDown(), 20)
    assert str(e.value).startswith("快照列表读不到：" + wdr_degrade.MIDDLEWARE_REASON)
    _no_raw(str(e.value))


def test_a_window_that_cannot_be_read_is_one_unavailable_part_not_a_crash():
    """窗口读不到、各维度读得到:报告照出,窗口那一行只有快照号,原因进「无法查询的部分」。"""
    class WindowDown:
        def run(self, name, params=None):
            from common.grmp.client import user_error
            if name == "wdr.window":
                raise access.QueryError(user_error(_RAW_400))
            if name == "wdr.db_stat":
                return [{"xact_commit": "100", "xact_rollback": "0", "deadlocks": "0", "temp_bytes": "0",
                         "blks_hit": "100", "blks_read": "0"}]
            return []

    ev = C.collect_evidence(WindowDown(), model.Options(begin=1, end=2, top=10,
                                                        thresholds=thresholds.default_thresholds()))
    assert ev.window_error and any(d.available for d in ev.dims)
    out = report.render_evidence(ev)
    assert "（快照时间读不到）" in out and wdr_degrade.WINDOW_PART in out and "## Database Stat" in out


def test_render_with_session_accepts_only_evidence_from_the_same_connection(monkeypatch):
    monkeypatch.setattr(wdr.access, "for_conn", lambda conn, timeout=None: object())
    monkeypatch.setattr(wdr, "collect_evidence", lambda runner, opt: _ev())
    _, _, err = _run(["collect", "--begin", "11", "--end", "12"])
    command = _render_command(err) + ["--session", "samplehandle"]
    judgment = json.dumps(_INTERP, ensure_ascii=False)
    assert _run(command, stdin_text=judgment)[0] == 0
    monkeypatch.setattr(wdr.common.config, "resolved_name", lambda c: "other")
    rc, _, message = _run(command, stdin_text=judgment)
    assert rc == 1 and "不同连接" in message


@pytest.mark.parametrize("value,expected", [("error", None), ("empty", None), ("?", None), ("off", False), ("on", True)])
def test_snapshot_switch_unknown_survives_render(value, expected):
    class Switch:
        def run(self, name, params=None):
            if name == "wdr.wdr_enabled":
                if value == "error":
                    raise access.QueryError("not registered")
                return [] if value == "empty" else [{"enable_wdr_snapshot": value}]
            return [{"b_start": "2026-03-01 10:00", "e_start": "2026-03-01 11:00", "dur": "60"}]

    window = C.load_window(Switch(), model.Options(begin=11, end=12, node="dn"))
    restored = Window.from_dict(window.to_dict())
    assert restored.wdr_enabled is expected
    expected_text = "未知" if expected is None else value
    assert "enable_wdr_snapshot=" + expected_text in report._window(Evidence(window=restored))


def test_snaps_empty_switch_is_not_off():
    class Empty(_SwitchDown):
        def run(self, name, params=None):
            return [] if name == "wdr.wdr_enabled" else super().run(name, params)

    assert "enable_wdr_snapshot=未知" in S.snaps(Empty(), 20)
