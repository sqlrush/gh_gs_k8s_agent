"""render 输出逼近 30720 字节上限时,按实际渲染结果让等待方逐条说明让位(v1.7.7)。

WP1 给首诊人工后备「P0 止血没奏效时的下一步」补了回退之后,160 个等待方的 render 输出实测 30329 字节,离上限只剩约
390 字节;而等待方让位只按补齐五要素的字节(renderer._given_room)算,人工后备的回退、写满的数据解读这些不在里面,
各段再写满一点就超上限(数据解读、机制补充各写满一段时实测 33099 字节)。现在按渲染出来的整份输出判断:超上限就让
等待方逐条说明让位,还超就按剩下的再让;上限不放宽,回退与五要素这些素材段不截。按 SKILL.md 的原样写法(render 带
--session)跑。

(v1.7.7 第 15 轮 R4 复测)DISPOSAL_RULE 加「改库、改应用的防再发也写回退和复验」(常驻写作要求靠收紧原句让位,
三条合计仍 ≤ 1599 字节),上限 30720 不变,四组实测(改前 → 改后,剩余):160 个未写满 29385 → 29479(剩 1241)、
160 个写满 29305 → 29399(剩 1321)、400 个写满 29311 → 29405(剩 1315)、999 个写满 29072 → 29166(剩 1554)。
DIRECTION_RULE 按类别写齐五要素后从 452 字节涨到 938 字节(带结束会话半句 1058),只在只写处置方向时出现,
已按 _given_room 计入让位字节;这条阻塞链按潜在根因、不带处置提交时不出方向规则,999 个写满实测 29667(剩 1053)。"""
import io
import json

import pytest

from common.evidence.action_defaults import ROLLBACK
from common.triage import waiter_digest
from test_waiter_digest_units import QUESTION, _diagnose, _receipt_sections, _size

SESSION = "sn2uzwkrv64p"
# 写满数据解读与机制补充(不带数字,不改证据门的判断)
NOTE = ("等待方都排在加字段的结构变更后面，结构变更又在等报表会话的读锁；报表会话空闲但事务没有结束，"
        "这才是整条链的源头。") * 8
PRODUCTION_KEYS = ("审批=", "风险说明=", "回退=", "复查要点=", "实施方式=")


def _render(tmp_path, monkeypatch, capsys, n, judgment_extra):
    cli = _diagnose(tmp_path, monkeypatch, n)
    monkeypatch.setattr(cli.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(cli.ep_store, "instance_key_for", lambda _conn: "inst")
    monkeypatch.setenv("GSDB_RENDER_CALL", "c1")
    assert cli.main(["triage", "--session", SESSION, "--query", QUESTION, "--format", "json"]) == 0
    raw = capsys.readouterr().out
    out = json.loads("\n".join(line for line in raw.split("\n") if not line.startswith("GSDB_TRIAGE_CLOCK ")))
    judgment = {**out["judgment_template"], **judgment_extra}
    for extra in ([], ["--peer-reviewed"]):       # 同行复核清单退回(退出码 3)时按 SKILL.md 带 --peer-reviewed 重交
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
        code = cli.main(["render", "--session", SESSION, "--ledger", out["ledger_file"], "--judgment", "-", *extra])
        rendered = capsys.readouterr().out
        if code == 0:
            return rendered
    raise AssertionError(rendered[-1500:])


def _blocks(facts):
    """写作素材「建议要素」里逐条处置的块。"""
    part = facts.split("### 建议要素", 1)[1].split("\n### ", 1)[0]
    return [block for block in part.split("\n- ")[1:] if block.strip()]


@pytest.mark.parametrize("n,filled", [(160, False), (160, True), (400, True), (999, True)])
def test_near_the_limit_the_waiter_listing_gives_way_and_nothing_else_is_cut(tmp_path, monkeypatch, capsys, n, filled):
    extra = {"data_interpretation": NOTE, "mechanism_notes": NOTE} if filled else {}
    rendered = _render(tmp_path, monkeypatch, capsys, n, extra)
    assert "证据门校验通过" in rendered
    assert _size(rendered) <= waiter_digest.STDOUT_BUDGET_BYTES and rendered.count("\n") < 2000
    receipt_line = next(line for line in rendered.splitlines() if line.startswith("GSDB_RENDER_WRITING "))
    body = "\n".join(line for line in rendered.split("\n") if line != receipt_line)
    sections = _receipt_sections(body, json.loads(receipt_line[len("GSDB_RENDER_WRITING "):]))
    facts, rules = sections[0], sections[1]
    # 总数照实写,等待方只是少列几条
    assert "挡住 %d 个等待会话" % (n + 1) in facts and "这条阻塞链共 %d 个等待方" % (n + 1) in rules
    # 回退与五要素一条不少:应用侧处置五要素齐全,人工后备带结束会话撤不回来的那句
    blocks = _blocks(facts)
    changes = [b for b in blocks if "处置类别=应用侧处理" in b]
    assert len(changes) >= 2 and all(key in b for b in changes for key in PRODUCTION_KEYS)
    fallback, = [b for b in blocks if b.startswith("P0 止血没奏效时的下一步")]
    assert "  回退=" + ROLLBACK["结束会话"] in fallback.splitlines()
    if filled:                                     # 写满的数据解读、机制补充原样留在素材的留查段里,不截
        assert body.count(json.dumps(NOTE, ensure_ascii=False)) == 2
