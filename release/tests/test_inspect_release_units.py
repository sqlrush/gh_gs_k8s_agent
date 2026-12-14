"""发版台随巡检(v1.7.0)的改动:镜像清单按清单现算、巡检的网络策略与 Secret、知识库标准包 Job 按名字认。"""
from __future__ import annotations

import copy
import pathlib
import re
import sys

import pytest
import yaml

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))

from release import app, render as rd, steps  # noqa: E402
from release.engine import StepFailed  # noqa: E402
from release.kube import Result  # noqa: E402

K8S = _ROOT / "k8s"
INSPECT = "inspect-policy"
REAL_GRMP = {"cidrs": ["10.20.0.5/32"], "ports": [8080]}
REAL_MODEL = {"cidrs": ["10.30.0.0/24"], "ports": [443]}


def _base():
    return copy.deepcopy(rd.load_base(K8S))


def _policy(docs, name):
    return next(d["spec"] for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == name)


def _cidrs(rules, direction="egress"):
    return sorted(p["ipBlock"]["cidr"] for r in rules for p in r.get("to" if direction == "egress" else "from") or []
                  if "ipBlock" in p)


def _cluster_with_runtime_values():
    """升级到 1.7.0 那次的集群:runtime-policy 已按现场填好,还没有 inspect-policy。"""
    runtime = copy.deepcopy(_policy(_base(), "runtime-policy"))
    runtime["egress"] = [r for r in runtime["egress"] if not rd._external(r, "egress")] + [
        rd._net_rule(REAL_GRMP, "egress"), rd._net_rule(REAL_MODEL, "egress")]
    return {"runtime-policy": runtime}


# ---- 巡检的网络策略 ------------------------------------------------------------------------------------------------

def test_upgrading_to_1_7_copies_the_runtime_egress_instead_of_stopping_at_the_placeholder():
    docs, cluster = _base(), _cluster_with_runtime_values()
    problems = rd.merge_netpols(docs, cluster, {}, fresh=False)
    assert not [p for p in problems if INSPECT in p], problems
    assert _cidrs(_policy(docs, INSPECT)["egress"]) == ["10.20.0.5/32", "10.30.0.0/24"]
    assert _policy(docs, INSPECT)["egress"] is not cluster["runtime-policy"]["egress"], "照抄要拷贝,不与来源共用对象"


def test_a_fresh_deploy_applies_the_middleware_and_model_fields_to_the_inspect_policy_too():
    docs = _base()
    problems = rd.merge_netpols(docs, {}, {"net.grmp": REAL_GRMP, "net.model": REAL_MODEL}, fresh=True)
    assert not [p for p in problems if INSPECT in p], problems
    assert _cidrs(_policy(docs, INSPECT)["egress"]) == ["10.20.0.5/32", "10.30.0.0/24"]
    assert _cidrs(_policy(docs, "runtime-policy")["egress"]) == ["10.20.0.5/32", "10.30.0.0/24"]


def test_a_fresh_deploy_without_addresses_reports_the_inspect_placeholder():
    problems = rd.merge_netpols(_base(), {}, {}, fresh=True)
    assert any(INSPECT in p and "中间件" in p for p in problems)
    assert any(INSPECT in p and "模型服务" in p for p in problems)


def test_an_upgrade_with_neither_policy_in_the_cluster_still_reports_the_placeholder():
    problems = rd.merge_netpols(_base(), {}, {}, fresh=False)
    assert any(INSPECT in p for p in problems), "没有可照抄的来源时不能悄悄放行占位网段"


def test_the_trigger_field_replaces_only_the_inspect_ingress():
    docs = _base()
    trigger = {"cidrs": ["10.40.1.0/28"], "ports": [4097]}
    rd.merge_netpols(docs, _cluster_with_runtime_values(), {"net.inspect_trigger": trigger}, fresh=False)
    ingress = _policy(docs, INSPECT)["ingress"]
    assert _cidrs(ingress, "ingress") == ["10.40.1.0/28"]
    assert [p["port"] for r in ingress for p in r.get("ports") or []] == [4097]
    assert "10.40.1.0/28" not in _cidrs(_policy(docs, "gateway-policy")["ingress"], "ingress")


