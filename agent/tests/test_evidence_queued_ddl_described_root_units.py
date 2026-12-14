"""证据门 · 根因对象写成描述性文字时,「取消排队中的 DDL」处置不被剔掉(v1.7.0)。

现场:根会话 7(报表,事务内空闲,持 AccessShareLock)挡住排他 DDL 会话 8,DDL 后面又排着别的会话;首诊给出
A-E1-DDL「由 DBA 取消(或由发起方撤回)这条排队中的 DDL,改到低峰重做」。模型选了这个候选、但把根因的 primary_object
写成「会话 7(app-b,s.t AccessShareLock)」这类描述性文字时,证据门原来只认整串就是会话号的写法,认不出根会话,
等待边那一段实测没投影进来,DDL 会话 8 被当成「另一个对象」,处置被悄悄剔掉。钉住:描述里点到的会话号照样认作根会话,
这条处置照写采用;等待边对不上的照旧退回。样例是通用假名字。
"""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_triage_queued_ddl_units as q  # noqa: E402
from common.evidence import prepare_submission  # noqa: E402


def _submit(status, primary=None, title=None):
    root = {"candidate_id": "E1", **({"primary_object": primary} if primary else {}), **({"title": title} if title else {})}
    if status == "potential":
        root["missing"] = "只有库内一类来源"
    return prepare_submission(q._ledger(q._item()), {
        "status": status, "root_causes": [root],
        "actions": [{"root_cause_id": "RC1", "candidate_id": "A-E1-DDL"}, {"root_cause_id": "RC1", "candidate_id": "A-E1-APP"}]})


def _kept(result):
    return [a.candidate_id for a in result.judgment.actions]


def test_described_root_object_keeps_the_queued_ddl_cancel():
    for status in ("potential", "confirmed"):
        result = _submit(status, primary="会话 7（app-b，s.t AccessShareLock）")
        assert result.result.ok, (status, result.result.violations)
        assert "A-E1-DDL" in _kept(result), (status, [c.reason for c in result.corrections])


def test_plain_root_object_still_works():
    result = _submit("potential")
    assert result.result.ok and "A-E1-DDL" in _kept(result)


def test_described_root_naming_another_session_does_not_borrow_the_waiter_edge():
    result = _submit("potential", primary="会话 99（app-x，s.t）")
    assert "A-E1-DDL" not in _kept(result) or not result.result.ok
