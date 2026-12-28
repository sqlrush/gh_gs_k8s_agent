"""gaussdb-config --show 已带出参数现值时,record 回执不再提示 --dims(v1.7.8,common/evidence/skillrec.py)。

1.7.7 里问「账户流水不涨了」,模型执行 record -- gaussdb-config --show session_replication_role,回执记下了
「session_replication_role 的 现值 = origin」,末尾还写「要某一维度的逐行明细，在 record 与 -- 之间加 --dims <维度>
再执行一次（可选：库级 / 用户级参数覆盖）」;模型照做又查了一次同一参数,提交被推到 117 秒。
命令按 SKILL.md 的原样写法(record --session <句柄> --ledger <台账> -- gaussdb-config --show <参数>)走 skillrec.cli,
技能输出是 config.py --format json 的形状(参数与覆盖都是通用假名字)。
"""
import json
import pathlib

from common.evidence import skillrec
from common.evidence.ledger import EvidenceLedger

DIMS_HINT = "要某一维度的逐行明细"
OVERRIDE = {"scope": "用户 dbmon_ro（所有库）", "db": "", "role": "dbmon_ro", "param": "statement_timeout",
            "value": "15000", "kind": "timeout"}


def _payload(shown):
    return {"skill": "gaussdb-config", "findings": [], "shown": shown,
            "db_role_overrides": {"items": [OVERRIDE], "limit": "会话里 SET 的值查不了"}}


def _record(argv, payload):
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="账户流水从昨晚开始就不涨了",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    out, err, seen = [], [], []

    def run(argv_, **_kw):
        seen.append(list(argv_))
        return type("P", (), {"returncode": 0, "stderr": "", "stdout": json.dumps(payload, ensure_ascii=False)})()
    rc = skillrec.cli(["--", *argv], ledger=ledger, ledger_ref="/tmp/l.json", budget_s=120.0,
                      update=lambda fn: fn(ledger), skills_dir=pathlib.Path("/skills"), session="s1",
                      run=run, out=out.append, err=err.append)
    assert rc == 0, err
    assert any("--session" in a and "s1" in a for a in seen), seen
    return "\n".join(out)


def test_shown_setting_value_does_not_offer_dims_again():
    shown = [{"name": "session_replication_role", "setting": "origin", "unit": "", "human": "-",
              "changed_from_default": False, "apply": "会话级可改（超级用户）", "source": "default"}]
    text = _record(["gaussdb-config", "--show", "session_replication_role"], _payload(shown))
    assert "session_replication_role 的 现值 = origin" in text, text
    assert DIMS_HINT not in text and "--dims" not in text, text


def test_dims_are_still_offered_without_a_shown_value():
    assert DIMS_HINT in _record(["gaussdb-config"], _payload([])), "没点名参数时照旧提示可选维度"
    missing = [{"name": "no_such_param", "missing": True}]
    assert DIMS_HINT in _record(["gaussdb-config", "--show", "no_such_param"], _payload(missing)), "参数不存在不算带出现值"


def test_skill_doc_says_one_query_per_parameter_in_the_same_step_as_propose_and_changes():
    doc = (pathlib.Path(__file__).resolve().parents[1] / "skills" / "gaussdb-diagnose" / "SKILL.md").read_text(encoding="utf-8")
    para = next(line for line in doc.splitlines() if "**当次实测到的持久状态" in line)
    assert "同一参数只查一次" in para and "gaussdb-config --show" in para and "不再带 `--dims` 重查" in para, para[-400:]
    assert "`propose`" in para and "gaussdb-changes" in para and "放在同一步一起发" in para, para[-400:]
