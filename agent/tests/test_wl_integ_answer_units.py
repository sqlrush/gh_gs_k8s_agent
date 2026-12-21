"""回答出口检查(v1.7.1,common/evidence/wl_answer.py):白名单条目正文不得复述、申请区块的编号须已登记。

  · 与白名单正文归一化后连续重合 40 个字符以上就算复述:代码块里的整块换成一句说明,正文里的只换那一段;
    不到 40 个字符(点名视图、列名)不拦;大小写、空白、反引号、SQL 注释不影响认定;
  · 申请区块的编号不在登记里:整块删去,换一句说明;登记过的区块里与申请记录相符的 SQL / 登记语句代码块不参与复述检查;
  · 命令行:标准输入给正文、输出一行 JSON;给了台账按台账核对,没给按申请台账目录(最近几天)核对。
"""
import json
import pathlib
import subprocess
import sys

from common.evidence import save_ledger, wl_answer, wl_proposals
from common.evidence.ledger import EvidenceLedger

_ROOT = pathlib.Path(__file__).resolve().parents[1]
BODY = ("SELECT pid, usename, application_name, state, query_start, wait_event_type, wait_event\n"
        "-- 我方登记的会话视图取数\n"
        "FROM pg_stat_activity WHERE state <> 'idle' ORDER BY query_start LIMIT {{limit}}")
GRAMS = wl_answer.shingles([BODY])
PID = "P-20261216-3f9a2c"
NEW_SQL = "SELECT datname, confl_lock, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}'"
DML = "INSERT INTO grmp.script_config (id, script_name) VALUES (grmp.script_config_seq.nextval, 'ext.x');"


def _block(pid=PID, sql=NEW_SQL, dml=DML):
    return ("### 建议加入白名单的 SQL（申请编号 %s）\n\n**为什么需要**\n- 现在缺什么：冲突计数\n\n**SQL**（只读）\n```sql\n%s\n```\n\n"
            "**登记语句**\n```sql\n%s\n```\n" % (pid, sql, dml))


def test_plain_prose_and_short_mentions_pass():
    text = "会话视图 pg_stat_activity 里有 12 个 active 会话，wait_event 以 LWLock 为主。"
    assert wl_answer.check(text, {}, GRAMS).ok


def test_an_echoed_body_in_a_code_block_is_replaced_as_a_whole():
    text = "查法如下：\n\n```sql\n%s\n```\n\n结论见上。" % BODY.upper().replace("\n", "  \n")
    out = wl_answer.check(text, {}, GRAMS)
    assert not out.ok and "pg_stat_activity" not in out.text.lower()
    assert wl_answer.ECHO_NOTE in out.text and out.text.startswith("查法如下：") and out.text.endswith("结论见上。")


def test_an_echoed_fragment_in_prose_is_replaced_and_comments_do_not_hide_it():
    fragment = "`select pid, usename, application_name, state, query_start, wait_event_type`"
    out = wl_answer.check("原文是 %s 这一段。" % fragment, {}, GRAMS)
    assert not out.ok and "usename" not in out.text and out.text.startswith("原文是 ") and out.text.endswith(" 这一段。")
    assert wl_answer.normalize_body(BODY).count("--") == 0


def test_an_unregistered_proposal_block_is_removed():
    text = "结论：还不能确定。\n\n" + _block()
    out = wl_answer.check(text, {}, GRAMS)
    assert not out.ok and PID in out.problems[0]
    assert "confl_snapshot" not in out.text and wl_answer.BLOCK_NOTE in out.text and out.text.startswith("结论：还不能确定。")


def test_a_registered_proposal_block_passes_but_a_body_pasted_next_to_it_does_not():
    record = {"proposal_id": PID, "sql": NEW_SQL, "dml": DML}
    text = "结论：还不能确定。\n\n" + _block()
    assert wl_answer.check(text, {PID: record}, GRAMS).ok, "经申请检查的新 SQL 不算复述"
    sneaky = text + "\n另外原文是：\n```sql\n%s\n```\n" % BODY
    out = wl_answer.check(sneaky, {PID: record}, GRAMS)
    assert not out.ok and out.text.count("```sql") == 2 and "usename" not in out.text, "区块里再贴一遍正文照样拦"


