"""各步骤里风险高的几处:解包挡恶意路径、变更预览遮敏感值、首次部署的密钥只留指纹、白名单关卡循环、按需模式跳过池子。"""
from __future__ import annotations

import io
import pathlib
import sys
import tarfile
import time

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from release import steps, whitelist  # noqa: E402
from release.engine import Engine, StepFailed  # noqa: E402
from release.kube import Result  # noqa: E402
from release.package import Package  # noqa: E402
from release.store import Store  # noqa: E402


class FakeKube:
    namespace = "gaussdb-agent"

    def __init__(self):
        self.secrets, self.calls = {}, []

    def apply_secret(self, name, data, labels=None):
        self.secrets[name] = dict(data)

    def get(self, kind, name, namespaced=True):
        return None

    def list(self, kind, selector="", namespaced=True):
        return []

    def patch(self, *a, **kw):
        self.calls.append(("patch",) + a)


def _tar(path, members):
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))


def test_extract_takes_only_k8s_and_refuses_escapes(tmp_path):
    t = tmp_path / "k.tar.gz"
    _tar(t, {"k8s/base/kustomization.yaml": b"resources: []\n", "docs/a.md": b"x", "k8s/../../evil": b"x",
             "/etc/passwd": b"x"})
    pkg = Package(tag="agent-v1.4.4-oc1.18.27", root=tmp_path, files={"k8s": t})
    root = steps._extract_k8s(pkg, tmp_path / "out")
    assert (root / "base" / "kustomization.yaml").is_file()
    assert not (tmp_path / "out" / "docs").exists() and not (tmp_path / "evil").exists()


def test_review_diff_masks_sensitive_configmap_values():
    diff = "-  GRMP_PATH_PREFIX: /old/secret/prefix\n+  GRMP_PATH_PREFIX: /new/secret/prefix\n+  MODEL_ID: m2\n"
    out = steps._mask_cm_values(diff)
    assert "/secret/" not in out and "MODEL_ID: m2" in out and out.count("已设置,不显示") == 2


def test_first_deploy_writes_secrets_then_keeps_only_fingerprints(tmp_path):
    store = Store(tmp_path / "r.db")
    store.set_secret("model_api_key", "sk-model-xyz", keep=True)
    store.set_secret("trust_secret", "trust-" + "a" * 20, keep=True)
    kube = FakeKube()
    svc = steps.Services(store=store, kube=kube, releases=tmp_path, state=tmp_path)
    logs = []

    class C:
        def log(self, m, lv=""):
            logs.append(m)
    steps.write_cluster_secrets(svc, C())
    assert kube.secrets["model-api"] == {"MODEL_API_KEY": "sk-model-xyz"}
    assert set(kube.secrets["gateway-auth"]) == {"TRUST_SECRET", "ADMIN_TOKEN"} and len(kube.secrets["gateway-auth"]["ADMIN_TOKEN"]) == 48
    assert len(kube.secrets["sandbox-control"]["KEY"]) == 48 and "grmp-sm2" not in kube.secrets
    assert store.secret("model_api_key") == "" and store.secret("admin_token") == "", "写进集群后发版台不留值"
    assert "sk-model-xyz" not in repr(logs) and store.secret_marks()["admin_token"]["fingerprint"]


def test_first_deploy_without_a_required_secret_stops(tmp_path):
    svc = steps.Services(store=Store(tmp_path / "r.db"), kube=FakeKube(), releases=tmp_path, state=tmp_path)
    with pytest.raises(StepFailed, match="model_api_key"):
        steps.write_cluster_secrets(svc, None)


def _engine(tmp_path, step_map, **svc_kw):
    store = Store(tmp_path / "e.db")
    svc = steps.Services(store=store, kube=FakeKube(), releases=tmp_path, state=tmp_path, **svc_kw)
    return store, Engine(store, step_map, services={"svc": svc}, sleep=lambda _s: time.sleep(0.01), poll_s=0.01)


