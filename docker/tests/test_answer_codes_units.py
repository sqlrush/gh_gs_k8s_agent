"""回答出口里技能报告的内部写法(docker/opencode-plugins/answer-codes.js,经 answer-tone.js 的 cleanAnswer 接上):

  · 规则编号 R1–R4:「命中 R3、R4」之外,「属于 R4」「原因是 R4：……」「被 R4 阻塞」「标了 R3、R4」、表格里整格的编号,
    在谈清理 / 死元组 / 回收的行里换成规则名或去掉编号;括注是在解释规则的只留解释,「已运行 N 秒」这类状态照留;
    别的行里的(「R2 机房」)、用户原话里出现过的、「R3、R4：……」这种冒号管整组的不动;
  · 单独放在反引号里的词表检查码当正文处理,别的行内代码不动;「阈值 0（存在即命中）」整段去掉(门槛 0 不算读数);
  · 英文维度名挨着中文时换成中文简称,英文句子里的不动;「active N、idle N、IIT N」换成中文;
  · 规则名、检查码、门槛写法、维度名与简称、概况标题行与技能源码逐字核对;
  · 每条都核对清理前后事实数字集合一致、没有走到「对不上就原样交付」。
"""
import ast
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()
_CODES = (_PLUGINS / "answer-codes.js").as_uri()
_SKILLS = _PLUGINS.parents[1] / "agent" / "skills"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers, keptIds} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(cases.map(c => {
  const r = cleanAnswer(c.text, {keep: keptIds(c.question || "")})
  return {text: r.text, changed: r.changed, reverted: Boolean(r.reverted),
          before: factNumbers(c.text), after: factNumbers(r.text)}
})))
"""


def _node(tmp_path, source, payload, *argv):
    script = tmp_path / "run.mjs"
    script.write_text(source, encoding="utf-8")
    proc = subprocess.run(["node", str(script), *argv], input=json.dumps(payload), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _clean(tmp_path, texts, question="", dropped=()):
    """逐条清理;每条都核对事实数字集合不变(dropped:随检查门槛一起去掉、不算读数的数字)、没有走到「原样交付」。"""
    out = _node(tmp_path, _CLEAN, [{"text": t, "question": question} for t in texts], _TONE)
    for case in out:
        assert sorted(set(case["before"]) - set(dropped)) == case["after"], case
        assert not case["reverted"], case
    return out


def _pairs(tmp_path, pairs, question="", dropped=()):
    got = [c["text"] for c in _clean(tmp_path, [a for a, _ in pairs], question, dropped)]
    assert got == [b for _, b in pairs]


def _kept(tmp_path, texts, question=""):
    out = _clean(tmp_path, texts, question)
    assert [c["text"] for c in out] == texts
    assert all(c["changed"] == [] for c in out)


# ---------------------------------------------------------------- 规则编号

def test_bare_rule_ids_in_lines_about_cleanup_become_rule_names(tmp_path):
    _pairs(tmp_path, [
        ("两张表的死元组都被这个事务挡着，属于 R4。", "两张表的死元组都被这个事务挡着，属于「有更老的事务挡着回收」的情形。"),
        ("死元组降不下来，主要原因是 R4：有更老的事务阻挡了回收，并非参数太保守。",
         "死元组降不下来，主要原因是有更老的事务阻挡了回收，并非参数太保守。"),
        ("它反复运行但死元组不下降，是因为被 R4 阻塞。", "它反复运行但死元组不下降，是因为被更老的事务阻塞。"),
        ("真正卡住回收的是 **R4：有更老的事务占着快照，挡住回收**。", "真正卡住回收的是 **有更老的事务占着快照，挡住回收**。"),
        ("- R3：死元组比例高，且这张表大到值得管；R4：有更老的事务挡着回收。",
         "- 死元组比例高，且这张表大到值得管；有更老的事务挡着回收。"),
        ("## R4：卡住回收的事务\n\n先处理挡着回收的事务。", "## 卡住回收的事务\n\n先处理挡着回收的事务。"),
        ("报告里两张表都标了 R3、R4：先处理挡着回收的事务。",
         "报告里两张表都标了「死元组比例高」和「有更老的事务挡着回收」：先处理挡着回收的事务。"),
        ("| t_a | 543 MB | 1216 秒前 | R3、R4（autovacuum 清理中，已运行 1198 秒） |",
         "| t_a | 543 MB | 1216 秒前 | 死元组比例高、有更老的事务挡着回收（autovacuum 清理中，已运行 1198 秒） |"),
    ])


def test_a_note_after_a_rule_id_is_kept_unless_it_explains_the_rule(tmp_path):
    _pairs(tmp_path, [
        # 状态括注(带数字、讲的不是规则本身)留在规则名后面,不顶替规则名
        ("表上命中 R3、R4（autovacuum 清理中，已运行 1198 秒）。",
         "表上命中「死元组比例高」和「有更老的事务挡着回收」（autovacuum 清理中，已运行 1198 秒）。"),
        ("表上命中 R3（死元组偏多）、R4（autovacuum 清理中）。",
         "表上命中「死元组偏多」、「有更老的事务挡着回收」（autovacuum 清理中）。"),
        ("表上命中 R4（最老事务挡着回收已 189 秒）。", "表上命中「有更老的事务挡着回收」（最老事务挡着回收已 189 秒）。"),
        # 在解释规则的只留解释
        ("仍命中 R4（回收被阻塞）。", "仍命中「回收被阻塞」。"),
    ])


def test_rule_ids_outside_cleanup_lines_or_named_by_the_user_are_kept(tmp_path):
    _kept(tmp_path, [
        "| R2 | 机房 | 3 台 |",
        "故障机房是 R2。",
        "命中率高，R4 与 R3 两张报表都正常。",
        # 冒号后面不是在讲这条规则(引号里的规则名不算);「R3、R4：」冒号管的是整组
        "R4：命中时先处理该事务，死元组才会降。",
        "死元组检查里两张表都是 R3、R4：有更老的事务挡着回收时要先处理。",
        # 范围里的编号不是点名某一条
        "写清这张表命中了哪几条规则（R1~R4）和各自的证据，死元组才好核对。",
    ])
    _kept(tmp_path, ["死元组回收慢的机房是 R2。", "主要原因是 R4：有更老的事务阻挡了回收。"],
          question="R2 机房和 R4 机房的死元组回收为什么慢？")


# ---------------------------------------------------------------- 检查码与门槛

def test_a_known_check_code_alone_in_backticks_is_named_and_the_zero_threshold_goes(tmp_path):
    _pairs(tmp_path, [
        ("15:24:31 发现实例有 1 个阻塞回收的事务（命中 `VACUUM_XMIN_BLOCKED`，阈值 0，存在即命中）：会话 7 的事务已持续 189 秒。",
         "15:24:31 发现实例有 1 个阻塞回收的事务：会话 7 的事务已持续 189 秒。"),
        ("阻塞回收的事务数为 1（阈值 0，存在即命中），挡着回收的是会话 7。", "阻塞回收的事务数为 1，挡着回收的是会话 7。"),
        ("阻塞回收的事务 1 个，阈值 0 即命中，会话 7 已持续 176 秒。", "阻塞回收的事务 1 个，会话 7 已持续 176 秒。"),
        ("此刻 = 1（发现 VACUUM_XMIN_BLOCKED，阈值 0（存在即命中）；会话 7 的事务已持续 189 秒）。",
         "此刻 = 1（会话 7 的事务已持续 189 秒）。"),
        ("会话 7 已触发 `VACUUM_XMIN_BLOCKED`。", "会话 7 已触发有更老的事务挡着回收。"),
    ], dropped=("0",))
    # 别的行内代码(带别的字、词表外的码)照旧不动;没写「存在即命中」的阈值 0 是读数,不动
    _kept(tmp_path, ["报告里的 `命中 R4` 是原文；参数 `AUTOVACUUM_MAX` 不变；`VACUUM_XMIN_BLOCKED = 1` 是原样输出。",
                     "阈值 0 的告警没有触发；阈值 0.5 时命中。"])


# ---------------------------------------------------------------- 英文维度名

def test_dimension_names_next_to_chinese_become_short_labels(tmp_path):
    _pairs(tmp_path, [
        ("随后 Overview 概况（10:38:38）读到连接 429/1000。", "随后概览（10:38:38）读到连接 429/1000。"),
        ("10:44:08 体检 Overview 也显示连接 429/1000。", "10:44:08 体检概览也显示连接 429/1000。"),
        ("Connections by App 显示 app-a 171 条；Idle-in-Transaction by Statement 概况里有两条语句。",
         "按应用的连接显示 app-a 171 条；事务中空闲（按语句）概况里有两条语句。"),
        ("本次 Dead Tuples 检查发现阻塞；Window Top SQL 里第一条耗时最长。",
         "本次死元组检查发现阻塞；时段 Top SQL 里第一条耗时最长。"),
        ("主机 Host CPU 使用率 80%，WAL / Write Sources 里写入最多的是 t_a。",
         "主机 CPU 使用率 80%，WAL 写入来源里写入最多的是 t_a。"),
        ("其中 active 42、idle 367、IIT 91，最老事务 11288s。", "其中活跃 42、空闲 367、事务中空闲 91，最老事务 11288s。"),
    ])
    _kept(tmp_path, ["The Overview section lists Connections by App.", "状态 active 的会话 12 个，idle 30 个，max_connections 1000。"])


# ---------------------------------------------------------------- 与技能源码核对

_DUMP = r"""
const m = await import(process.argv[2])
console.log(JSON.stringify({rules: Object.fromEntries(m.VACUUM_RULES), dims: Object.fromEntries(m.DIMENSIONS),
                            vacuumDim: m.VACUUM_DIMENSION}))