def test_an_existing_inspect_policy_keeps_its_cluster_values():
    docs, cluster = _base(), _cluster_with_runtime_values()
    mine = copy.deepcopy(_policy(_base(), INSPECT))
    mine["egress"] = [r for r in mine["egress"] if not rd._external(r, "egress")] + [rd._net_rule(
        {"cidrs": ["10.50.0.9/32"], "ports": [8080]}, "egress")]
    cluster[INSPECT] = mine
    assert not [p for p in rd.merge_netpols(docs, cluster, {}, fresh=False) if INSPECT in p]
    assert _cidrs(_policy(docs, INSPECT)["egress"]) == ["10.50.0.9/32"], "集群里已有这条策略就用集群的,不再照抄 runtime"


# ---- 巡检入口还是样例网段:提醒、不阻断 ---------------------------------------------------------------------------

def _reminders(problems_and_docs):
    problems, docs = problems_and_docs
    return problems, rd.ingress_reminders(docs)


def _merged(cluster, cfg, fresh):
    docs = _base()
    return rd.merge_netpols(docs, cluster, cfg, fresh), docs


def test_a_placeholder_trigger_ingress_is_a_reminder_not_a_problem():
    problems, reminders = _reminders(_merged(_cluster_with_runtime_values(), {}, False))
    assert not [p for p in problems if INSPECT in p]
    assert len(reminders) == 1
    assert INSPECT in reminders[0] and rd.PLACEHOLDER in reminders[0]
    assert "只靠口令" in reminders[0] and "巡检触发方网段与端口" in reminders[0]


def test_no_reminder_once_the_trigger_range_is_filled_in_or_already_in_the_cluster():
    trigger = {"cidrs": ["10.40.1.0/28"], "ports": [4097]}
    _p, reminders = _reminders(_merged(_cluster_with_runtime_values(), {"net.inspect_trigger": trigger}, False))
    assert reminders == []
    cluster = _cluster_with_runtime_values()
    mine = copy.deepcopy(_policy(_base(), INSPECT))
    mine["ingress"] = [rd._net_rule(trigger, "ingress")]
    cluster[INSPECT] = mine
    _p, reminders = _reminders(_merged(cluster, {}, False))
    assert reminders == [], "集群里已改成现场网段:不再提醒"


def test_a_cluster_still_on_the_placeholder_is_reminded_on_every_release():
    cluster = _cluster_with_runtime_values()
    cluster[INSPECT] = copy.deepcopy(_policy(_base(), INSPECT))
    _p, reminders = _reminders(_merged(cluster, {}, False))
    assert len(reminders) == 1


def test_render_carries_reminders_separately_from_problems():
    cfg = {"net.grmp": REAL_GRMP, "net.model": REAL_MODEL, "net.model_kb": REAL_MODEL}
    out = rd.render(K8S, cfg, "agent-v1.7.0-oc1.18.27", {}, {}, [], [])
    assert not [p for p in out.problems if INSPECT in p or "入口" in p]
    assert [w for w in out.warnings if INSPECT in w] == out.warnings and len(out.warnings) == 1
    out = rd.render(K8S, dict(cfg, **{"net.inspect_trigger": {"cidrs": ["10.40.1.0/28"], "ports": [4097]}}),
                    "agent-v1.7.0-oc1.18.27", {}, {}, [], [])
    assert out.warnings == []