def test_whitelist_gate_loops_until_the_team_has_registered_everything(tmp_path, monkeypatch):
    dml = (_ROOT / "docs" / "delivery" / "scripts.sql").read_text(encoding="utf-8")
    exp = whitelist.parse_dml(dml)
    rel = {"whitelist": {"scripts": whitelist.to_json(exp)}}
    monkeypatch.setattr(steps, "_pkg", lambda ctx: Package(tag="t", root=tmp_path, release=rel))
    rows = ["script_name,content_md5,parameter_config,is_valid"] + [
        '%s,%s,"%s",1' % (s.name, s.md5, str([{"key": k, "type": t} for k, t in s.params]).replace("'", '""'))
        for s in exp.values()]
    store, eng = _engine(tmp_path, {"whitelist": steps.step_whitelist})
    required = [r for r in rows[1:] if not whitelist.is_optional(r.split(",", 1)[0])]
    dropped = set(required[-2:])                                                # 少登记了两条必须的
    store.kv_set("whitelist.export", "\n".join(r for r in rows if r not in dropped) + "\n")
    rid = eng.start("upgrade", "v3", "v4", [{"id": "whitelist", "subs": ["a", "b", "c", "d"]}], {"to_tag": "t"}, None)
    end = time.time() + 5
    while store.open_gate(rid) is None and time.time() < end:
        time.sleep(0.01)
    sh = store.kv_get("run:%d" % rid)["whitelist"]
    assert sh["counts"]["missing"] == 2 and len(sh["problems"]) == 2
    store.kv_set("whitelist.export", "\n".join(rows) + "\n")                    # 白名单团队补登记了
    eng.resolve(rid, "recheck")
    eng.wait()
    assert store.run(rid)["status"] == "done"
    assert store.kv_get("run:%d" % rid)["whitelist"]["counts"]["ok"] == len(exp)


def test_ondemand_mode_has_no_pool_to_replace(tmp_path):
    store, eng = _engine(tmp_path, {"pool": steps.step_pool})
    rid = eng.start("upgrade", "v3", "v4", [{"id": "pool", "subs": ["a", "b", "c"]}],
                    {"to_tag": "agent-v1.4.4-oc1.18.27", "kind": "upgrade", "pool_mode": "slot"}, None)
    eng.wait()
    r = store.run(rid)
    assert r["status"] == "done" and r["steps"][0]["detail"] == "按需模式,无需替换"


def test_the_review_diff_keeps_only_what_an_operator_needs():
    raw = ("diff -u -N /tmp/LIVE-1/apps.v1.Deployment.ns.gateway /tmp/MERGED-2/apps.v1.Deployment.ns.gateway\n"
           "--- /tmp/LIVE-1/x\t2026\n+++ /tmp/MERGED-2/x\t2026\n@@ -6,7 +6,7 @@\n"
           "     kubectl.kubernetes.io/last-applied-configuration: |\n"
           '       {"apiVersion":"apps/v1","kind":"Deployment"}\n'
           "-  generation: 3\n+  generation: 4\n   labels:\n-        image: gw:1.4.3\n+        image: gw:1.4.4\n")
    out = steps.clean_diff(raw)
    assert out.splitlines() == ["== apps.v1.Deployment.ns.gateway", "   labels:", "-        image: gw:1.4.3", "+        image: gw:1.4.4"]


def test_pushed_images_are_pinned_by_digest_preloaded_ones_are_not():
    class C:
        def shared(self):
            return {"digests": {"gaussdb-agent-runtime": "sha256:" + "d" * 64}}
    d = "sha256:" + "d" * 64
    assert steps.pinned_digests(C(), {"registry.mode": "push"}) == {"gaussdb-agent-runtime": d}
    assert steps.pinned_digests(C(), {}) == {"gaussdb-agent-runtime": d}, "默认就是推进内网仓库"
    assert steps.pinned_digests(C(), {"registry.mode": "preloaded"}) == {}, "直接载进节点的镜像没有仓库 digest,按 digest 找不到"
    cfg = {"registry.prefix": "reg.x/ns/"}
    assert steps.render_runtime_image(cfg, "agent-v1.4.4-oc1.18.27", d) == "reg.x/ns/gaussdb-agent-runtime:agent-v1.4.4-oc1.18.27@" + d
    assert steps.render_runtime_image({}, "agent-v1.4.4-oc1.18.27") == "gaussdb-agent-runtime:agent-v1.4.4-oc1.18.27"


