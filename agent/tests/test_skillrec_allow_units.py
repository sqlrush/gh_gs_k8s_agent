"""diagnose.py record 的放行规则(common/evidence/skillrec.py,r2 把 record 放行到诊断常用的只读技能)。

钉住:新放行的技能(lockwait、wdr collect、explain、sqltune、changes、waitevent、vacuum、procinfo、slowsql)能 record;
读调用方输入、往文件 / 别的台账写、真执行语句、现场持续采样的参数一律拒,提示写明原因;argparse 认前缀缩写,
缩写与「=」写法同样拒;record 自己补的参数(--format / --session / -c / --conn)连缩写、连写值都拒;
负数 sql_id 不误判;单独的 -- 拒。另:同一维度只留一个潜在根因落点;回显没展开的发现点名指标;
统计 / 计划类读数在没有专门现象时也算对题。全部不连库,样例是通用假名字。
"""
import pytest

from common.evidence import skillrec
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import nextrec

NEW = ["gaussdb-lockwait", "gaussdb-wdr", "gaussdb-explain", "gaussdb-sqltune", "gaussdb-changes",
       "gaussdb-waitevent", "gaussdb-vacuum", "gaussdb-procinfo", "gaussdb-slowsql"]
SUPPORTED = ["gaussdb-health", "gaussdb-memanalyze", "gaussdb-topsql"] + NEW


def _parse(*words):
    return skillrec.parse_command(list(words), SUPPORTED)


def _rejects(why, *words):
    with pytest.raises(skillrec.RecordUsageError, match=why):
        _parse(*words)


# ---------------------------------------------------------------- 放行

@pytest.mark.parametrize("words,label", [
    (("gaussdb-lockwait", "--from", "2026-01-02 03:00", "--to", "2026-01-02 03:30"), "gaussdb-lockwait"),
    (("gaussdb-wdr", "collect", "--begin", "11", "--end", "12", "--focus", "top-sql"), "gaussdb-wdr collect"),
    (("gaussdb-explain", "--sql-id", "123456789"), "gaussdb-explain"),
    (("gaussdb-explain", "--pid", "140001"), "gaussdb-explain"),
    (("gaussdb-sqltune", "-123456789", "--schema", "demo_s"), "gaussdb-sqltune"),       # 负数 sql_id 不误判
    (("gaussdb-changes", "--hours", "6", "--detail"), "gaussdb-changes"),
    (("gaussdb-waitevent", "--begin", "11", "--end", "12"), "gaussdb-waitevent"),
    (("gaussdb-vacuum", "--limit", "10"), "gaussdb-vacuum"),
    (("gaussdb-procinfo", "demo_s.demo_proc"), "gaussdb-procinfo"),
    (("gaussdb-slowsql", "--threshold", "500", "--from", "2026-01-02 03:00"), "gaussdb-slowsql"),
])
def test_new_read_only_skills_are_accepted(words, label):
    assert _parse(*words).label == label


def test_new_skills_need_a_converter_to_be_recordable():
    with pytest.raises(skillrec.RecordUsageError, match="暂不支持 record"):
        skillrec.parse_command(["gaussdb-vacuum"], ["gaussdb-health"])


def test_wdr_only_allows_collect():
    for sub in ("snaps", "render"):
        _rejects("只放行子命令", "gaussdb-wdr", sub)
    _rejects("只放行子命令", "gaussdb-wdr")


# ---------------------------------------------------------------- 禁用参数

@pytest.mark.parametrize("words,why", [
    (("gaussdb-lockwait", "--deadlock-log", "-"), "读调用方"),
    (("gaussdb-lockwait", "--deadlock", "x.log"), "读调用方"),                    # 前缀缩写
    (("gaussdb-lockwait", "--deadlock-log=x.log"), "读调用方"),                   # = 写法
    (("gaussdb-wdr", "collect", "--begin", "1", "--end", "2", "--save-html", "/tmp/x"), "往文件"),
    (("gaussdb-wdr", "collect", "--save-h=/tmp/x"), "往文件"),
    (("gaussdb-wdr", "collect", "--save-evidence", "/tmp/x"), "往文件"),
    (("gaussdb-wdr", "collect", "--save", "/tmp/x"), "往文件"),
    (("gaussdb-explain", "--sql-stdin"), "读调用方"),
    (("gaussdb-explain", "--sql-id", "1", "--analyze"), "真执行"),
    (("gaussdb-explain", "--sql-id", "1", "--ana"), "真执行"),
    (("gaussdb-sqltune", "1", "--ledger", "x"), "别的台账"),
    (("gaussdb-sqltune", "1", "--led=x"), "别的台账"),
    (("gaussdb-sqltune", "1", "--analyze"), "真执行"),
    (("gaussdb-sqltune", "--sql-stdin"), "读调用方"),
    (("gaussdb-slowsql", "--export"), "往文件"),
    (("gaussdb-slowsql", "--exp"), "往文件"),
    (("gaussdb-topsql", "--from", "x", "--live"), "现场持续采样"),
    (("gaussdb-topsql", "--from", "x", "--window=60"), "现场持续采样"),
])
def test_banned_flags_are_rejected_with_their_reason(words, why):
    _rejects(why, *words)


