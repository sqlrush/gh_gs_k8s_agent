"""诊断侧产品文件的注释与说明不带测试语境(1.7.2 rc7)。

产品代码里的注释说明为什么这样做,不写某轮测试的题目、次数和作业:「一级对照题」「21 题回归共 33 次」「白名单作业」
这类说法换了测试集就失真,也把测试细节带进了产品。这里扫诊断侧 1.7.2 rc7 改过的产品文件。
"""
import pathlib
import re

_ROOT = pathlib.Path(__file__).resolve().parents[1]
FILES = (
    "skills/gaussdb-diagnose/scripts/diagnose.py", "skills/gaussdb-diagnose/SKILL.md",
    "skills/gaussdb-login/scripts/login.py",
    "skills/gaussdb-health/scripts/health.py", "skills/gaussdb-health/scripts/iitgroup.py",
    "skills/gaussdb-health/scripts/model.py", "skills/gaussdb-health/scripts/listcut.py",
    "skills/gaussdb-health/SKILL.md", "common/wl/cuthint.py",
    "common/evidence/submission.py", "common/evidence/renderer.py", "common/evidence/skillrec.py",
    "common/evidence/ledger.py", "common/evidence/relayed_facts.py", "common/triage/reltime.py",
    "common/triage/detail.py", "common/inspect/ledger_view.py", "common/skillrecord/__init__.py",
    # rc8:备库查询被恢复冲突取消(首诊读参数、领域写作要点、参数体检可 record)
    "common/triage/standby_cancel.py", "common/triage/pack.py", "common/triage/summary.py",
    "common/triage/assessment.py", "common/evidence/playbook.py", "common/skillrecord/config.py",
    "common/skillrecord/findings_env.py", "common/skillrecord/health.py",
    "skills/gaussdb-config/scripts/config.py", "skills/gaussdb-config/scripts/render.py",
    # 此刻安静不能说明对象、数据、计划、报错类现象正常(assessment.py、summary.py 已在上面)
    "common/triage/quiet_scope.py",
)
TEST_WORDS = re.compile(r"评测|评委|打分|[Mm]ock|剧本|题号|对照题|题回归|白名单作业|\d+ 题|共 \d+ 次|\d+ 次里|trajectory|"
                        r"rubric|\b(?:H-)?(?:WL|MEM|IO|LOCK|CONN)-\d")


def test_the_changed_product_files_carry_no_test_context():
    hits = []
    for rel in FILES:
        for no, line in enumerate((_ROOT / rel).read_text(encoding="utf-8").splitlines(), 1):
            if TEST_WORDS.search(line):
                hits.append("%s:%d: %s" % (rel, no, line.strip()[:80]))
    assert not hits, "\n".join(hits)


def test_the_pattern_catches_the_old_hint_comment():
    old = "# (停止码不是已解释)也算作没解释:rc6 的一级对照题与 21 题回归共 33 次里会出提示的有 14 次"
    assert TEST_WORDS.search(old)
    assert TEST_WORDS.search("白名单作业里只说现象的首诊(rc6 共 41 次)")
    assert not TEST_WORDS.search("分析类复合题自动延长到 260s"), "产品里本来就有的「复合题」不算"