def test_a_registered_proposal_is_exempt_as_a_whole_even_if_it_resembles_a_body():
    """经 propose 生成、编号登记过的申请区块整体豁免(是不是照抄现有条目由 propose 的去重管)。"""
    copied = BODY + " -- 新拟写"
    out = wl_answer.check(_block(sql=copied), {PID: {"proposal_id": PID, "sql": copied, "dml": DML}}, GRAMS)
    assert out.ok and "usename" in out.text


def _write_store(root, pid=PID, day="20261216"):
    path = root / wl_answer.STORE_DIR / day / ("%s.json" % pid)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"proposal_id": pid, "sql": NEW_SQL, "dml": DML}), encoding="utf-8")


def test_store_lookup_reads_recent_days_only(tmp_path):
    _write_store(tmp_path)
    for i, day in enumerate(("20261210", "20261211", "20261212")):
        _write_store(tmp_path, "P-%s-%06x" % (day, i), day)
    found = wl_answer.store_proposals([tmp_path / wl_answer.STORE_DIR])
    assert PID in found and "P-20261210-000000" not in found and len(found) == wl_answer.STORE_RECENT_DAYS


def _cli(text, *args, env=None):
    return subprocess.run([sys.executable, "-I", str(_ROOT / "common" / "evidence" / "wl_answer.py"), *args],
                          input=text, capture_output=True, text=True, env=env, timeout=60)


