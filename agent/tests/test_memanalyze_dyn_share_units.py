"""memanalyze:单会话占动态内存的比例直接算好写出;算子为什么这么走以运行态计划为准(2026-12-10 r2)。

机制:
  · L2 只有「该上下文占采到的上下文总和」的比例,分母不是动态内存已用,模型据此估会话占动态内存多少会估错。
    snapshot 已在 L1 读到动态内存已用,L3 的单会话峰值证据(MEM_SESSION_HOG)直接写出
    「该会话此刻已用 A，占动态内存已用 B 的 P%」(L1 表用同一份读数);此刻已用没过阈值(峰值过后已释放)、
    没取到、此刻已用不可信或比动态内存已用还大时不写。
  · 「下一步：gaussdb-explain --pid」后面跟一句写作约束:为什么走这个算子、哪一侧建了哈希表、行数估计偏没偏,
    以运行态计划为准,没看计划之前只写「待看运行态计划确认」。L3、L5 两处证据与 SKILL.md 同一说法。
会话号、pid、内存值、语句都是虚构的,不连库。
"""
import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SKILL = _ROOT / "skills" / "gaussdb-memanalyze"
_SCRIPTS = _SKILL / "scripts"
for _m in ("model", "thresholds", "util", "probe", "capability", "collectors", "sessrun", "opclass", "opsnap",
           "opinfer", "oplayer", "wlm", "trend", "report", "render", "memanalyze"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load(mod: str):
    spec = importlib.util.spec_from_file_location(mod, _SCRIPTS / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod] = m
    spec.loader.exec_module(m)
    return m


model = _load("model")
thresholds = _load("thresholds")
sessrun = _load("sessrun")
collectors = _load("collectors")
opsnap = _load("opsnap")
memanalyze = _load("memanalyze")
TH = thresholds.default_thresholds()

READ_SQL = "select a.k, b.v from s1.big_a a join s1.big_b b on a.k = b.k"
PENDING = "待看运行态计划确认"


def _info(pid, state="active", sid=""):
    return {"pid": pid, "sessionid": sid or pid, "state": state, "query": READ_SQL,
            "usename": "u1", "application_name": "rpt-app", "unique_sql_id": ""}


def _catalog():
    vi = model.ViewInfo(name="dbe_perf.session_memory", columns=("x",), available=True)
    return model.Catalog(views={"session_mem": vi})


def _rows(used_mb, peak_mb):
    return [{"sessid": "1700000000.41", "init_mem": "0", "used_mem": str(used_mb), "peak_mem": str(peak_mb)}]


def _hog(d):
    return [f.evidence for f in d.findings if f.code == "MEM_SESSION_HOG"]


def test_share_is_computed_against_dynamic_used_memory():
    text = collectors.dyn_share(1500, 3000)
    assert text == "，该会话此刻已用 1.46 GB，占动态内存已用 2.93 GB 的 50.0%"
    assert "41.7%" in collectors.dyn_share(1250, 3000)


def test_no_share_without_a_trustworthy_pair_of_readings():
    assert collectors.dyn_share(1500, None) == ""          # L1 没取到
    assert collectors.dyn_share(1500, 0) == ""
    assert collectors.dyn_share(-20, 3000) == ""           # 此刻已用为负(不可信)
    assert collectors.dyn_share(0, 3000) == ""
    assert collectors.dyn_share(3500, 3000) == ""          # 两次读数不同时刻,会话比动态内存已用还大时不给


def test_l3_hog_evidence_carries_the_share_only_when_l1_was_read():
    activity = {"41": _info("41", sid="9041")}
    with_l1 = collectors.collect_session(None, _catalog(), TH, 20, activity=activity,
                                         fetched=(_rows(1250, 2048), None), dyn_used_mb=3000)
    without = collectors.collect_session(None, _catalog(), TH, 20, activity=activity,
                                         fetched=(_rows(1250, 2048), None))
    (hog,), (plain,) = _hog(with_l1), _hog(without)
    assert "峰值 2.00 GB，该会话此刻已用 1.22 GB，占动态内存已用 2.93 GB 的 41.7%，SQL：" in hog
    assert "占动态内存已用" not in plain and "峰值 2.00 GB，SQL：" in plain


def test_no_share_for_a_session_that_has_already_released_its_memory():
    activity = {"41": _info("41", state="idle", sid="9041")}
    d = collectors.collect_session(None, _catalog(), TH, 20, activity=activity,
                                   fetched=(_rows(5, 2048), None), dyn_used_mb=3000)
    (hog,) = _hog(d)
    assert "峰值 2.00 GB，SQL：" in hog and "占动态内存已用" not in hog      # 此刻只用 5 MB,不写近于 0 的比例


def test_snapshot_hands_the_l1_reading_to_l3(monkeypatch):
    seen = {}
    dim = model.DimResult(dimension="x", available=True)

    def l3(runner, cat, th, top, dyn_used_mb=None):
        seen["dyn"] = dyn_used_mb
        return dim, {}

    monkeypatch.setattr(memanalyze, "_setup", lambda runner: (_catalog(), None))
    monkeypatch.setattr(memanalyze, "_instance_mem", lambda runner, cat: {"dynamic_used_memory": 3000.0})
    monkeypatch.setattr(memanalyze, "_l3_with_runs", l3)

    def l1(runner, cat, th, top, mem=None):
        seen["l1"] = mem
        return dim

    monkeypatch.setattr(collectors, "collect_instance", l1)
    for mod, name in ((collectors, "collect_context"), (memanalyze.wlm, "collect_sql"), (memanalyze.oplayer, "live")):
        monkeypatch.setattr(mod, name, lambda *a, **k: dim)
    monkeypatch.setattr(collectors, "collect_config", lambda *a, **k: dim)
    memanalyze.run_snapshot(None, "c1", 20)
    assert seen["dyn"] == 3000.0
    assert seen["l1"] == {"dynamic_used_memory": 3000.0}     # L1 表与 L3 的比例用同一份读数


def test_l1_table_reuses_the_reading_it_is_given():
    cat = model.Catalog(views={"instance": model.ViewInfo(name="pv_total_memory_detail", columns=("x",),
                                                          available=True)})
    mem = {"max_dynamic_memory": 4000.0, "dynamic_used_memory": 3000.0, "dynamic_peak_memory": 3100.0}
    d = collectors.collect_instance(None, cat, TH, 20, mem=mem)          # runner 为 None:给了读数就不再查
    assert d.available and "2.93 GB / 3.91 GB（75.0%）" in d.headline


def test_next_step_keeps_the_operator_reasoning_pending_until_the_runtime_plan_is_read():
    step = sessrun.next_step(_info("41"))
    assert step.startswith("下一步：用 gaussdb-explain 的 --pid 41") and PENDING in step
    assert "以运行态计划为准" in step and "不写成已确认的原因" in step
    assert sessrun.next_step(_info("41", state="idle")) == ""


def test_l3_and_l5_evidence_both_carry_the_pending_rule():
    activity = {"41": _info("41", sid="9041")}
    d = collectors.collect_session(None, _catalog(), TH, 20, activity=activity,
                                   fetched=(_rows(2048, 2048), None), dyn_used_mb=3000)
    assert PENDING in _hog(d)[0]
    rows = [{"sessid": "1700000000.61", "sesstype": "postgres", "contextname": "HashBatchContext",
             "parent": "HashTableContext", "totalsize": str(2048 * 1024 * 1024), "usedsize": "0",
             "sess_total": str(2100 * 1024 * 1024)}]
    f = opsnap._finding(opsnap.group_sessions(rows)[0], _info("61", sid="9061"), TH)
    assert PENDING in f.evidence and "--pid 61" in f.evidence


def test_skill_doc_states_both_rules():
    doc = (_SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert PENDING in doc and "占动态内存已用" in doc and "分母是采到的上下文总和" in doc