"""


def _constants(path):
    """模块顶层的字符串常量与 DIM_LABELS 字典(键是常量名)。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names, labels = {}, {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target, value = node.targets[0].id, node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                names[target] = value.value
            if target == "DIM_LABELS" and isinstance(value, ast.Dict):
                labels = {k.id: v.value for k, v in zip(value.keys, value.values)}
    return names, labels


def test_rule_names_codes_and_threshold_match_the_vacuum_skill(tmp_path):
    got = _node(tmp_path, _DUMP, None, _CODES)
    skill = _SKILLS / "gaussdb-vacuum"
    rules = (skill / "scripts" / "rules.py").read_text(encoding="utf-8")
    doc = (skill / "SKILL.md").read_text(encoding="utf-8")
    for rid, rule in got["rules"].items():
        assert '"%s": "%s"' % (rid, rule["code"]) in rules, rid
        assert '"%s": "%s"' % (rid, rule["name"]) in rules, rid      # 报告里写的规则名(RULE_NAMES)
        assert "**%s %s" % (rid, rule["name"]) in doc, rid
        assert rule.get("by", "") in rule["name"], rid
    assert 'threshold="0（存在即命中）"' in rules
    assert 'DIMENSION = "%s"' % got["vacuumDim"] in rules
    assert 'DIM = "%s"' % got["vacuumDim"] in (skill / "scripts" / "vacuum.py").read_text(encoding="utf-8")


def test_dimension_labels_match_the_health_skill(tmp_path):
    got = _node(tmp_path, _DUMP, None, _CODES)
    names, labels = _constants(_SKILLS / "gaussdb-health" / "scripts" / "model.py")
    want = {names[key]: label for key, label in labels.items()}
    dims = dict(got["dims"])
    # 写作素材那一层(agent/common/evidence/dim_names.py)是同一张表
    material = ast.parse((_SKILLS.parent / "common" / "evidence" / "dim_names.py").read_text(encoding="utf-8"))
    labels = next(ast.literal_eval(n.value) for n in material.body
                  if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "LABELS")
    assert labels == dims
    assert dims.pop(got["vacuumDim"]) and dims == want
    collectors = (_SKILLS / "gaussdb-health" / "scripts" / "collectors.py").read_text(encoding="utf-8")
    assert "active {active}、idle {idle}、IIT {iit}" in collectors
