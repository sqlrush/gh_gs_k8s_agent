"""白名单「对齐到本版」SQL(agent/tools/whitelist_align.py → docs/delivery/scripts-align.sql,2026-11-30)。"""
import pathlib
import re
import sys

_AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_AGENT / "tools"))

import whitelist_align as wa  # noqa: E402

_ROOT = _AGENT.parent
ALIGN = (_ROOT / wa.OUT).read_text(encoding="utf-8")
FULL = (_ROOT / "docs" / "delivery" / "scripts.sql").read_text(encoding="utf-8")


def _inserts(text):
    return {m.group(1): m.group(0) for m in re.finditer(
        r"INSERT INTO grmp\.script_config \(.*?\) VALUES \(grmp\.script_config_seq\.nextval, 'SQL', '([^']+)'.*?uuid\(\)\);\n",
        text, re.S)}


def test_the_committed_align_sql_is_up_to_date():
    assert wa.render() == ALIGN, "脚本或交付集变了:重跑 python3 agent/tools/whitelist_align.py"


def test_it_updates_every_shipped_script_by_name_and_offers_an_insert_for_each():
    full = _inserts(FULL)
    updates = re.findall(r"^ WHERE script_name = '([^']+)';$", ALIGN, re.M)
    assert sorted(updates) == sorted(full) and len(updates) == len(set(updates))
    assert _inserts(ALIGN) == full, "补登记的 INSERT 与全量 scripts.sql 逐字一致(现场导入过的形态)"
    assert len(re.findall(r"^-- \[([^\]]+)\]$", ALIGN, re.M)) == len(full), "每条 INSERT 前标脚本名,现场按名字挑"


def test_the_header_says_which_part_to_run_whole_and_which_only_for_the_missing_ones():
    head = ALIGN[:ALIGN.index("UPDATE grmp.script_config")]
    assert "整段执行" in head and "只执行部署自检报「缺」的那几条" in head
    assert not re.search(r"agent-v\d|20\d\d-\d\d-\d\d", head), "内容只由交付集决定,不写版本号与日期"