def test_the_config_step_logs_the_reminder_as_a_warning_and_goes_on(tmp_path, monkeypatch):
    from release.engine import Engine
    from release.package import Package
    from release.store import Store
    from release.tests import test_fuyao_mode_units as fy

    cms, nps = fy._fy_cluster()
    nps = {k: v for k, v in nps.items() if k != INSPECT}         # 升级到 1.7.0 那次:集群里还没有巡检的策略
    kube = fy.FyKube(cms=cms)
    kube.list = lambda kind, selector="", namespaced=True: [{"metadata": {"name": n}, "spec": s} for n, s in nps.items()] \
        if kind == "networkpolicy" else []
    monkeypatch.setattr(steps, "_pkg", lambda ctx: Package(tag=fy.TAG, root=tmp_path, files={}))
    monkeypatch.setattr(steps, "_extract_k8s", lambda pkg, dest: K8S)
    store = Store(tmp_path / "e.db")
    store.save_config({"registry.prefix": fy.REG})
    svc = steps.Services(store=store, kube=kube, releases=tmp_path, state=tmp_path)
    eng = Engine(store, {"config": steps.step_config}, services={"svc": svc}, sleep=lambda _s: None, poll_s=0.01)
    meta = {"kind": "upgrade", "to_v": "agent-v1.5.0", "to_tag": fy.TAG, "mode": "fuyao", "required": fy.REQ}
    rid = eng.start("upgrade", "agent-v1.4.14", "agent-v1.5.0", [{"id": "config", "subs": list("abcde")}], meta, None)
    eng.wait()
    assert store.run(rid)["status"] == "done", store.run(rid)["error"]
    warned = [x for x in store.logs(rid, 0) if INSPECT in x["text"] and "样例值" in x["text"]]
    assert len(warned) == 1 and warned[0]["level"] == "w" and warned[0]["text"].startswith("提醒:")


def test_the_console_offers_the_trigger_field():
    assert app.FIELDS["net.inspect_trigger"] == (dict, None)
    js = (_ROOT / "release" / "web" / "app.js").read_text(encoding="utf-8")
    assert '["net.inspect_trigger", ' in js


# ---- 镜像清单:按清单现算,不写死 ------------------------------------------------------------------------------------

def _shell_list(name):
    text = (_ROOT / "scripts" / "images.sh").read_text(encoding="utf-8")
    return re.search(r'^%s="([^"]*)"' % name, text, re.M).group(1).split()


def test_every_image_the_manifests_use_is_built_and_packaged():
    repos = rd.image_repos(_base())
    assert "gaussdb-agent-inspect" in repos
    built = {"gaussdb-agent-" + t for t in _shell_list("GSDB_TARGETS") + _shell_list("GSDB_STANDALONE") + ["kbstd"]}
    assert set(repos) <= built, sorted(set(repos) - built)


def test_image_repos_ignores_registry_prefix_digests_and_foreign_images():
    docs = [{"kind": "Deployment", "spec": {"template": {"spec": {
        "initContainers": [{"name": "i", "image": "reg.x/ns/gaussdb-agent-inspect:t@sha256:" + "a" * 64}],
        "containers": [{"name": "c", "image": "gaussdb-agent-runtime:t"}, {"name": "x", "image": "busybox:1"}]}}}},
        {"kind": "CronJob", "spec": {"jobTemplate": {"spec": {"template": {"spec": {
            "containers": [{"name": "c", "image": "gaussdb-agent-runtime:t"}]}}}}}}]
    assert rd.image_repos(docs) == ["gaussdb-agent-inspect", "gaussdb-agent-runtime"]


def test_missing_images_names_what_the_package_lacks():
    docs = _base()
    pins = {r: "sha256:" + "b" * 64 for r in rd.image_repos(docs) if r != "gaussdb-agent-inspect"}
    problems = steps.missing_images(docs, pins)
    assert len(problems) == 1 and "gaussdb-agent-inspect" in problems[0]
    assert steps.missing_images(docs, dict(pins, **{"gaussdb-agent-inspect": "sha256:" + "c" * 64})) == []
    assert steps.missing_images(docs, {}) == [], "预载模式没有 digest 可对,不核对"


# ---- 巡检要的 Secret 与 ConfigMap ----------------------------------------------------------------------------------

class SecretKube:
    namespace = "gaussdb-agent"

    def __init__(self, existing=()):
        self.existing, self.applied = set(existing), {}

    def get(self, kind, name, namespaced=True):
        return {"metadata": {"name": name}} if kind == "secret" and name in self.existing else None

    def apply_secret(self, name, data, labels=None):
        self.applied[name] = dict(data)


class LogCtx:
    def __init__(self):
        self.lines = []

    def log(self, text, level=""):
        self.lines.append((level, text))


def test_a_missing_trigger_password_is_generated_and_never_logged():
    kube, ctx = SecretKube(), LogCtx()
    steps.ensure_secrets(kube, ctx)
    value = kube.applied["inspect-auth"]["OPENCODE_SERVER_PASSWORD"]
    assert re.fullmatch(r"[0-9a-f]{48}", value)
    assert "grmp-token-inspect" not in kube.applied, "中间件令牌由现场申请,发版台不编"
    assert all(value not in text for _lvl, text in ctx.lines)
    assert any("grmp-token-inspect" in text and lvl == "w" for lvl, text in ctx.lines)


