"""巡检首诊模板预填的缺口「只有库内实测一类来源…」,台账里已有管控接口实测时按缺的确证条件重写(v1.7.8,
corrections.Material.root / missing_text.template_gap_stale)。

现场:告警核实「活跃会话数过高」,库内阻塞链(空闲事务持锁挡住 161 个会话)与平台告警、监控曲线等 14 条管控接口实测
都已取到;模型三次 render 没过证据门,修正机会用完后按台账预填的提交块收尾。预填块是首诊时生成的,缺口写着「只有库内
实测一类来源：跑 inspect.py check 补调库外接口，或用 record 的 platform 函数按需取备份、任务、操作日志、监控曲线」,
素材与「待人工确认」照抄,回答把已经取到的库外来源写成没取,还叫人去跑内部命令。
钉住:
  · 缺口正是这句模板原文、台账里又有管控接口实测时,换成按缺的确证条件写的说法(missing_text.default_missing),
    不提库外来源没取、不带内部命令;不记成「提交原文未作为写作依据」(那会把原句再列进素材);
  · 台账里没有管控接口实测、或缺口是模型自己写的,原样保留;
  · SKILL.md 原样写法(render 带 --session)出的素材同样如此。"""
import io
import json

from common.evidence import missing_text
from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.renderer import render_writing_brief
from common.evidence.submission import prepare_submission
from common.triage.summary import INSPECT_MISSING

AT = "2026-12-27 10:07:14"
ROOT_PID = "140213876543232"


def _chain():
    return EvidenceItem("E1", "triage.lock_chain",
                        "阻塞根会话 %s(report-svc, state=idle in transaction，持锁方已空闲 2387.9s) 挡住 161 个等待会话" % ROOT_PID,
                        category="lock", metric="blocked_sessions", value=161, objects=(ROOT_PID, "report-svc"), ts=AT)


def _alarm():
    return EvidenceItem("E20", "api:api.tpops.alarm.records", "平台告警记录「数据库活跃会话数过高」:首次 2026-12-27 09:57:55,仍激活",
                        category="alarm", metric="告警", value=1, objects=("实例",), ts=AT)


def _ledger(*items):
    return EvidenceLedger("20261227-100716-d4a79d7f8f85", "10.0.0.9__postgres", "GaussDB 主库", items=tuple(items),
                          query_text="数据库活跃会话数过高的告警，帮我核实一下原因")


def _judgment(missing=INSPECT_MISSING):
    return {"status": "potential", "root_causes": [{
        "primary_object": ROOT_PID, "title": "空闲事务持锁阻塞后续请求", "evidence_ids": ["E1"], "missing": missing}]}


def test_template_gap_is_stale_only_with_platform_readings():
    assert missing_text.template_gap_stale(INSPECT_MISSING, _ledger(_chain(), _alarm()))
    assert missing_text.template_gap_stale(" %s " % INSPECT_MISSING, _ledger(_chain(), _alarm()))
    assert not missing_text.template_gap_stale(INSPECT_MISSING, _ledger(_chain()))
    assert not missing_text.template_gap_stale("还差告警起涨时刻的阻塞链", _ledger(_chain(), _alarm()))
    assert not missing_text.template_gap_stale("", _ledger(_chain(), _alarm()))


def test_submitted_gap_is_rewritten_when_platform_readings_exist():
    ledger = _ledger(_chain(), _alarm())
    sub = prepare_submission(ledger, _judgment())
    assert sub.result.ok, sub.result.violations
    (root,) = sub.judgment.confirmed_root_causes()
    assert root.missing == missing_text.default_missing(root, ledger) and root.missing != INSPECT_MISSING
    assert "inspect.py" not in root.missing and "平台侧" not in root.missing, root.missing
    assert not any("missing" in c.field for c in sub.corrections), "不把模板原句记成提交原文"
    brief = render_writing_brief(ledger, sub)
    assert "只有库内实测一类来源" not in brief and "inspect.py check" not in brief, brief


def test_gap_kept_without_platform_readings_or_when_written_by_the_model():
    sub = prepare_submission(_ledger(_chain()), _judgment())
    assert sub.result.ok, sub.result.violations
    assert sub.judgment.confirmed_root_causes()[0].missing == INSPECT_MISSING
    own = "还差告警起涨时刻与这条阻塞链的对应"
    sub = prepare_submission(_ledger(_chain(), _alarm()), _judgment(own))
    assert sub.judgment.confirmed_root_causes()[0].missing == own


def test_render_with_session_drops_the_stale_template_gap(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法(带 --session):照抄预填块提交,素材不再写「只有库内实测一类来源」。"""
    from test_evidence_probe_first_units import _diagnose

    mod = _diagnose(tmp_path, monkeypatch, "10.0.0.9__postgres")
    path = save_ledger(_ledger(_chain(), _alarm()))
    out, code = "", 3
    for _ in range(2):           # 能查先查:第一次可能退回补查,原样重交一次就出素材
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_judgment(), ensure_ascii=False)))
        code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
        out = capsys.readouterr().out
        if code != 3:
            break
    assert code == 0 and "潜在根因" in out, out[-1500:]
    assert "只有库内实测一类来源" not in out and "inspect.py check" not in out, out[-1500:]
