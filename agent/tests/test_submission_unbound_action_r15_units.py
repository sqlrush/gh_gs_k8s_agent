"""只因没挂根因、没引实测编号被丢的自拟处置,不列进素材「未作为写作依据」一节(v1.7.7 第 15 轮,R3 的后续)。

现场(第 14 轮 H-WLC-06-gold RENEhKX 第二次提交):处置写在 detail 下、没有 root_cause_id 和 evidence_ids。R3 之前它因
「处置动作正文为空」不采用,素材只写一句「一条提交的处置没有正文」,模型在方向模式里自己写出建索引的处置,D5/K2 判过。
R3 读到正文后,它因「请指明建议所针对的已确证根因；建议须引用真实且已确证的实测证据」被丢,原文列进「以下提交原文未作为
写作依据。不要照写这些说法」:模型被明示别照写建索引,回答可能变差。
现在:被丢的缘由只有没挂根因(gate3.action_unlinked_root)、没引实测编号(gate3.high_evidence 且一个编号都没写)时,
修正记录只留中性一句「一条处置未挂根因，未采用」,原文留空、不进那一节;其余缘由(引了不存在的编号、对象对不上等)照旧列出原文。
不做「只有一个根因时自动挂上」:缺实测编号时挂上也过不了证据门。
夹具:fixtures/v177/r15_wl/wlc06_renehkx.json(台账)、fixtures/v177/r15_d5k2/renehkx_second.json(第二次提交原样)。
"""
import copy
import io
import json
import pathlib
import time
from dataclasses import replace

from common.evidence import submission
from common.evidence.ledger import EvidenceLedger, save_ledger
from test_evidence_probe_first_units import _diagnose

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177"
UNBOUND = "一条处置未挂根因，未采用"
SECTION = "以下提交原文未作为写作依据"


def _case():
    data = json.loads((FIXTURES / "r15_wl" / "wlc06_renehkx.json").read_text(encoding="utf-8"))
    judgment = json.loads((FIXTURES / "r15_d5k2" / "renehkx_second.json").read_text(encoding="utf-8"))["judgment"]
    return EvidenceLedger.from_dict(data["ledger"]), judgment


def _render(tmp_path, monkeypatch, capsys, ledger, judgment):
    """SKILL.md 原样写法:diagnose.py render --session <句柄> --ledger <台账> --judgment=- <<'JSON'。"""
    mod = _diagnose(tmp_path, monkeypatch, ledger.instance_key)
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
    code = mod.main(["render", "--session", "zjxx7wsmbtyr", "--ledger", str(path), "--judgment=-"])
    out = capsys.readouterr().out
    assert code == 0 and "证据门校验通过" in out, out[-1500:]
    return out


def test_renehkx_disposal_without_a_root_is_not_listed_as_do_not_copy(tmp_path, monkeypatch, capsys):
    ledger, judgment = _case()
    detail = judgment["actions"][0]["detail"]
    out = _render(tmp_path, monkeypatch, capsys, ledger, judgment)
    assert json.dumps(detail, ensure_ascii=False) not in out and detail[:20] not in out, out[-2500:]
    assert "请指明建议所针对的已确证根因" not in out and UNBOUND not in out
    shaped = submission.prepare_submission(ledger, judgment)
    (dropped,) = [c for c in shaped.corrections if c.field == "actions[0]"]
    assert (dropped.original, dropped.reason) == ("", UNBOUND)
    assert not shaped.judgment.actions


def test_disposal_dropped_for_another_reason_is_still_listed(tmp_path, monkeypatch, capsys):
    """对照:同一条挂上 RC1 后因「目标对象在根因证据中找不到」被丢,原文照旧列进那一节。"""
    ledger, judgment = _case()
    bound = copy.deepcopy(judgment)
    bound["actions"][0]["root_cause_id"] = "RC1"
    out = _render(tmp_path, monkeypatch, capsys, ledger, bound)
    section = out[out.index(SECTION):]
    assert json.dumps(bound["actions"][0]["detail"], ensure_ascii=False) in section
    assert "目标对象在根因证据中找不到" in section


def test_disposal_citing_an_unknown_id_is_still_listed():
    """对照:引了台账里没有的编号(不是没写编号)照旧列出原文(这次提交另因引用不存在的编号被退回)。"""
    ledger, judgment = _case()
    cited = copy.deepcopy(judgment)
    cited["actions"][0]["evidence_ids"] = ["E999"]
    shaped = submission.prepare_submission(ledger, cited)
    (dropped,) = [c for c in shaped.corrections if c.field == "actions[0]"]
    assert dropped.original and dropped.reason != UNBOUND and "请指明建议所针对的已确证根因" in dropped.reason
