"""写作素材 · 参数变更的「变更归因核对」与「变更解读要点」(common/evidence/asked.py、config_attribution.py,v1.7.0)。

钉住:
- 根因按参数变更作根因、证据门核对过时,结论要点写「这次参数变更就是根因」,不再写「变更清单里没看到直接涉及根因对象的项」;
- 根因没引变更记录、但实测里有变更参数的作用机理时,写「相关但本次结论没把它当依据」,也不写「没看到直接涉及根因对象」;
- 「补回被删的索引」只在台账里有 DDL 类变更(DDL 对象、DDL 条数大于 0、被删的索引)时给;「DDL 目录只列现存对象」
  在只有相关参数变化时不给;根因都是已核实的参数变更时两条都不给。
样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import param_change_fixture as fx  # noqa: E402
from common.evidence import asked, renderer  # noqa: E402
from common.evidence.schema import RootCause  # noqa: E402
from common.evidence.submission import prepare_submission  # noqa: E402

NO_OBJECT = "变更清单里没看到直接涉及根因对象的项"


def _roots(data):
    return [RootCause.from_dict(r) for r in data["root_causes"]]


def test_linked_parameter_change_is_named_as_the_cause():
    ledger = fx.ledger(fx.standard_items())
    lines, used, changed = asked.change_attribution(ledger, _roots(fx.judgment()), potential=False)
    verdict = lines[3]
    assert "这次参数变更就是根因" in verdict and "work_mem 65536 kB → 4096 kB" in verdict
    assert "回到记录里的原值 65536 kB" in verdict and NO_OBJECT not in verdict
    assert "E1" in used and changed == ["work_mem"]


def test_related_parameter_change_is_not_called_unrelated():
    ledger = fx.ledger(fx.standard_items())
    plain = fx.judgment(fx.root(evidence=("E2", "E4"), time_match=("E4",)))
    lines, _, _ = asked.change_attribution(ledger, _roots(plain), potential=False)
    assert "机理相关" in lines[3] and "不写「与变更无关」" in lines[3] and NO_OBJECT not in lines[3]


def test_unrelated_parameter_change_keeps_the_original_wording():
    items = [fx.guc_record(param="lockwait_timeout", old="120000", new="5000", unit="ms"), fx.avg_ms(), fx.calls(),
             fx.spill_after(), fx.spill_before()]
    plain = fx.judgment(fx.root(evidence=("E2", "E4"), time_match=("E4",)))
    lines, _, _ = asked.change_attribution(fx.ledger(items), _roots(plain), potential=False)
    assert NO_OBJECT in lines[3]


def test_index_notes_only_when_there_is_a_ddl_change():
    ledger = fx.ledger(fx.standard_items())
    roots = _roots(fx.judgment(fx.root(evidence=("E2", "E4"), time_match=("E4",))))
    assert asked.change_notes(ledger, roots) == []
    ddl = fx.item("E9", "record:gaussdb-changes", "变更概况", "DDL 条数", 2, ["实例"], "近 24 小时：DDL 条数 = 2")
    lines = asked.change_notes(fx.ledger([*fx.standard_items(), ddl]), roots)
    assert lines and lines[1].startswith("### 变更解读要点") and "CREATE INDEX CONCURRENTLY" in lines[3]


def test_without_ddl_only_the_catalog_caveat_is_given():
    """没有 DDL 类读数、也没有相关参数变化时只给「DDL 目录只列现存对象」,不给「补回被删的索引」。"""
    changes = fx.item("E9", "triage.changes", "change", "observed_changes", None, [], "近 24 小时：DDL 0 项")
    ledger = fx.ledger([changes, fx.avg_ms(), fx.calls(), fx.spill_after(), fx.spill_before()])
    lines = asked.change_notes(ledger, _roots(fx.judgment(fx.root(evidence=("E2", "E4"), time_match=("E4",)))))
    assert len(lines) == 3 and "对照上线变更单" in lines[2] and "补回被删的索引" not in "".join(lines)


def test_no_index_notes_when_every_root_is_a_linked_parameter_change():
    ddl = fx.item("E9", "record:gaussdb-changes", "DDL 变更", "修改时刻", "2030-01-02 10:30:00", ["app.t_other"],
                  "DDL 修改时刻 2030-01-02 10:30:00，DDL 变更：app.t_other 的 修改时刻 = 2030-01-02 10:30:00")
    ledger = fx.ledger([*fx.standard_items(), ddl])
    assert asked.change_notes(ledger, _roots(fx.judgment())) == []


def test_material_for_a_linked_change_does_not_steer_towards_unrelated():
    ledger = fx.ledger(fx.standard_items())
    result = prepare_submission(ledger, fx.judgment(actions=[fx.action(fx.SESSION)]))
    assert result.result.ok, result.result.violations
    text = renderer.render_writing_brief(ledger, result)
    assert "这次参数变更就是根因" in text and NO_OBJECT not in text
    assert "补回被删的索引" not in text and "work_mem 由 64MB 改成 4MB" in text
    assert "所引来源未证实该表述）" not in text.split("work_mem 由 64MB 改成 4MB")[0]
