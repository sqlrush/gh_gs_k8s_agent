"""主提示词 AGENTS.md · r2 补的三条写法规矩(通用机制,不含任何场景取值)。

钉住:技能命令不接管道 / 截断;数字照抄(可加千分位),不自行换算成万 / 亿,约数写「约 N 万（原值）」,比值照抄;点名语句写 sql_id;删 / 重建索引先核对使用者,
计划翻转优先改语句而不是删索引。
"""
import pathlib

AGENTS = pathlib.Path(__file__).resolve().parents[1] / "AGENTS.md"


def _text() -> str:
    return AGENTS.read_text(encoding="utf-8")


def test_skill_commands_are_not_piped_or_truncated():
    text = _text()
    assert "不要接管道或截断" in text and "`| head`" in text


def test_numbers_are_copied_and_approximations_keep_the_original():
    text = _text()
    assert "数字照抄素材原值（可加千分位）" in text and "不自行换算成「万 / 亿」" in text
    assert "确需约数时写成「约 N 万（原值）」" in text and "比值、百分比照抄素材里算好的值" in text


def test_named_statement_carries_sql_id():
    assert "点名为根因或处置对象时写上它的 sql_id" in _text()


def test_index_drop_requires_checking_users_first():
    text = _text()
    assert "删除或重建索引要先核对使用者" in text
    assert "不靠删索引逼计划" in text