def _job(name, image):
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": {"app": "gaussdb-kbstd"}},
            "spec": {"template": {"spec": {"initContainers": [{"name": "fetch", "image": image}],
                                           "containers": [{"name": "install", "image": "kb-import:" + image.split(":", 1)[1]}]}}}}


class JobKube(FakeKube):
    def __init__(self, existing=None):
        super().__init__()
        self.jobs, self.calls = dict(existing or {}), []

    def get(self, kind, name, namespaced=True):
        return self.jobs.get(name) if kind == "job" else super().get(kind, name, namespaced)

    def delete(self, kind, name="", selector="", wait=True):
        self.calls.append(("delete", name)); self.jobs.pop(name, None)

    def apply(self, manifest):
        for d in yaml.safe_load_all(manifest):
            if d["metadata"]["name"] in self.jobs and steps.job_images(self.jobs[d["metadata"]["name"]]) != steps.job_images(d):
                raise RuntimeError("field is immutable")
            self.jobs[d["metadata"]["name"]] = d; self.calls.append(("apply", d["metadata"]["name"]))

    def run(self, args, **kw):
        return Result(0, "", "")

    def logs(self, target, container="", tail=200):
        return "[skipped] G25132C 已是这个版本"

    def list(self, kind, selector="", namespaced=True):
        return list(self.jobs.values()) if kind == "jobs" else super().list(kind, selector, namespaced)


@pytest.mark.parametrize("old_image, deleted", [("kbstd:v4@sha256:old", True), ("kbstd:v4@sha256:new", False)])
def test_kbstd_job_with_the_same_name_but_other_images_is_recreated(tmp_path, old_image, deleted):
    """Job 模板改不了:同一版本的 Job 已在(上次同版本、演练包、手工 apply)而镜像不同时,apply 会报 field is immutable ——
    2026-11-03 真 v1.4.4 演练撞上。删掉重跑;镜像相同就照旧 apply(安装内容相同会跳过)。"""
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(yaml.safe_dump(_job("kbstd-install-v1-4-4", "kbstd:v4@sha256:new")), encoding="utf-8")
    kube = JobKube({"kbstd-install-v1-4-4": _job("kbstd-install-v1-4-4", old_image)})
    store = Store(tmp_path / "e.db")
    svc = steps.Services(store=store, kube=kube, releases=tmp_path, state=tmp_path)
    eng = Engine(store, {"prep": lambda ctx: ctx.share(rendered=str(rendered)), "kbstd": steps.step_kbstd},
                 services={"svc": svc}, sleep=lambda _s: None, poll_s=0.01)
    rid = eng.start("upgrade", "v3", "v4", [{"id": "prep", "subs": ["a"]}, {"id": "kbstd", "subs": ["a", "b", "c"]}], {"to_tag": "t"}, None)
    eng.wait()
    assert store.run(rid)["status"] == "done", store.run(rid)["error"]
    assert (("delete", "kbstd-install-v1-4-4") in kube.calls) == deleted
    assert ("apply", "kbstd-install-v1-4-4") in kube.calls


# ---- 建议导入哪几份增量:按白名单本身推断导到了哪里,不按集群版本(2026-11-19) ------------------------------------
# 演练环境回归:集群已是新版本,白名单却还停在更早的增量 —— 按集群版本只会叫人导本版那一份,前面缺的照样缺。

