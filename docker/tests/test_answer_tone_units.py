"""回答出口的口吻清理(v1.7.2,docker/opencode-plugins/answer-tone.js):交给用户的正文去掉写作时漏进去的内部痕迹。

  · 台账编号:行首「E27：」、括号里的编号列表、以编号开头 / 收尾的括注段、正文里点名的编号(作主语时换成「读数」);
  · 台账字段:证据行尾「（实测值=…，采集时间（数据库时间）=…，对象=…）」同一行写过的值去掉、其余改成短语,
    行首「对象=」「影响=」、「（整行：」、「此刻（检查于 T）」改成自然说法;
  · 内部流程词(写作素材、判断提交、证据门、四项确证条件、缩进子项、取证时间已到、审批状态、条件后备)、
    写给写作者的括注与读数口径提示、词表里夹在中文中的英文名词;素材里写给写作者的句子与素材源码的逐字核对、
    六个素材源文件的全量归类见 test_answer_tone_notes_units.py,内网地址的后几项(版本号、前导零、登录段、HTML 注释、
    巡检换上的正文)见 test_answer_address_units.py;
  · 规则编号「命中 R4」换成规则名,检查码在点名处换成规则名或去掉;别的写法的规则编号、反引号里的检查码、检查门槛、
    英文维度名与技能源码的核对见 test_answer_codes_units.py;
  · 「首诊」「素材仅列其中」「先交代核对的是哪个实例和环境：」换成给用户的说法,一字不差重复的环境句只留第一句;
  · 内网地址(10. / 172.16–31. / 192.168.)掩成「x.x.x.N」(只留最后一段);只有用户原话里的、本会话登录过的实例不掩,
    申请区块与代码块里的照掩并在块前补提示,版本号与巡检状态行不动;
  · 口吻清理不动:申请区块、代码块、行内代码、HTML 注释、网址、正常的「=」与「对象」、不是台账编号的 E 写法、用户原话里的同名编号;
  · 每个用例都核对清理前后事实数字集合一致(编号本身除外),从不触发「对不上就原样交付」;
  · tool-scope.js 在 experimental.text.complete 里接上(白名单出口之后),子代理、压缩摘要不动,巡检会话做保守版清理(引用编号照留,见 test_answer_tone_inspect_v178_units.py),清理出错原样交付。
"""
import itertools
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(cases.map(c => {
  const r = cleanAnswer(c.text, {keep: new Set(c.keep || [])})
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


def _clean(tmp_path, texts, keep=()):
    """逐条清理;每条都核对事实数字集合不变、没有走到「原样交付」。"""
    out = _node(tmp_path, _CLEAN, [{"text": t, "keep": list(keep)} for t in texts], _TONE)
    for case in out:
        assert case["before"] == case["after"], case
        assert not case["reverted"], case
    return out


def _pairs(tmp_path, pairs, keep=()):
    got = [c["text"] for c in _clean(tmp_path, [a for a, _ in pairs], keep)]
    assert got == [b for _, b in pairs]


# ---------------------------------------------------------------- 台账编号

def test_ledger_ids_at_line_start_go_and_the_scope_label_reads_naturally(tmp_path):
    _pairs(tmp_path, [
        ("   - E27：此刻（检查于 2026-12-01 10:00:00），条目 #12：dbname=sales 的 hit_cnt = 7"
         "（整行：hit_cnt=7，miss_cnt=2，dbname=sales）（实测值=7，采集时间（数据库时间）=2026-12-01 10:00:00，对象=dbname=sales）",
         "   - 2026-12-01 10:00:00 检查时，条目 #12：dbname=sales 的 hit_cnt = 7（同一行读数：hit_cnt=7，miss_cnt=2，dbname=sales）"),
        ("E20：此刻 app-b 的连接数为 50 条。", "此刻 app-b 的连接数为 50 条。"),
        ("1. **E3**：会话采样里活跃会话 4 个。", "1. 会话采样里活跃会话 4 个。"),
        ("- E35：此刻（检查时刻未给出），会话 77 的事务挡着回收。", "- 此刻，会话 77 的事务挡着回收。"),
        ("- [E26] 总览：命中率 96.8%。", "- 总览：命中率 96.8%。"),
    ])


def test_id_lists_in_brackets_are_removed_and_the_sentence_still_reads(tmp_path):
    _pairs(tmp_path, [
        ("最长事务 95 秒（E13、E14）。回放落后 12K（E17），并未停住。", "最长事务 95 秒。回放落后 12K，并未停住。"),
        ("参数 x_timeout=3000ms（E21）。", "参数 x_timeout=3000ms。"),
        ("（max_a=10，默认值，E23；min_b=0，E24）", "（max_a=10，默认值；min_b=0）"),
        ("计数为 41（E8–E12，白名单条目 #61 实测）。", "计数为 41（白名单条目 #61 实测）。"),
        ("挡住回收（E7，实例阻塞数 1），同步正常（E32，同步 100%）。", "挡住回收（实例阻塞数 1），同步正常（同步 100%）。"),
        ("使用率 30.5%（见 E8）；均值 2.1 ms（E9-E11）。", "使用率 30.5%；均值 2.1 ms。"),
    ])


def test_ids_named_in_running_text(tmp_path):
    _pairs(tmp_path, [
        ("该事务已持续 182 秒；E151 显示最老事务 220s。", "该事务已持续 182 秒；读数显示最老事务 220s。"),
        ("- E12 显示 sales 的 `max_conn = 300`，E17 实测当前连接 `conns = 300`。",
         "- 读数显示 sales 的 `max_conn = 300`，实测当前连接 `conns = 300`。"),
        ("按 E6 实测连接共 305 个；另请注意，E6 是 14:24:56 这一时刻的构成。",
         "按实测连接共 305 个；另请注意，读数是 14:24:56 这一时刻的构成。"),
        ("（会话检查 E34，阈值 0）", "（会话检查，阈值 0）"),
        ("共 39 次（白名单条目 #67 实测 E25、E24）。", "共 39 次（白名单条目 #67 实测）。"),
        ("E7（白名单条目 #527 实测）显示上限 300。", "白名单条目 #527 实测显示上限 300。"),
        ("上限为 300 E7（白名单条目 #527 实测）。", "上限为 300（白名单条目 #527 实测）。"),
        # 行首 / 列表标记之后的编号去掉后,标记与缩进照旧;加粗的编号连同加粗符号一起去掉
        ("- E12 命中 3 次\n1. E13 命中 4 次\n   E14 命中 5 次", "- 命中 3 次\n1. 命中 4 次\n   命中 5 次"),
        ("前面 **E12** 显示 3 次。", "前面显示 3 次。"),
        # 斜杠连写的编号、分句开头带括注 / 冒号的编号、「编号 的」「编号 里」
        ("活跃会话 1 个（E1/E3，15:31:04）。", "活跃会话 1 个（15:31:04）。"),
        ("- E29/E27（2026-12-01 10:43:33）：计数 412。\n- E8（同一采样）：`SELECT 1` 之后空闲 12 个。",
         "- 2026-12-01 10:43:33：计数 412。\n- 同一采样：`SELECT 1` 之后空闲 12 个。"),
        ("实例级没满：E8/E9（10:43:05）此刻总连接 429/1000。", "实例级没满：10:43:05 此刻总连接 429/1000。"),
        ("按应用看，E6/E10：全部连接 420 条。", "按应用看，全部连接 420 条。"),
        ("改完后再看 E9 里 app-d 的数量；对照 E7/E8 的实际地址，与 E36 的 conflicts 对得上。",
         "改完后再看读数里 app-d 的数量；对照实际地址，与 conflicts 对得上。"),
        # 表格:整格只有编号的不动(去掉会错列),格里句子末尾的编号照常去掉
        ("| 编号 | 读数 |\n| --- | --- |\n| E12 | 命中率 96%（E12） |\n| 说明 | E13 显示 3 次 |",
         "| 编号 | 读数 |\n| --- | --- |\n| E12 | 命中率 96% |\n| 说明 | 读数显示 3 次 |"),
    ])


def test_more_ledger_id_shapes(tmp_path):
    _pairs(tmp_path, [
        # 范围写法带时间与条目号、半角括号里的顿号列表
        ("三项计数都是 0（E40–E44，2026-12-01 09:00:12，白名单条目 #75 实测）。",
         "三项计数都是 0（2026-12-01 09:00:12，白名单条目 #75 实测）。"),
        ("参数都没改过（E50–E52，条目 #81）。连接 8 条(E1、E5)。", "参数都没改过（条目 #81）。连接 8 条。"),
        # 分句开头的「编号 实测」「编号 显示」与带说明的编号:条目号原样保留,「，实测」并进前文
        ("   - E9 实测（2026-12-01 09:01:00）：app-e 共 70 条连接。\n   - E10、E117 实测：最长一条停了 30 秒。",
         "   - 实测（2026-12-01 09:01:00）：app-e 共 70 条连接。\n   - 实测：最长一条停了 30 秒。"),
        ("再看 E212/E214 的 n 是否增长；E212 显示 6 个。", "再看 n 是否增长；读数显示 6 个。"),
        ("- E31（白名单条目 #44，实测）：上限 80。\n- E36（白名单条目 #9004 实测）：计数 15。\n- E8（实例概览，实测）：连接 51/600。"
         "\n- E11（#77 实测）：失败 9 次。",
         "- 白名单条目 #44 实测：上限 80。\n- 白名单条目 #9004 实测：计数 15。\n- 实例概览实测：连接 51/600。\n- #77 实测：失败 9 次。"),
    ])


# ---------------------------------------------------------------- 规则编号与检查码

def test_rule_ids_become_rule_names_and_explained_ones_keep_the_explanation(tmp_path):
    _pairs(tmp_path, [
        ("**卡住的原因（命中 R4）**\n\n表 a 也被挡住，命中 R3、R4，worker 已跑 60 秒。",
         "**卡住的原因（有更老的事务挡着回收）**\n\n表 a 也被挡住，命中「死元组比例高」和「有更老的事务挡着回收」，worker 已跑 60 秒。"),
        ("两张表都命中了 R3（死元组偏多）和 R4（回收被挡）。仍命中 R4（回收被挡）。",
         "两张表都命中了「死元组偏多」和「回收被挡」。仍命中「回收被挡」。"),
        ("表 b 同样命中 R1 规则。", "表 b 同样命中「autovacuum 没追上」规则。"),
    ])


def test_check_codes_are_named_or_dropped_where_cited(tmp_path):
    _pairs(tmp_path, [
        ("事务已持续 40 秒（E7，发现 VACUUM_XMIN_BLOCKED）。", "事务已持续 40 秒。"),
        ("挡住回收（VACUUM_XMIN_BLOCKED，两处都报同一个会话）。", "挡住回收（两处都报同一个会话）。"),
        ("已持续 65 秒，提示 VACUUM_XMIN_BLOCKED；启动于 09:13。", "已持续 65 秒，提示有更老的事务挡着回收；启动于 09:13。"),
        ("E7 命中 VACUUM_DEAD_RATIO，比例 31%。", "命中「死元组比例高」，比例 31%。"),
        # 词表外的检查码:只在「发现 / 命中」点名时去掉
        ("（会话检查，命中 LOCK_ROOT_IDLE_XACT，阈值 0）（发现 WAL_RATE_HIGH）", "（会话检查，阈值 0）"),
    ])
    # 反引号里的(代码、参数名、原名)不动;只放了一个词表检查码的除外(见 test_answer_codes_units.py)
    kept = "报告里的 `命中 R4` 是原文；参数 `AUTOVACUUM_MAX` 不变。"
    assert _clean(tmp_path, [kept])[0]["text"] == kept


# ---------------------------------------------------------------- 内网地址

_ADDR = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers} = await import(process.argv[2])
const cases = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(cases.map(c => {
  const r = cleanAnswer(c.text, {keepAddresses: new Set(c.keep || [])})
  return {text: r.text, changed: r.changed, reverted: Boolean(r.reverted)}
})))
"""


def _addresses(tmp_path, texts, keep=()):
    return _node(tmp_path, _ADDR, [{"text": t, "keep": list(keep)} for t in texts], _TONE)


def test_private_addresses_are_masked_down_to_the_last_octet(tmp_path):
    got = _addresses(tmp_path, [
        "账号从 `app-q@10.31.16.99` 失败 37 次，从 `app-q@10.31.16.12`、`.14` 都成功；请核对 10.31.16.99 这台。",
        "已登录 db-main（10.0.0.9 / sales）；客户端地址为 192.168.3.7（E2），ops 从 10.20.9.12 改过口令。",
    ], keep=("10.0.0.9",))
    assert [c["text"] for c in got] == [
        "账号从 `app-q@x.x.x.99` 失败 37 次，从 `app-q@x.x.x.12`、`.14` 都成功；请核对 x.x.x.99 这台。",
        "已登录 db-main（10.0.0.9 / sales）；客户端地址为 x.x.x.7，ops 从 x.x.x.12 改过口令。",
    ]
    assert got[0]["changed"] == ["内网地址"] and got[1]["changed"] == ["内网地址", "台账编号"]
    assert not any(c["reverted"] for c in got)
    masked = "".join(c["text"] for c in got).replace("10.0.0.9", "")   # 本会话登录过的实例照留
    assert "10." not in masked and "192.168." not in masked and "*" not in masked


NOTE = "（下面这段里的内网地址已隐去，写成 x.x.x.N 的地方请按实际地址填写。）"
BLOCK = ("### 建议加入白名单的 SQL（申请编号 P-20261217-abc123）\n\n**为什么需要**\n"
         "- 现在缺什么：来自 {addr} 的会话一直失败，取不到它的等待事件\n\n**SQL**（只读；`{{{{ }}}}` 为参数）\n"
         "```sql\nSELECT 1\n```\n- 执行库：postgres；预检：未预检\n")


def test_review_cases_are_masked(tmp_path):
    """独立审查实测漏掩的七句:按措辞放行实例、172.16/12、申请区块与代码块、版本号误伤。"""
    pairs = [
        ("会话来自 10.31.16.99 的 order_svc，占用 30 个连接", "会话来自 x.x.x.99 的 order_svc，占用 30 个连接"),
        ("客户端 10.31.16.99 的 app_user（pid 4242）", "客户端 x.x.x.99 的 app_user（pid 4242）"),
        ("来源地址 10.1.2.3，coredb 库的连接", "来源地址 x.x.x.3，coredb 库的连接"),
        ("应用服务器 172.17.0.5 上的连接池满了", "应用服务器 x.x.x.5 上的连接池满了"),
        ("备库 10.0.0.10 落后 5 GB，主库 10.0.0.9 正常，数据库 10.0.0.11 只读。",
         "备库 x.x.x.10 落后 5 GB，主库 x.x.x.9 正常，数据库 x.x.x.11 只读。"),
        ("结论。\n\n" + BLOCK.format(addr="10.31.16.99"),
         "结论。\n\n" + NOTE + "\n\n" + BLOCK.format(addr="x.x.x.99")),
        ("改 pg_hba：\n\n```\nhost all app 10.1.2.0/24 sha256\n```\n\n再 reload。",
         "改 pg_hba：\n\n" + NOTE + "\n\n```\nhost all app x.x.x.0/24 sha256\n```\n\n再 reload。"),
        ("版本 10.1.0.100 修了这个问题。", "版本 10.1.0.100 修了这个问题。"),
    ]
    got = _addresses(tmp_path, [a for a, _ in pairs])
    assert [c["text"] for c in got] == [b for _, b in pairs]
    assert not any(c["reverted"] for c in got)


def test_only_known_addresses_and_versions_are_kept(tmp_path):
    texts = [
        "您给的库 10.8.8.8 连不上，另一个来源 10.8.8.9 正常；主库 10.0.0.9（GaussDB 505.2）在线。",
        "```\nhost 10.1.1.1\n```\n详见 http://10.1.1.2/x，又见 10.1.1.3，`app@192.168.3.7` 与 `app@10.0.0.9`。",
        "结论。\n\n" + BLOCK.format(addr="10.0.0.9"),
        "内核版本：10.2.0.5，升级到 10.3.1.2 版；比例 10.5%，10.3.4.5.6 不是地址，172.15.0.1 与 172.32.0.1 不在私有网段。",
        "<!-- inspect-status {\"folder\": \"巡检/10.31.16.99\"} -->",
    ]
    got = [c["text"] for c in _addresses(tmp_path, texts, keep=("10.8.8.8", "10.0.0.9"))]
    assert got == [
        "您给的库 10.8.8.8 连不上，另一个来源 x.x.x.9 正常；主库 10.0.0.9（GaussDB 505.2）在线。",
        NOTE + "\n\n```\nhost x.x.x.1\n```\n详见 http://x.x.x.2/x，又见 x.x.x.3，`app@x.x.x.7` 与 `app@10.0.0.9`。",
        texts[2],
        texts[3],
        texts[4],
    ], "用户给的、本会话登录过的实例照留(块里也不加提示);版本号、非私有网段、HTML 注释不动"


_LOGIN = r"""
import fs from "node:fs"
const {AnswerTone} = await import(process.argv[2])
const c = JSON.parse(fs.readFileSync(0, "utf8"))
const tone = new AnswerTone(() => {})
const ask = (sessionID, text) =>
  tone.user({sessionID, agent: "build"}, {message: {role: "user", agent: "build"}, parts: [{type: "text", text}]})
const run = (sessionID, callID, command, output, tool = "bash") => {
  tone.toolStarted({tool, sessionID, callID}, {command})
  tone.toolFinished({tool, sessionID, callID}, {output})
}
tone.event({type: "session.created", properties: {info: {id: "child", parentID: "main"}}})
ask("main", "主库 db-primary 上的会话为什么连不上？")
ask("main", "补充：应用在 10.31.5.6 这台上")
run("main", "c1", "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --list", c.list)
run("main", "c2", "python3 /data/config/opencode/skills/gaussdb-health/scripts/health.py --session h1", c.api)
const before = tone.text({sessionID: "main", messageID: "a1"}, c.answer)
run("main", "c3", "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias db-primary", c.api)
run("child", "c4", "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --status --session h2", c.status)
run("other", "c5", "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --app a --conn b", c.gsql)
console.log(JSON.stringify({before, after: tone.text({sessionID: "main", messageID: "a2"}, c.answer),
  other: tone.text({sessionID: "other", messageID: "a3"}, c.answer)}))
"""
LOGIN_API = ("# 已登录\n\n**会话句柄：`h1`**（10.0.0.9 / sales）\n\n本对话的数据库命令带 `--session h1`。\n\n"
             "| 项 | 值 |\n|---|---|\n| 模式 | api（GRMP 中间件） |\n| 实例 IP（dataIp） | 10.0.0.9 |\n\n"
             "- **接入应用连接**（登录时快照）：app-a@10.31.16.99 共 3 条\n")
LOGIN_GSQL = "# 已登录\n\n| 项 | 值 |\n|---|---|\n| 模式 | gsql（直连） |\n| 目标 | 172.20.1.5:5432/postgres |\n"
LOGIN_STATUS = ("| 句柄 | 应用 | 目标 | 数据库 | 最后使用 |\n|---|---|---|---|---|\n| h2 | api | 10.0.0.11 | postgres | 12-17 08:00 |\n\n"
                "| 项 | 值 |\n|---|---|\n| 备注 | 10.9.9.9 |\n")
LOGIN_LIST = "模式：api（GRMP 中间件）\n\n| 别名 | 实例 IP |\n|---|---|\n| db-standby1 | 10.0.0.10 |\n"
LOGIN_ANSWER = ("主库 10.0.0.9 上，来自 app-a@10.31.16.99 的会话被拒；备库 10.0.0.10 正常，10.0.0.11 只读；"
                "172.20.1.5 是直连目标；应用机 10.31.5.6；10.9.9.9 不明。")


def test_instance_addresses_are_kept_only_when_this_session_logged_into_them(tmp_path):
    got = _node(tmp_path, _LOGIN, {"api": LOGIN_API, "gsql": LOGIN_GSQL, "status": LOGIN_STATUS, "list": LOGIN_LIST,
                                   "answer": LOGIN_ANSWER}, _TONE)
    assert got["before"] == ("主库 x.x.x.9 上，来自 app-a@x.x.x.99 的会话被拒；备库 x.x.x.10 正常，x.x.x.11 只读；"
                             "x.x.x.5 是直连目标；应用机 10.31.5.6；x.x.x.9 不明。"), \
        "登录前、可选实例清单、别的技能输出都不算;用户补充的地址照留"
    assert got["after"] == ("主库 10.0.0.9 上，来自 app-a@x.x.x.99 的会话被拒；备库 x.x.x.10 正常，10.0.0.11 只读；"
                            "x.x.x.5 是直连目标；应用机 10.31.5.6；x.x.x.9 不明。"), \
        "登录过的实例(含子代理里 --status 查到的)照留;登录输出里按应用汇总的来源、别的表格里的地址不算"
    assert got["other"] == ("主库 x.x.x.9 上，来自 app-a@x.x.x.99 的会话被拒；备库 x.x.x.10 正常，x.x.x.11 只读；"
                            "172.20.1.5 是直连目标；应用机 x.x.x.6；x.x.x.9 不明。"), "各会话各算各的"


def test_login_output_shapes_match_the_login_skill():
    """answer-address.js 认的几处写法与 login.py 逐字一致:改了 login.py 的输出要同步这里。"""
    login = (_PLUGINS.parents[1] / "agent/skills/gaussdb-login/scripts/login.py").read_text(encoding="utf-8")
    address = (_PLUGINS / "answer-address.js").read_text(encoding="utf-8")
    assert 'out = "# 已登录\\n\\n"' in login and "/^# 已登录[ \\t]*$/gmu" in address
    assert '"**会话句柄：`%s`**（%s / %s）\\n\\n"' in login and "会话句柄：`[^`\\n]+`\\*\\*（" in address
    assert login.count('render.table(\n        ["项", "值"],') == 2 and "项[ \\t]*\\|[ \\t]*值" in address
    assert '["实例 IP（dataIp）", conn.data_ip]' in login and '["目标", "%s:%s/%s"' in login
    assert "(?:实例 IP（dataIp）|目标)" in address
    status = '["句柄", "应用", "目标", "数据库", "最后使用"]'
    assert "render.table(" + status in login and status in address and "STATUS_TARGET = 3" in address
    skill = (_PLUGINS.parents[1] / "agent/skills/gaussdb-login/SKILL.md").read_text(encoding="utf-8")
    assert "python3 {baseDir}/scripts/login.py" in skill, "技能里的登录命令写法变了:同步 answer-address.js 的 isLoginCommand"


# ---------------------------------------------------------------- 台账字段

def test_ledger_fields_drop_values_said_on_the_line_and_rephrase_the_rest(tmp_path):
    _pairs(tmp_path, [
        ("导致语句被取消（对象=app-b），这是 app-b 的长报表。", "导致语句被取消，这是 app-b 的长报表。"),
        ("导致语句被取消（对象=app-b）", "导致语句被取消（涉及 app-b）"),
        ("命中率 99.1%（实测值=99.1%，采集时间=2026-12-01 10:00）", "命中率 99.1%（2026-12-01 10:00 采集）"),
        ("命中率偏低（实测值=42，基线=90，贡献占比=35%，采集时间（数据库时间）=2026-12-01 10:00:00，对象=实例）",
         "命中率偏低（实测 42，基线 90，贡献占比 35%，数据库时间 2026-12-01 10:00:00 采集，涉及实例）"),
        ("概况：连接 10/1000、最老事务 222s（实测值=连接 10/1000、最老事务 222s，对象=实例）",
         "概况：连接 10/1000、最老事务 222s（涉及实例）"),
        ("   对象=sales 库 app-c 会话 12（用户 u1）。", "   涉及 sales 库 app-c 会话 12（用户 u1）。"),
        ("影响=夜间批量延后 20 分钟", "影响：夜间批量延后 20 分钟"),
        # 两处字段括注写了同一个值:只靠彼此互证不算「写过」,不能两处都去掉
        ("读数（实测值=5）后又（实测值=5）", "读数（实测 5）后又（实测 5）"),
        # 值里本身带逗号:不以字段名开头的段算上一个值的延续
        ("（实测值=a 段 3 条，b 段 4 条，对象=实例）", "（实测 a 段 3 条，b 段 4 条，涉及实例）"),
    ])


# ---------------------------------------------------------------- 流程词、写给写作者的话、英文

def test_internal_workflow_words_are_replaced(tmp_path):
    _pairs(tmp_path, [
        ("取证时间已到，现有证据还不足以确证根因。", "现有证据还不足以确证根因。"),
        ("本轮取证时间已到，正在收尾，不再调用工具。结论如下。", "结论如下。"),
        ("本轮采证已结束。请根据本次诊断回包直接向用户作答。结论如下。", "结论如下。"),
        ("健康检查（未过证据门）发现最老事务 166s。", "健康检查（未经核实）发现最老事务 166s。"),
        ("这条来自环境画像，未经证据门核对，不作为根因结论。", "这条来自环境画像，未经核实，不作为根因结论。"),
        ("时间对得上（证据门已核对）。", "时间对得上（已核实）。"),
        ("结论已通过证据门；经证据门核对的事实如下。", "结论已核实；经核实的事实如下。"),
        ("已包含在首诊和判断提交中单独处理；本次给出的写作素材只覆盖一项，本次素材只做了 A。",
         "已包含在初步排查和诊断结论中单独处理；本次给出的排查结果只覆盖一项，本次排查只做了 A。"),
        ("两个实例各自提交判断后再写结论。", "两个实例各自给出诊断结论后再写结论。"),
        ("判断提交前已经过证据门核对。", "给出诊断结论前已核实。"),
        # 确证四条件的内部名目
        ("还要把两个计数对上，补齐存在性、时间吻合、量级贡献和因果闭环四项确证条件。",
         "还要把两个计数对上，补齐确证根因所需的证据。"),
        ("确证所需的四项条件（存在性、时间吻合、量级贡献、因果闭环）目前都没有实测记录。", "确证所需的证据目前都没有实测记录。"),
        ("缩进子项：还缺锁冲突的增量。素材中这条语句的原文没给出，在素材里也没对齐。",
         "还缺锁冲突的增量。本次排查中这条语句的原文没给出，在本次排查里也没对齐。"),
        # 处置字段:审批状态改成句子,「需人工执行」原样保留;条件后备改成备选做法
        ("需人工执行，审批状态为需要且待审批。应用侧处理、需人工执行；这一操作需要且待审批。（审批需要且待审批）",
         "需人工执行，执行前要经审批。应用侧处理、需人工执行；这一操作执行前要经审批。（执行前要经审批）"),
        ("审批状态为需要且已取得；另一步审批状态=不需要；第三步（审批=执行前要经审批）。",
         "已取得这一步的审批；另一步不需要审批；第三步（执行前要经审批）。"),
        ("条件后备：联系不上负责人时由 DBA 结束会话。条件后备由 DBA 人工结束该会话，这属于条件后备。",
         "备选做法：联系不上负责人时由 DBA 结束会话。备选做法是由 DBA 人工结束该会话，这属于备选做法。"),
    ])


def test_first_round_words_material_notes_and_a_repeated_environment_sentence(tmp_path):
    _pairs(tmp_path, [
        ("这是窗口里直接筛出来的，不是按首诊快照区间推算的累计增量；同时首诊期间的快照区间是 09:02 到 11:02。",
         "这是窗口里直接筛出来的，不是按初步排查时的快照区间推算的累计增量；同时初步排查期间的快照区间是 09:02 到 11:02。"),
        ("本次首诊 Dead Tuples 检查发现阻塞；首诊检查没有覆盖备库。",
         "本次初步排查中的死元组检查发现阻塞；初步排查中的检查没有覆盖备库。"),
        ("结果共 8 行，素材仅列其中 5 行，这几行不可相加。素材里只列出了其中 3 行。",
         "结果共 8 行，只列出了其中 5 行，这几行不可相加。只列出了其中 3 行。"),
        ("**潜在根因**\n\n先交代核对的是哪个实例和环境：本次核对的是主库（a 库，GaussDB 5.0）。现象已停。",
         "**潜在根因**\n\n本次核对的是主库（a 库，GaussDB 5.0）。现象已停。"),
        # 一字不差的环境句只留第一句(整行只有它的连同空行去掉,「这次」开头的算同一句)
        ("本次核对的是该实例的 a 库（GaussDB 5.0，主库）。\n\n**结论**\n\n本次核对的是该实例的 a 库（GaussDB 5.0，主库）。"
         "连接已满。\n\n这次核对的是该实例的 a 库（GaussDB 5.0，主库）。\n\n**下一步**\n",
         "本次核对的是该实例的 a 库（GaussDB 5.0，主库）。\n\n**结论**\n\n连接已满。\n\n**下一步**\n"),
    ])
    # 措辞有一点不同的(多了实例名、后半句)都不动
    kept = ["本次核对的是该实例的 a 库（GaussDB 5.0，主库）。\n\n本次核对的是 db-x 的 a 库（GaussDB 5.0，主库），当前采样。",
            "本次核对的是该实例（GaussDB 5.0，主库）。连接 420 个。\n\n本次核对的是该实例（GaussDB 5.0，主库），连接 420 个。"]
    assert [c["text"] for c in _clean(tmp_path, kept)] == kept


def test_writer_notes_and_template_english(tmp_path):
    _pairs(tmp_path, [
        ("约 3.2 GB（含推断/估算值，正文引用该数值或结论时须写明「推断」或「估算」）", "约 3.2 GB（含推断/估算值）"),
        ("实测数据（请写入正文并讲清与基线/预期的对比及因果关系）：", "实测数据："),
        ("若确认是 possiblity 最高的那一项，先处理它。", "若确认是可能性最高的那一项，先处理它。"),
        ("按 possibility 排序。", "按可能性排序。"),
        # 素材「读数口径」一节写给写作者的话;累计计数的注记是事实,照留
        ("- 计数：10:00:00 为 3；10:05:00 为 5。各写各的时刻，不拼成一句，也不写成时段。",
         "- 计数：10:00:00 为 3；10:05:00 为 5。"),
        ("- 结果共 12 行，素材只列出其中 5 行；不要把列出的几行相加当合计，要总数就用结果里的合计或其他检查给出的总数。",
         "- 结果共 12 行，只列出了其中 5 行。"),
        ("- 本轮执行过的白名单条目只有：#5 概况。正文写「白名单条目 #编号 取到」只能用这几个编号，"
         "其余读数按出自哪项检查（体检、锁等待、参数核对等）写。", "- 本轮执行过的白名单条目只有：#5 概况。"),
        ("快照类 412 远多于其余各项（其余合计 3），据此写主要来源，并用这组对比排除其余方向。",
         "快照类 412 远多于其余各项（其余合计 3）。"),
        ("### 读数与出处的口径（引用时照这里写）\n计数 7（自 2026-12-01 08:00:00 统计重置以来的累计值，约 6.3 天，不是近几小时内的次数）",
         "### 读数说明\n计数 7（自 2026-12-01 08:00:00 统计重置以来的累计值，约 6.3 天，不是近几小时内的次数）"),
        ("- 计数 10:00:00 为 3、10:30:00 为 9；10:00:00 到 10:30:00 之间还在增加，引用时把前后两次读数都写出来。",
         "- 计数 10:00:00 为 3、10:30:00 为 9；10:00:00 到 10:30:00 之间还在增加。"),
        ("- 定时作业 job_a：只取到名字和运行时间，没有取到它执行的内容；正文不凭名字推断它做什么，也不认定它就是用户说的某个作业，"
         "要对上还差它的执行内容。", "- 定时作业 job_a：只取到名字和运行时间，没有取到它执行的内容；要对上还差它的执行内容。"),
        ("- 本轮没有取到任何知识库条目：正文不写规范库、运维手册、历史案例的编号或出处。", "- 本轮没有取到任何知识库条目。"),
        # 素材小标题里写给写作者的括注
        ("前面的处置没奏效时的升级做法（只说明升级路径，正文写成「若……，再由……」）：若联系不上，再由 DBA 处理。",
         "前面的处置没奏效时的升级做法：若联系不上，再由 DBA 处理。"),
        ("P0 止血没奏效时的下一步（紧跟止血写成「若……，再由……」；条件满足时才做，不是已批准的操作）",
         "P0 止血没奏效时的下一步（条件满足时才做，不是已批准的操作）"),
        ("要说成已确认还差的实测（用自己的话讲）：缺时段对得上的读数。还差什么才能确证（提交者）：锁明细。",
         "要确认还差这些实测：缺时段对得上的读数。还差什么才能确证：锁明细。"),
        ("### 本轮其他技能查到的关键事实（提交者转述，没有逐条核对）", "### 本轮其他技能查到的关键事实（没有逐条核对）"),
        ("### 本轮其他技能查到的关键事实（提交者转述）", "### 本轮其他技能查到的关键事实"),
    ])


# 与写作素材的措辞逐字一致(写给写作者的原话、事实注记、六个素材源文件的全量归类)见 test_answer_tone_notes_units.py


# ---------------------------------------------------------------- 不动的

def test_confirmed_wording_reads_as_confirm(tmp_path):
    """v1.7.3:「确证」是证据核对的内部说法,判断句与否定句里说成「确认」。"""
    _pairs(tmp_path, [
        ("根因确证是 order-svc 的事务没有提交。", "根因确认是 order-svc 的事务没有提交。"),
        ("从按语句归并的读数看，已确证是 UPDATE 那一类在新开。", "从按语句归并的读数看，已确认是 UPDATE 那一类在新开。"),
        ("主要来源确证为 80 个停在 UPDATE 之后的会话。", "主要来源确认为 80 个停在 UPDATE 之后的会话。"),
        ("应用侧的事务边界尚未确证；连接池是否回收也无法确证，未能确证的部分放进下一步。",
         "应用侧的事务边界尚未确认；连接池是否回收也无法确认，未能确认的部分放进下一步。"),
        ("- **已确证是**：库级上限 300 已用满。", "- **已确认是**：库级上限 300 已用满。"),
    ])


def test_confirm_words_outside_judgments_are_left_alone(tmp_path):
    texts = [
        "现有证据还不足以确证根因，还差锁等待的增量。",
        "要确证根因，还差故障时段的计数。",
        "补齐确证根因所需的证据后再定处置。",
        "这几条读数能互相印证，属于确证材料。",
        "代码里的 `status = '确证是'` 只是取值。",
    ]
    out = _clean(tmp_path, texts)
    assert [c["text"] for c in out] == texts


def test_object_column_pairs_read_as_plain_words(tmp_path):
    """v1.7.3:「对象 / 涉及」后面照抄的「列=值」写成中文说法(认得的列),认不得的去掉、值里带数字的留着。"""
    _pairs(tmp_path, [
        ("确认是快照冲突这颗计数的对象 datname=coredb 对应的库级恢复冲突。", "确认是快照冲突这颗计数的对象 coredb 库对应的库级恢复冲突。"),
        ("  对象=datname=coredb", "  涉及 coredb 库"),
        ("- 条目 #21：confl_snapshot = 412（实测值=412，对象=datname=coredb，datcollate=C）", "- 条目 #21：confl_snapshot = 412（涉及 coredb 库）"),
        ("（对象=datname=coredb，encoding=UTF8）", "（涉及 coredb 库、encoding=UTF8）"),
        ("锁等待的对象 usename=u1，application_name=app-a，持锁 3 秒。", "锁等待的对象 用户 u1、应用 app-a，持锁 3 秒。"),
    ])


def test_column_pairs_without_a_known_column_or_outside_objects_are_left_alone(tmp_path):
    texts = ["对象 a=1，b=x 不认识。", "过滤条件 WHERE datname=coredb 不动。", "`对象 datname=coredb` 在行内代码里。"]
    assert [c["text"] for c in _clean(tmp_path, texts)] == texts


def test_ordinary_text_is_left_alone(tmp_path):
    texts = [
        "把 lock_timeout = 0 改成 5s，work_mem=64MB 保持不变（work_mem=64MB）。",
        "对象是订单表 t_order（对象：订单表），影响面只在批量时段。",
        "应用侧需要判断提交还是回滚；事务提交判断逻辑在框架里。",
        "本轮尚未取得通过校验的诊断结果，暂时无法给出根因和处置。",          # (rc9 二轮)兜底答复不再用「素材」
        "主机型号 Xeon E5-2680，阈值 1.5E10，位置 47C/348EB6E0，做过 E2E 回归，十六进制 0xE1，目录 dir/E12 下。",
        "等待事件 wait io 偏多，possibly 与 IO 抖动有关；the possibility of drift.",
        "当前有 12 个活跃会话，主要在等锁。",
        # 指标名、表名样的大写词,没有「命中 / 发现」点名的 R 编号,业务里的「素材」「审批」
        "时间模型 CPU_TIME 增量 12 秒；这一行（SEQ_MAIN）一直被锁住；R2 机房的库；R4 与 R3 两张报表。",
        "媒体素材中的图片字段偏大，素材表里有 3 万行；审批流程需要两天，审批状态在应用里。",
    ]
    out = _clean(tmp_path, texts)
    assert [c["text"] for c in out] == texts
    assert all(c["changed"] == [] for c in out)


def test_ids_named_in_the_question_are_kept(tmp_path):
    _pairs(tmp_path, [("E3 机房的库连接数为 12（E5）。", "E3 机房的库连接数为 12。")], keep=("E3",))


PROTECTED = [
    "```sql\nSELECT E12, 1 FROM t WHERE x = 0 -- （E13）写作素材 对象=a\n```",
    "    ```\n    - E27：缩进的代码块（实测值=1）\n    ```",
    "`E12 显示` 与 `（对象=a）`",
    "<!-- inspect-status: E12 证据门 -->",
    "详见 https://example.test/case/E12?ref=E9",
    "### 建议加入白名单的 SQL（申请编号 P-20261217-abc123）\n\n**为什么需要**\n"
    "- 现在缺什么：只看到长查询持有旧事务（E7、E35），写作素材里也没有\n\n"
    "**SQL**（只读；`{{ }}` 为参数）\n```sql\nSELECT 1\n```\n- 执行库：postgres；预检：未预检\n\n"
    "**登记语句**：已记入申请清单（申请编号 P-20261217-abc123），由运维导出后交给 GRMP 团队导入。",
]


def test_proposal_block_code_comments_and_links_are_byte_identical(tmp_path):
    for piece in PROTECTED:
        text = "结论（E1）。\n\n" + piece + "\n\n**下一步**\n\n补取读数（E2）。\n"
        got = _clean(tmp_path, [text])[0]["text"]
        assert piece in got, piece
        assert got.replace(piece, "") == "结论。\n\n\n\n**下一步**\n\n补取读数。\n"


def test_an_unclosed_code_block_is_protected_to_the_end(tmp_path):
    text = "结论（E1）。\n```\n- E2：对象=a\n"
    assert _clean(tmp_path, [text])[0]["text"] == "结论。\n```\n- E2：对象=a\n"


FRAGMENTS = [
    "   - E27：此刻（检查于 2026-12-01 10:00:00），条目 #12：hit_cnt = 7（实测值=7，对象=实例）",
    "最长事务 95 秒（E13、E14），参数 a_delay=3000ms（E21）。",
    "（max_a=10，默认值，E23；min_b=0，E24）",
    "；E151 显示最老事务 220s，按 E6 实测共 305 个（使用率 30.5%，E8）。",
    "导致语句被取消（对象=app-b），涉及 app-b 的 3 个会话。",
    "取证时间已到，现有证据还不足以确证根因；健康检查（未过证据门）最老事务 166s。",
    "约 3.2 GB（含推断/估算值，正文引用该数值或结论时须写明「推断」或「估算」）",
    "把 lock_timeout = 0 改成 5s，主机 Xeon E5-2680。",
    PROTECTED[0],
    PROTECTED[-1],
]


def test_fact_numbers_never_change_across_mixed_answers(tmp_path):
    texts = ["\n".join(combo) for combo in itertools.permutations(FRAGMENTS[:6], 3)]
    texts += ["\n\n".join(FRAGMENTS), "\n".join([*reversed(FRAGMENTS[:-1]), FRAGMENTS[-1]])]  # 申请区块到文末为止,放最后
    out = _clean(tmp_path, texts)          # _clean 逐条核对数字集合不变、没有原样交付
    assert all("台账编号" in c["changed"] for c in out)
    assert all("E2" not in c["text"].replace(PROTECTED[0], "").replace(PROTECTED[-1], "") for c in out)


def test_fact_numbers_ignore_ledger_ids_only(tmp_path):
    source = r"""
const {factNumbers} = await import(process.argv[2])
console.log(JSON.stringify([factNumbers("E12 有 3 个，E5-2680 的 12，1.5 秒"), factNumbers("")]))
"""
    assert _node(tmp_path, source, None, _TONE) == [["1.5", "12", "2680", "3", "5"], []]


# ---------------------------------------------------------------- 接到出口上

_SCOPE = r"""
import fs from "node:fs"
const {AnswerTone} = await import(process.argv[2])
const logs = []
const tone = new AnswerTone(line => logs.push(line))
const text = "最长事务 95 秒（E13、E14）。"
const user = (sessionID, agent, question = "看看") =>
  tone.user({sessionID, agent}, {message: {role: "user", agent}, parts: [{type: "text", text: question}]})
user("main", "build")
user("worker", "gsdb-worker")
user("patrol", "inspector")
user("asked", "build", "E13 机房的库慢")
tone.event({type: "session.created", properties: {info: {id: "child", parentID: "main"}}})
tone.event({type: "message.updated", properties: {info: {id: "sum", sessionID: "main", role: "assistant", summary: true}}})
const out = {
  main: tone.text({sessionID: "main", messageID: "m1"}, text),
  unknown: tone.text({sessionID: "fresh", messageID: "m1"}, text),
  worker: tone.text({sessionID: "worker", messageID: "m1"}, text),
  child: tone.text({sessionID: "child", messageID: "m1"}, text),
  patrol: tone.text({sessionID: "patrol", messageID: "m1"}, text),
  summary: tone.text({sessionID: "main", messageID: "sum"}, text),
  shaped: tone.text({sessionID: "main", messageID: "m2"}, "## 目标\n- E13：继续\n\n## 重要细节\n- 台账 E14\n"),
  asked: tone.text({sessionID: "asked", messageID: "m1"}, text),
  nonText: tone.text({sessionID: "main", messageID: "m1"}, undefined) === undefined,
}
tone.event({type: "session.deleted", properties: {info: {id: "child"}}})
out.deleted = tone.text({sessionID: "child", messageID: "m1"}, text)
const sourced = "来源 10.1.2.3（E13）。"
user("mine", "build", "我的库是 10.1.2.3")
out.addr = {patrol: tone.text({sessionID: "patrol", messageID: "m3"}, sourced),
  worker: tone.text({sessionID: "worker", messageID: "m3"}, sourced),
  summary: tone.text({sessionID: "main", messageID: "sum"}, sourced),
  main: tone.text({sessionID: "main", messageID: "m3"}, sourced),
  mine: tone.text({sessionID: "mine", messageID: "m3"}, sourced)}
tone.sessions = {get() { throw new Error("坏了") }}
out.broken = tone.text({sessionID: "main", messageID: "m1"}, text)
out.logs = logs
console.log(JSON.stringify(out))
"""


def test_only_answers_for_the_user_are_cleaned(tmp_path):
    got = _node(tmp_path, _SCOPE, None, _TONE)
    raw, clean = "最长事务 95 秒（E13、E14）。", "最长事务 95 秒。"
    assert got["main"] == clean and got["unknown"] == clean and got["deleted"] == clean
    assert got["worker"] == raw and got["child"] == raw and got["patrol"] == raw, "子代理与巡检会话不动"
    assert got["summary"] == raw and got["shaped"].startswith("## 目标\n- E13："), "压缩摘要不动"
    assert got["asked"] == "最长事务 95 秒（E13、E14）。", "用户原话里点名的编号不当台账编号"
    assert got["nonText"] is True
    assert got["broken"] == raw, "清理出错时原样交付"
    assert got["logs"][0] == "gsdb-answer-tone 已清理：台账编号" and got["logs"][-1].startswith("gsdb-answer-tone 清理没跑成")
    assert got["addr"] == {"patrol": "来源 x.x.x.3（E13）。", "worker": "来源 10.1.2.3（E13）。",
                           "summary": "来源 10.1.2.3（E13）。", "main": "来源 x.x.x.3。", "mine": "来源 10.1.2.3。"}, \
        "巡检会话掩地址、引用编号照留;子代理与摘要不动;用户自己给的地址不掩"
    assert "gsdb-answer-tone 已清理：内网地址" in got["logs"]


_HOOK = r"""
const {GsdbToolScope} = await import(process.argv[2])
const hooks = await GsdbToolScope({directory: "/tmp", client: {session: {messages: async () => ({data: []})}}})
const text = "E20：此刻 app-b 的连接数为 50 条（E21）。"
await hooks.event({event: {type: "session.created", properties: {info: {id: "child", parentID: "s", agent: "helper"}}}})
await hooks["chat.message"]({sessionID: "s", agent: "build"},
  {message: {id: "u1", role: "user", agent: "build"}, parts: [{type: "text", text: "帮我看看连接为什么失败"}]})
const main = {text}, child = {text}
await hooks["experimental.text.complete"]({sessionID: "s", messageID: "a1", partID: "p1"}, main)
await hooks["experimental.text.complete"]({sessionID: "child", messageID: "a2", partID: "p2"}, child)
const login = "python3 /data/config/opencode/skills/gaussdb-login/scripts/login.py --alias db-primary"
const call = {tool: "bash", sessionID: "s", callID: "k1"}
try { await hooks["tool.execute.before"](call, {args: {command: login}}) } catch {}   // 测试机上没有 toolscope.py
await hooks["tool.execute.after"](call, {output: "# 已登录\n\n**会话句柄：`h1`**（10.0.0.9 / sales）\n"})
const addr = {text: "主库 10.0.0.9 上来自 10.31.16.99 的会话被拒。"}
await hooks["experimental.text.complete"]({sessionID: "s", messageID: "a3", partID: "p3"}, addr)
console.log(JSON.stringify({main: main.text, child: child.text, addr: addr.text}))
"""


def test_tool_scope_cleans_at_text_completion_after_the_whitelist_exit(tmp_path):
    scope = (_PLUGINS / "tool-scope.js").read_text(encoding="utf-8")
    assert 'import { AnswerTone } from "./answer-tone.js"' in scope
    assert scope.index("wlExitText(text, written || await turns.ledgerFile(input)") < scope.index(
        "output.text = tone.text(input, checked)"), "申请区块先由白名单出口还原 / 补齐,再做口吻清理"
    assert "tone.event(event)" in scope and "tone.user(input, output)" in scope
    assert scope.index("tone.toolStarted(input, args)") < scope.index("return checkCommand(input, args"), \
        "登录命令在 toolscope 检查之前记下"
    assert "tone.toolFinished(input, output)\n      if (input.tool === \"skill\")" in scope
    got = _node(tmp_path, _HOOK, None, (_PLUGINS / "tool-scope.js").as_uri())
    assert got == {"main": "此刻 app-b 的连接数为 50 条。", "child": "E20：此刻 app-b 的连接数为 50 条（E21）。",
                   "addr": "主库 10.0.0.9 上来自 x.x.x.99 的会话被拒。"}


def test_the_module_is_not_an_entry_plugin_and_stays_generic():
    import sys
    sys.path.insert(0, str(_PLUGINS.parent))
    import podctl
    for name in ("answer-tone.js", "answer-address.js", "answer-notes.js", "answer-codes.js"):
        assert not any(url.endswith("/" + name) for url in podctl.OPENCODE_PLUGINS)
    for name in ("answer-tone.js", "answer-address.js", "answer-notes.js", "answer-codes.js"):
        source = (_PLUGINS / name).read_text(encoding="utf-8")
        for word in ("评测", "mock", "题号", "confl_", "datconnlimit", "report-svc", "coredb", "query-svc", "orderdb"):
            assert word not in source, (name, word)