@pytest.mark.parametrize("word", ["--format", "--form", "--format=markdown", "--session", "--sess=x", "--conn",
                                  "--co", "-c", "-cother", "-c=other"])
def test_reserved_flags_and_their_abbreviations_are_rejected(word):
    _rejects("自己补", "gaussdb-vacuum", word)


def test_a_bare_double_dash_is_rejected():
    _rejects("单独的 --", "gaussdb-procinfo", "--", "demo_s.demo_proc")


def test_flag_hit_rules():
    assert skillrec.flag_hit("--dead", ("--deadlock-log",)) == "--deadlock-log"
    assert skillrec.flag_hit("--", ("--deadlock-log",)) == ""
    assert skillrec.flag_hit("-123", ("-c", "--conn")) == ""
    assert skillrec.flag_hit("--schema", ("--session", "--sql-stdin")) == ""
    assert skillrec.flag_hit("--sql-id", ("--sql-stdin",)) == ""


# ---------------------------------------------------------------- 落点与回显

def _ledger(query="查询越来越慢"):
    return EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text=query,
                          eval_window={"begin": "now", "end": "now", "mode": "now"},
                          items=(EvidenceItem(id="E1", source="triage.changes", summary="近 24 小时没有变更"),))


def _finding(cat, metric, obj, sev=2):
    return {"source": "gaussdb-vacuum", "category": cat, "metric": metric, "value": "1", "objects": [obj],
            "summary": "%s %s %s" % (cat, obj, metric), "severity": sev}


def _conv(rows):
    return lambda skill, payload, **kw: rows


def test_seeds_keep_one_per_category_the_most_severe_first():
    rows = [_finding("SQL 统计", "统计信息过旧", "a.t1", 2), _finding("SQL 统计", "统计信息过旧", "a.t2", 3),
            _finding("等待事件", "等待占比", "a.t3", 2)]
    rec = skillrec.record(_ledger(), _parse("gaussdb-vacuum"), {}, _conv(rows))
    assert [it.objects[0] for it in rec.seeds] == ["a.t2", "a.t3"]


def test_echo_names_findings_that_were_not_listed():
    rows = [_finding("SQL 统计", "发现 %d" % i, "a.t%d" % i) for i in range(skillrec.MAX_ECHO + 8)]
    cmd = _parse("gaussdb-vacuum")
    rec = skillrec.record(_ledger(query="连接数满了"), cmd, {}, _conv(rows))   # 不对题:没有落点,回显只列前几条
    assert rec.severities[:2] == (2, 2) and not rec.seeds
    lines = skillrec.summary_lines(rec, cmd)
    hidden, = [line for line in lines if line.startswith("（没展开的发现还有")]
    names = hidden[len("（没展开的发现还有："):-1].split("，")
    assert names == ["发现 %d" % i for i in range(skillrec.MAX_ECHO, skillrec.MAX_ECHO + skillrec.MAX_HIDDEN_FINDINGS)]


def test_echo_has_no_hidden_line_when_only_plain_readings_are_folded():
    rows = [dict(_finding("概况", "读数 %d" % i, "实例"), severity=0) for i in range(skillrec.MAX_ECHO + 3)]
    cmd = _parse("gaussdb-vacuum")
    lines = skillrec.summary_lines(skillrec.record(_ledger(), cmd, {}, _conv(rows)), cmd)
    assert any("其余 3 条" in line for line in lines) and not any("没展开的发现" in line for line in lines)


def test_statistics_and_plan_readings_are_on_topic_for_generic_slowness():
    for text in ("SQL 统计 统计信息过旧", "计划 估算行数偏差", "ANALYZE 距今", "last analyze"):
        assert nextrec.on_topic("查询变慢了", "gaussdb-sqltune", text), text
    assert not nextrec.on_topic("查询变慢了", "gaussdb-health", "Storage Usage 表空间")