def _gate_suggest(tmp_path, monkeypatch, mutate, align="", logs=None):
    delivery = _ROOT / "docs" / "delivery"
    exp = whitelist.parse_dml((delivery / "scripts.sql").read_text(encoding="utf-8"))
    rel = {"whitelist": {"scripts": whitelist.to_json(exp), "deltas": whitelist.deltas_from_dir(delivery), "align": align}}
    monkeypatch.setattr(steps, "_pkg", lambda ctx: Package(tag="t", root=tmp_path, release=rel))
    regs = {s.name: [s.name, s.md5, s.params] for s in exp.values()}
    mutate(regs, rel["whitelist"]["deltas"])
    rows = ["script_name,content_md5,parameter_config,is_valid"] + [
        '%s,%s,"%s",1' % (n, md5, str([{"key": k, "type": t} for k, t in params]).replace("'", '""'))
        for n, md5, params in regs.values()]
    store, eng = _engine(tmp_path, {"whitelist": steps.step_whitelist})
    store.kv_set("whitelist.export", "\n".join(rows) + "\n")
    rid = eng.start("upgrade", "agent-v1.4.14", "agent-v1.5.0", [{"id": "whitelist", "subs": ["a", "b", "c", "d"]}],
                    {"to_tag": "t", "whitelist_files": ["scripts-delta-20261119.sql"]}, None)
    end = time.time() + 5
    while store.open_gate(rid) is None and time.time() < end:
        time.sleep(0.01)
    sh = store.kv_get("run:%d" % rid)["whitelist"]
    if logs is not None:
        logs.extend(l["text"] for l in store.logs(rid, step="whitelist"))
    full = ["script_name,content_md5,parameter_config,is_valid"] + [            # 收尾:补登记齐了放行,别留着等关卡的线程
        '%s,%s,"%s",1' % (s.name, s.md5, str([{"key": k, "type": t} for k, t in s.params]).replace("'", '""'))
        for s in exp.values()]
    store.kv_set("whitelist.export", "\n".join(full) + "\n")
    eng.resolve(rid, "recheck")
    eng.wait()
    return sh


def test_the_gate_infers_where_the_whitelist_stopped_from_its_contents(tmp_path, monkeypatch):
    def stopped_at_20261111(regs, deltas):
        regs.pop("memanalyze.sql_mem_history")                              # 20261112 新增的,没导
        old = next(d for d in deltas if d["file"] == "scripts-delta-20261111.sql")["changed"]["lockwait.pairs"]
        regs["lockwait.pairs"][1] = old                                     # 正文停在 20261111 那一版
    sh = _gate_suggest(tmp_path, monkeypatch, stopped_at_20261111)
    assert sh["suggest"] == ["scripts-delta-20261112.sql", "scripts-delta-20261116.sql", "scripts-delta-20261119.sql",
                             "scripts-delta-20261123.sql", "scripts-delta-20261125.sql", "scripts-delta-20261201.sql",
                             "scripts-delta-20261204.sql", "scripts-delta-20261208.sql", "scripts-delta-20261211.sql", "scripts-delta-20261222.sql"]


def test_a_whitelist_one_delta_behind_gets_only_that_delta(tmp_path, monkeypatch):
    def stopped_at_20261216(regs, deltas):
        regs.pop("health.hist_long_xact")
    sh = _gate_suggest(tmp_path, monkeypatch, stopped_at_20261216)
    assert sh["suggest"] == ["scripts-delta-20261222.sql"]


def test_a_whitelist_two_deltas_behind_skips_optional_delta(tmp_path, monkeypatch):
    def stopped_at_20261208(regs, deltas):
        regs.pop("health.hist_long_xact")
        regs.pop("health.archive_status")                                   # 20261211 新增的,没导
    sh = _gate_suggest(tmp_path, monkeypatch, stopped_at_20261208)
    # 之后的 20261216 只新增可选的宽口径条目(v1.7.1),不列进「必须按顺序导完」
    assert sh["suggest"] == ["scripts-delta-20261211.sql", "scripts-delta-20261222.sql"]


def test_a_whitelist_three_deltas_behind_gets_all_in_order(tmp_path, monkeypatch):
    def stopped_at_20261204(regs, deltas):          # 还停在 20261204:20261208 改过的正文没导,20261211 也得接着导
        regs.pop("health.hist_long_xact")
        d1204 = next(d for d in deltas if d["file"] == "scripts-delta-20261204.sql")
        regs["env.top_tables"][1] = d1204["added"]["env.top_tables"]       # 正文停在 20261204 那一版
        for name in ("diag.asp_sql_series", "diag.asp_wait_series", "diag.stmt_hist_series", "health.archive_status"):
            regs.pop(name)                                                  # 20261211 新增的自然也没有
        for name in [n for n in regs if whitelist.is_optional(n)]:
            regs.pop(name)                                                  # 可选的宽口径条目(20261216)也没导:不影响推断
    sh = _gate_suggest(tmp_path, monkeypatch, stopped_at_20261204)
    assert sh["suggest"] == ["scripts-delta-20261208.sql", "scripts-delta-20261211.sql", "scripts-delta-20261222.sql"]
    assert len(sh["optional_missing"]) == 20 and "scripts-delta-20261216.sql" in sh["optional_note"]