def test_cli_checks_against_the_ledger_when_given(tmp_path, monkeypatch):
    env = {"GSDB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    ledger = EvidenceLedger(ledger_id="20261216-140500-abcdefabcdef", instance_key="inst__db", env_summary="x")
    path = str(save_ledger(ledger))
    proc = _cli("结论。\n\n" + _block(), "--ledger", path, env=env)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["ok"] is False
    wl_proposals.attach(path, {"proposal_id": PID, "sql": NEW_SQL, "dml": DML, "answer_block": _block()})
    proc = _cli("结论。\n\n" + _block(), "--ledger", path, env=env)
    assert json.loads(proc.stdout) == {"ok": True, "problems": [], "text": "结论。\n\n" + _block()}


def test_cli_without_a_ledger_uses_the_proposal_store(tmp_path):
    reports = tmp_path / "reports"
    _write_store(reports)
    env = {"GSDB_HOME": str(tmp_path / "state"), "GSDB_REPORTS_DIR": str(reports), "PATH": "/usr/bin:/bin"}
    assert json.loads(_cli("结论。\n\n" + _block(), env=env).stdout)["ok"] is True
    other = _block(pid="P-20261216-000001")
    assert json.loads(_cli("结论。\n\n" + other, env=env).stdout)["ok"] is False


def _write_list(home, items):
    cache = home / "grmp_ops" / "abc.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"ts": 0, "list": items}), encoding="utf-8")


def test_cli_checks_our_bodies_only_when_this_instance_lists_them(tmp_path):
    """我方登记的正文:本实例清单(磁盘缓存)列出了名字才算本实例的白名单正文,原样贴出来要拦;没列出的不比。"""
    from common.grmp.registry import Registry
    body = Registry().find("health.overview").script_content
    env = {"GSDB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    assert json.loads(_cli("```sql\n%s\n```" % body, env=env).stdout)["ok"] is True, "没登录过、没有清单:不比"
    _write_list(tmp_path, [{"id": "1", "cmd_name": "health.overview", "cmd_type": "SQL"}])
    out = json.loads(_cli("```sql\n%s\n```" % body, env=env).stdout)
    assert out["ok"] is False and out["text"].strip() == wl_answer.ECHO_NOTE


def test_cli_also_checks_bodies_from_the_cached_command_list(tmp_path):
    """本行自有条目的正文只在中间件的命令清单里(磁盘缓存按实例一份):照样不能复述;API 条目不算。"""
    site = ("select s.sid, s.serial_no, s.username, s.sql_text, s.elapsed_ms from site_monitor.slow_sessions s "
            "where s.elapsed_ms > {{threshold_ms}} order by s.elapsed_ms desc")
    cache = tmp_path / "grmp_ops" / "abc.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"ts": 0, "list": [
        {"id": "527", "cmd_name": "查看慢 sql", "cmd_type": "SQL", "cmd": site},
        {"id": "9", "cmd_name": "api.x", "cmd_type": "API", "cmd": '{"path": "/x/y/z/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}'}]}),
        encoding="utf-8")
    env = {"GSDB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    out = json.loads(_cli("条目 #527 的写法是 %s 。" % site.upper(), env=env).stdout)
    assert out["ok"] is False and "site_monitor" not in out["text"].lower()
    api = json.loads(_cli('接口 {"path": "/x/y/z/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"} select 1 from t', env=env).stdout)
    assert api["ok"] is True


# ---------------------------------------------------------------- v1.7.1 真模型评测后的修正(w3)

GENERIC_BODY = ("SELECT count(*) AS total, (SELECT count(*) FROM pg_stat_activity WHERE state = 'active') AS active "
                "FROM pg_stat_activity")
ROLE_SQL = ("SELECT r.rolname,\n       r.rolconnlimit,\n       (SELECT count(*) FROM pg_stat_activity a WHERE a.usename = "
            "r.rolname) AS conn_cnt\nFROM pg_roles r\nWHERE r.rolname = 'settle_user'\nLIMIT {{limit}};")
ROLE_DML = ("INSERT INTO grmp.script_config (id, script_type, script_name) VALUES (grmp.script_config_seq.nextval, 'SQL', "
            "'ext.pg_roles_1394cb');")


def test_a_proposal_sharing_a_generic_fragment_with_a_body_is_not_redacted():
    """通用写法(… (select count(*) from pg_stat_activity …)与内置 SQL 重合几十个字符很常见,不是照抄。"""
    grams = wl_answer.shingles([GENERIC_BODY])
    assert wl_answer.echo_spans(ROLE_SQL, grams), "确实有 40 字以上的重合"
    record = {"proposal_id": PID, "sql": ROLE_SQL, "dml": ROLE_DML}
    out = wl_answer.check("结论。\n\n" + _block(sql=ROLE_SQL, dml=ROLE_DML), {PID: record}, grams)
    assert out.ok and wl_answer.ECHO_NOTE not in out.text


def test_a_mangled_dml_or_sql_is_restored_from_the_record():
    """模型转抄登记语句漏了 script_type 列、SQL 改了一处:按申请记录还原,导得进去。"""
    record = {"proposal_id": PID, "sql": NEW_SQL, "dml": ROLE_DML}
    mangled_dml = ROLE_DML.replace("script_type, ", "").replace("'SQL', ", "")
    mangled_sql = NEW_SQL.replace("confl_lock, ", "")
    out = wl_answer.check("结论。\n\n" + _block(sql=mangled_sql, dml=mangled_dml), {PID: record}, GRAMS)
    assert not out.ok and "已按记录还原" in out.problems[0]
    assert ROLE_DML in out.text and NEW_SQL in out.text and mangled_dml not in out.text
    assert out.text.startswith("结论。") and out.text.count("```sql") == 2


def test_a_recorded_answer_block_replaces_the_whole_block():
    """台账里有申请输出的区块(answer_block):整块照它,说明文字里转抄走样的也还原。"""
    answer = _block()
    record = {"proposal_id": PID, "sql": NEW_SQL, "dml": DML, "answer_block": answer}
    written = answer.replace("现在缺什么：冲突计数", "现在缺什么：/data/workspace/冲突计数")
    out = wl_answer.check("结论。\n\n" + written + "\n**下一步**\n\n复查。", {PID: record}, GRAMS)
    assert not out.ok and "/data/workspace/" not in out.text and answer.strip("\n") in out.text
    assert out.text.endswith("**下一步**\n\n复查。")
    assert wl_answer.check("结论。\n\n" + answer, {PID: record}, GRAMS).ok, "照抄的区块原样放行"


def test_only_bodies_visible_on_this_instance_are_compared():
    """比对的正文 = 缓存清单里带的 cmd + 我方登记里清单列出名字的;没导入的我方条目(如宽口径条目)、API 条目不算。"""
    from common.grmp.registry import Registry
    reg = Registry()
    items = [{"cmd_name": "health.overview", "cmd_type": "SQL"},
             {"cmd_name": "查看慢 sql", "cmd_type": "SQL", "cmd": "SELECT 1 FROM site_view"},
             {"cmd_name": "api.gaussdb.x", "cmd_type": "API", "cmd": '{"a": 1}'}]
    bodies = wl_answer.visible_bodies(items)
    assert bodies == ["SELECT 1 FROM site_view", reg.find("health.overview").script_content]
    assert reg.find("adhoc.db_conflicts").script_content not in bodies


def test_extra_fences_in_a_registered_block_are_still_checked():
    record = {"proposal_id": PID, "sql": BODY + " -- 新拟写", "dml": DML}
    leak = wl_answer.check(_block(sql=BODY + " -- 新拟写") + "\n另外：\n```sql\n%s\n```\n" % BODY, {PID: record}, GRAMS)
    assert not leak.ok and leak.text.count("usename") == 1, "区块里多贴的一份照样拦"


def test_constants_and_placeholders_do_not_hide_an_echo():
    """常量、{{占位}} 两边都换成 ? 再比:把正文里的占位填上具体值贴出来,照样认得出。"""
    filled = BODY.replace("{{limit}}", "200").replace("'idle'", "'active'")
    out = wl_answer.check("```sql\n%s\n```" % filled, {}, GRAMS)
    assert not out.ok and out.text.strip() == wl_answer.ECHO_NOTE
    assert wl_answer.normalize("WHERE a = 'x' AND b > 12 LIMIT {{limit}}") == "where a = ? and b > ? limit ?"
    assert wl_answer.normalize("共 412 次") == "共 ? 次"



def test_blocks_missing_from_a_written_answer_are_appended_from_the_ledger():
    """诊断轮写作时漏了申请区块:由代码按台账里的申请输出原样补在末尾;已经写了的不重复补。"""
    answer = _block()
    known = {PID: {"proposal_id": PID, "sql": NEW_SQL, "dml": DML, "answer_block": answer},
             "P-20261216-000001": {"proposal_id": "P-20261216-000001", "answer_block": "随便"}}
    text, notes = wl_answer.append_missing("结论：还不能确定。", known)
    assert text == "结论：还不能确定。\n\n" + answer.strip("\n") + "\n" and notes == [wl_answer.APPEND_NOTE % PID]
    assert wl_answer.append_missing(text, known) == (text, []), "已经有了不再补"


def test_cli_appends_only_with_a_ledger(tmp_path, monkeypatch):
    env = {"GSDB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(EvidenceLedger(ledger_id="20261216-140500-abcdefabcdef", instance_key="inst__db", env_summary="x")))
    wl_proposals.attach(path, {"proposal_id": PID, "sql": NEW_SQL, "dml": DML, "answer_block": _block()})
    out = json.loads(_cli("结论：还不能确定。", "--ledger", path, "--append-missing", env=env).stdout)
    assert out["ok"] is False and out["text"].endswith(_block().strip("\n") + "\n")
    assert json.loads(_cli("结论：还不能确定。", "--append-missing", env=env).stdout)["ok"] is True, "没有台账不补"


def test_cli_checks_and_appends_against_every_ledger_of_a_multi_instance_question(tmp_path, monkeypatch):
    """一题两实例合并写作:--ledger 给两次,两份台账里的申请都认、漏掉的都补;只给一份时另一份的申请不认。"""
    env = {"GSDB_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    other = "P-20261216-000002"
    paths = []
    for lid, key, pid in (("20261216-140500-aaaaaaaaaaaa", "inst_a__db", PID), ("20261216-140600-bbbbbbbbbbbb", "inst_b__db", other)):
        path = str(save_ledger(EvidenceLedger(ledger_id=lid, instance_key=key, env_summary="x")))
        wl_proposals.attach(path, {"proposal_id": pid, "sql": NEW_SQL, "dml": DML, "answer_block": _block(pid=pid)})
        paths.append(path)
    both = "结论。\n\n" + _block() + "\n" + _block(pid=other)
    assert json.loads(_cli(both, "--ledger", paths[0], env=env).stdout)["ok"] is False
    assert json.loads(_cli(both, "--ledger", paths[0], "--ledger", paths[1], env=env).stdout)["ok"] is True
    out = json.loads(_cli("结论。", "--ledger", paths[0], "--ledger", paths[1], "--append-missing", env=env).stdout)
    assert out["text"].count("### 建议加入白名单的 SQL") == 2 and PID in out["text"] and other in out["text"]