def test_existing_secrets_are_left_alone():
    kube, ctx = SecretKube({"inspect-auth", "grmp-token-inspect"}), LogCtx()
    steps.ensure_secrets(kube, ctx)
    assert kube.applied == {} and ctx.lines == []


def test_every_secret_the_inspect_pod_references_is_ensured_or_optional():
    dep = next(d for d in _base() if d["kind"] == "Deployment" and d["metadata"]["name"] == "inspect")
    ensured = {name for name, _key, _how in steps.ENSURED_SECRETS}
    for c in dep["spec"]["template"]["spec"]["containers"]:
        for env in c.get("env") or []:
            ref = (env.get("valueFrom") or {}).get("secretKeyRef")
            if ref and ref["name"] in ensured:
                assert ref.get("optional") is True, "%s 没建时 Pod 也要能起来(入口脚本说清原因)" % ref["name"]


def test_the_inspect_configmap_is_read_from_the_cluster_before_rendering():
    assert "inspect-config" in steps.CLUSTER_CONFIGMAPS

    class CmKube:
        namespace = "gaussdb-agent"

        def get(self, kind, name, namespaced=True):
            return {"data": {"INSPECT_SESSION_RETAIN_DAYS": "30"}} if (kind, name) == ("configmap", "inspect-config") else None

        def list(self, kind, selector="", namespaced=True):
            return []

    cms, _nps, _existing = steps._cluster_state(CmKube())
    assert cms == {"inspect-config": {"INSPECT_SESSION_RETAIN_DAYS": "30"}}


# ---- 知识库标准包 Job:按标签与名字认,不取第一个 Job --------------------------------------------------------------

def _job(name, app_label="gaussdb-kbstd"):
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": {"app": app_label}},
            "spec": {"template": {"spec": {"containers": [{"name": "install", "image": "gaussdb-agent-kbstd:t"}]}}}}


def test_the_kbstd_job_is_found_by_label_and_name_not_by_position():
    docs = [_job("other-migrate", "gaussdb-agent"), {"kind": "ConfigMap", "metadata": {"name": "x"}}, _job("kbstd-install-v1-7-0")]
    assert steps.kbstd_job(docs)["metadata"]["name"] == "kbstd-install-v1-7-0"


@pytest.mark.parametrize("docs, why", [
    ([_job("other-migrate", "gaussdb-agent")], "没有"),
    ([_job("kbstd-install-a"), _job("kbstd-install-b")], "2 个"),
    ([_job("not-kbstd")], "没有"),
])
def test_no_or_several_kbstd_jobs_stop_the_step(docs, why):
    with pytest.raises(StepFailed, match=why):
        steps.kbstd_job(docs)


def test_step_kbstd_applies_only_the_kbstd_job(tmp_path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(yaml.safe_dump_all([_job("other-migrate", "gaussdb-agent"), _job("kbstd-install-v1-7-0")]),
                        encoding="utf-8")

    class Kube:
        namespace = "gaussdb-agent"

        def __init__(self):
            self.applied, self.waited = [], []

        def get(self, kind, name, namespaced=True):
            return None

        def apply(self, manifest):
            self.applied += [d["metadata"]["name"] for d in yaml.safe_load_all(manifest)]

        def run(self, args, **kw):
            self.waited.append(args[2])
            return Result(0, "", "")

        def logs(self, target, container="", tail=200):
            return "[installed] 标准知识库"

        def list(self, kind, selector="", namespaced=True):
            return []

    class Ctx:
        def __init__(self, kube):
            self.services = {"svc": steps.Services(store=None, kube=kube, releases=tmp_path, state=tmp_path)}

        def shared(self):
            return {"rendered": str(rendered)}

        def log(self, text, level=""):
            pass

        def sub(self, k, st, note=None):
            pass

        def detail(self, text):
            pass

    kube = Kube()
    steps.step_kbstd(Ctx(kube))
    assert kube.applied == ["kbstd-install-v1-7-0"]
    assert kube.waited == ["job/kbstd-install-v1-7-0"]