def test_a_body_no_delta_explains_asks_for_the_export_instead_of_guessing(tmp_path, monkeypatch):
    """推断不出就不猜:多列一份已经导过、带 INSERT 的增量,重导会插出重名记录。"""
    def hand_edited(regs, deltas):
        regs["lockwait.pairs"][1] = "0" * 32
    sh = _gate_suggest(tmp_path, monkeypatch, hand_edited)
    assert sh["suggest"] is None and "lockwait.pairs" in sh["suggest_reason"] and "对不上" in sh["suggest_reason"]
    assert sh["align"] == "", "旧包没带对齐 SQL:照旧请现场导出交给我方核对"


def test_when_the_target_ships_the_align_sql_the_gate_says_to_run_it_instead_of_sending_an_export(tmp_path, monkeypatch):
    """推断不出导到哪一份(2026-11-30):目标包带 scripts-align.sql 就请现场执行它,第二部分点名补哪几条,不再一来一回核对。"""
    def hand_edited_and_one_missing(regs, deltas):
        regs["lockwait.pairs"][1] = "0" * 32
        regs.pop("sqltune.plan_yaml")
    logs = []
    sh = _gate_suggest(tmp_path, monkeypatch, hand_edited_and_one_missing, align="scripts-align.sql", logs=logs)
    assert sh["suggest"] is None and "scripts-align.sql" in sh["align"]
    assert "第二部分(补登记)只执行这 1 条:sqltune.plan_yaml" in sh["align"]
    said = [t for t in logs if t.startswith("推断不出")]
    assert said and "scripts-align.sql" in said[0] and "请把白名单导出交给我方核对" not in said[0]


def test_unimported_optional_entries_do_not_block_the_gate(tmp_path, monkeypatch):
    """v1.7.1 宽口径条目(adhoc.*)可选导入:必须的都登记齐了、只缺可选条目时关卡直接通过,单列一句在哪份增量里。"""
    delivery = _ROOT / "docs" / "delivery"
    exp = whitelist.parse_dml((delivery / "scripts.sql").read_text(encoding="utf-8"))
    rel = {"whitelist": {"scripts": whitelist.to_json(exp), "deltas": whitelist.deltas_from_dir(delivery)}}
    monkeypatch.setattr(steps, "_pkg", lambda ctx: Package(tag="t", root=tmp_path, release=rel))
    required = [s for s in exp.values() if not whitelist.is_optional(s.name)]
    rows = ["script_name,content_md5,parameter_config,is_valid"] + [
        '%s,%s,"%s",1' % (s.name, s.md5, str([{"key": k, "type": t} for k, t in s.params]).replace("'", '""'))
        for s in required]
    store, eng = _engine(tmp_path, {"whitelist": steps.step_whitelist})
    store.kv_set("whitelist.export", "\n".join(rows) + "\n")
    rid = eng.start("upgrade", "v3", "v4", [{"id": "whitelist", "subs": ["a", "b", "c", "d"]}], {"to_tag": "t"}, None)
    eng.wait()
    assert store.run(rid)["status"] == "done", "只缺可选条目不阻断"
    sh = store.kv_get("run:%d" % rid)["whitelist"]
    assert sh["required"] == len(required) == len(exp) - 20 and not sh["problems"]
    assert sh["counts"]["optional"] == 20 and sh["counts"]["missing"] == 0
    assert sh["optional_note"].startswith("可选条目未导入 20 条") and "可按需导入 scripts-delta-20261216.sql" in sh["optional_note"]
    logs = [l["text"] for l in store.logs(rid, step="whitelist")]
    assert any(l == sh["optional_note"] for l in logs) and any(l.startswith("核对通过:%d 条" % len(required)) for l in logs)
