"""inspect.py detail 的证据区块读巡检台账全部条目(common/inspect/ledger_view.py),回执平台发现列关键读数。

钉住:健康检查、平台、record 补采、首诊各类条目都看得到;分页(每页 PAGE_SIZE 条、摘要截短)、按编号看全文、
按来源筛;参数写错说清;不是巡检台账、其余区块照旧交诊断脚本。回执「平台发现」里存储空间、可恢复时间段、备份
排在前面、每条截短,截掉的条目指向 detail。样例是通用假名字。
"""
import importlib.util
import pathlib

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.inspect import ledger_view as lv, receipt

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"


def _it(n, source, summary="读数"):
    return EvidenceItem(id="E%d" % n, source=source, summary=summary, ts="2030-01-03 09:55:00", objects=("实例",))


def _ledger(inspect=True):
    items = [_it(i, "triage.sql_delta") for i in range(1, 8)]
    items += [_it(i, "api:api.gaussdb.instance.volume_usage", "存储已用 1562.6 GB，共 4096.0 GB") for i in range(8, 10)]
    items += [_it(i, "record:gaussdb-health", "复制槽 s1 未活跃 " + "很长" * 200) for i in range(10, 40)]
    items += [_it(40, "record:gaussdb-memanalyze snapshot")]
    return EvidenceLedger(ledger_id="L-v", instance_key="k", env_summary="e", items=tuple(items),
                          inspect={"work": "", "window": {}} if inspect else {})


def test_pages_cover_every_item_with_clipped_summaries():
    first = lv.render(_ledger())
    assert "共 40 条，第 1/2 页" in first and "[E1]" in first and "[E20]" in first and "[E21]" not in first
    assert "健康检查 30 条（--source health）" in first and "管控平台 2 条（--source platform）" in first
    assert max(len(ln) for ln in first.splitlines()) < lv.LINE_CHARS + 60
    second = lv.render(_ledger(), page=2)
    assert "[E21]" in second and "[E40]" in second and "record 补采" in second


def test_ids_give_full_summaries_and_source_filters():
    got = lv.from_argv(_ledger(), "", "E10,E8-E9,E99", "")
    assert "[E10]" in got and "[E8]" in got and "[E9]" in got and "很长" * 150 in got and "台账里没有：E99" in got
    plat = lv.from_argv(_ledger(), "", "", "platform")
    assert "管控平台，共 2 条" in plat and "[E1]" not in plat


@pytest.mark.parametrize("page, ids, source, why", [
    ("3", "", "", "页码超出范围"), ("x", "", "", "--page 要写数字"), ("", "E5-E2", "", "编号范围不对"),
    ("", "abc", "", "编号写成"), ("", "", "kb", "--source 只认")])
def test_bad_arguments_are_explained(page, ids, source, why):
    with pytest.raises(lv.ViewError, match=why):
        lv.from_argv(_ledger(), page, ids, source)


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("gsdb_inspect_cli_view", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_detail_reads_the_inspection_ledger_and_forwards_the_rest(cli, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    path = str(save_ledger(_ledger()))
    calls = []
    monkeypatch.setattr(cli, "_forward", lambda sub, argv, *rest: calls.append(argv) or (0, "forwarded\n", ""))
    assert cli.cmd_forward("detail", ["--session", "h", "--ledger", path, "--section", "evidence", "--page", "2"]) == 0
    assert "[E40]" in capsys.readouterr().out and calls == []
    assert cli.cmd_forward("detail", ["--session", "h", "--ledger", path, "--page", "9"]) == 2
    assert "页码超出范围" in capsys.readouterr().err
    assert cli.cmd_forward("detail", ["--session", "h", "--ledger", path, "--section", "candidate_causes"]) == 0
    plain = str(save_ledger(_ledger(inspect=False)))
    assert cli.cmd_forward("detail", ["--session", "h", "--ledger", plain]) == 0
    assert len(calls) == 2                                                           # 其余区块与诊断台账照旧转交


def test_receipt_lists_key_platform_readings_first_and_points_to_detail():
    from common.inspect import platform_probe as pp
    from common.inspect.facts import Fact

    def out(name, summary, slot="phenomenon", count=1):
        return pp.Outcome(name, "api." + name, "ok", "平台", fact=Fact("api:api." + name, summary, slot,
                                                                     values={"probe": name, "count": count}))
    result = pp.ProbeResult((out("instance_info", "实例 x 状态 ACTIVE", "object"), out("hosts", "主机 3 台", "object"),
                             out("backups", "备份 3 次：" + "auto COMPLETED；" * 30, "change"),
                             out("storage_usage", "存储已用 1562.6 GB，共 4096.0 GB，使用率 38.15%"),
                             out("restorable_window", "最近可恢复到 D-1 15:38:36"), out("tasks", "没有任务", "change", 0)))
    lines = result.lines()
    assert [ln.split("：", 1)[0] for ln in lines[:3]] == ["平台"] * 3
    assert "备份 3 次" in lines[0] and "存储已用" in lines[1] and "最近可恢复到" in lines[2]
    head = receipt.Head(instance="10.0.0.9", db="postgres", role="主库", version="v", level="L0", level_reason="x",
                        limit_s=300, cutoff_s=255, elapsed_s=30, slot_line="对象✔", work="/w", ledger_path="/l.json",
                        handle="h", script_path="/s/inspect.py", findings=tuple(lines) * 3)
    text = receipt.head_text(head)
    assert "存储已用 1562.6 GB" in text and "最近可恢复到" in text
    assert "detail 加 --source platform" in text
    assert sum(1 for ln in text.splitlines() if ln.startswith("- 平台：")) >= receipt.PLATFORM_MIN_LINES
    assert all(len(ln) <= receipt.PLATFORM_LINE_CHARS + 10 for ln in text.splitlines() if ln.startswith("- 平台："))


def test_receipt_never_leaves_supplement_permission_implicit(monkeypatch):
    from common.inspect import receipt
    head = receipt.Head(instance="10.0.0.9", db="biz", role="主库", version="v", level="L1", level_reason="x",
                        limit_s=300, cutoff_s=255, elapsed_s=30, slot_line="对象✔", work="/w", ledger_path="/l.json",
                        handle="h", script_path="/s/inspect.py")
    monkeypatch.setenv("AGENT_ROLE", "inspect")
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    for mode in ("off", "invalid", "propose", "run", "full"):
        monkeypatch.setenv("GSDB_WL_INSPECT", mode)
        text = receipt.head_text(head)
        assert ("白名单补查关闭" in text) == (mode in ("off", "invalid"))
        assert ("whitelist.py search" in text) == (mode in ("run", "full"))
        assert ("whitelist.py propose" in text) == (mode in ("propose", "full"))
        assert ("decides" in text and "schema_name:String" in text) == (mode in ("propose", "full"))
        assert ("gaussdb-whitelist run" in text) == (mode in ("run", "full"))
        assert "kb.py query --q" in text and "kb.py show" in text
