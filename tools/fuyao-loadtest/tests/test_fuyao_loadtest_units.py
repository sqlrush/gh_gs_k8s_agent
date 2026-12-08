"""tools/fuyao-loadtest:压测脚本的单测,外加一轮小规模端到端(真网关代码 + harness_fuyao.py 的替身)。

端到端:容量 6、只给 8 个人预置 grmp-token,压 10 人 → 成功 6、满员排队超时 2、未开通 2;
再用 status / cleanup 把沙箱清干净。kubectl 相关的路径用假 Kubectl 记下调用,不连集群。
"""
import argparse
import importlib.util
import json
import pathlib
import secrets
import threading

import pytest

HERE = pathlib.Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, str(HERE / file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lt = _load("fuyao_loadtest", "fuyao_loadtest.py")
hz = _load("harness_fuyao", "harness_fuyao.py")


def _resp(status, body=b"", headers=None):
    return lt.Resp(status, headers or {}, body, 0.0, 0.0)


def _waiting(text):
    return json.dumps({"reason": "waiting", "error": text}, ensure_ascii=False).encode("utf-8")


# -- 应答分类:按 gateway/server.py 的应答写 ---------------------------------------------------------

def test_classify_follows_the_gateway_answers():
    assert lt.classify(_resp(200)) == ("200", lt.OK)
    assert lt.classify(_resp(403)) == ("403", lt.AUTH)
    assert lt.classify(_resp(503, _waiting("当前使用人数已满,已为您排队:有人空出来就会自动进入。"))) == ("503满", None)
    assert lt.classify(_resp(503, _waiting("正在为您准备环境,马上就好。"))) == ("503备", None)
    assert lt.classify(_resp(503, "您的环境尚未开通,请联系管理员为您开通后再登录。".encode())) == ("503未开通", lt.NOT_OPENED)
    assert lt.classify(_resp(503, b'{"reason": "not_active"}')) == ("503停", None)
    assert lt.classify(_resp(502, "环境准备失败,请联系管理员。".encode())) == ("502", None), "502 重试,不当终态"
    assert lt.classify(_resp(504)) == ("504", None)
    assert lt.classify(_resp(404)) == ("404", lt.OTHER)


def test_retry_wait_honours_retry_after_unless_overridden():
    opts = argparse.Namespace(retry_wait=None)
    assert lt.retry_wait(_resp(503, headers={"retry-after": "30"}), opts) == 30.0
    assert lt.retry_wait(_resp(503, headers={"retry-after": "0"}), opts) == 1.0, "至少隔 1 秒"
    assert lt.retry_wait(_resp(503), opts) == 5.0
    assert lt.retry_wait(_resp(503, headers={"retry-after": "30"}), argparse.Namespace(retry_wait=2.0)) == 2.0


def test_timeout_outcome_names_what_the_user_was_stuck_on():
    assert lt.timeout_outcome("503满") == lt.FULL
    assert lt.timeout_outcome("503备") == lt.PREPARING
    assert lt.timeout_outcome("502") == lt.PREP_FAIL
    assert lt.timeout_outcome("504") == lt.PREP_FAIL
    assert lt.timeout_outcome("读超时") == lt.CONN


def test_trail_is_run_length_compressed():
    assert lt.compress(["503备", "503满", "503满", "503满", "200"]) == "503备 > 503满×3 > 200"
    assert lt.compress([]) == ""


def test_percentiles_use_nearest_rank():
    xs = list(range(1, 101))
    assert (lt.pct(xs, 50), lt.pct(xs, 90), lt.pct(xs, 99)) == (50, 90, 99)
    assert lt.pct([], 50) is None
    assert lt.dist([None, 0.5, 1.5], scale=1000, nd=0) == {"p50": 500, "p90": 1500, "p99": 1500, "max": 1500, "n": 2}


# -- 工号与前缀:不能误伤真实工号 ---------------------------------------------------------------------

def test_user_ids_are_zero_padded_and_valid_for_the_gateway():
    ids = lt.user_ids("loadtest-", 1, 200)
    assert (ids[0], ids[-1], len(ids)) == ("loadtest-001", "loadtest-200", 200)
    assert lt.user_ids("lt-", 999, 2) == ["lt-0999", "lt-1000"]
    assert all(lt.USER_ID_RE.match(u) for u in ids)


@pytest.mark.parametrize("prefix,ok", [("loadtest-", True), ("lt-", True), ("u", False), ("lt", False),
                                       ("LT-", False), ("1lt-", False), ("lt_-", False)])
def test_prefix_must_start_with_a_letter_and_end_with_a_dash(prefix, ok):
    assert bool(lt.PREFIX_RE.match(prefix)) is ok


# -- prepare / cleanup 的 kubectl 部分(假 Kubectl) ---------------------------------------------------

class FakeKubectl:
    def __init__(self, existing=(), labelled=()):
        self.existing, self.labelled, self.calls = set(existing), set(labelled), []

    def names(self, kind, selector=""):
        return set(self.labelled) if selector else set(self.existing)

    def run(self, args, stdin=None):
        self.calls.append(("run", list(args), json.loads(stdin) if stdin else None))
        return ""

    def delete(self, kind, names):
        self.calls.append(("delete", kind, list(names)))


def _opts(**kw):
    base = dict(prefix="loadtest-", namespace="gaussdb-agent", yes=True, keep_secrets=False, purge_nas=False,
                secrets_only=False, nas_root="/nas", statesvc="deploy/statesvc")
    return argparse.Namespace(**dict(base, **kw))


def test_prepare_creates_only_missing_secrets_with_the_loadtest_label(monkeypatch):
    kc = FakeKubectl(existing={"grmp-token-loadtest-001", "grmp-token-u1234"}, labelled={"grmp-token-loadtest-001"})
    monkeypatch.setattr(lt, "Kubectl", lambda opts: kc)
    assert lt.cmd_prepare(_opts(), lt.user_ids("loadtest-", 1, 3)) == 0
    (_, args, doc), = kc.calls
    assert args == ["create", "-f", "-"]
    assert [i["metadata"]["name"] for i in doc["items"]] == ["grmp-token-loadtest-002", "grmp-token-loadtest-003"]
    assert doc["items"][0]["metadata"]["labels"] == {"gsdb-loadtest": "loadtest"}
    assert list(doc["items"][0]["stringData"]) == ["GRMP_AUTH_TOKEN"]


def test_prepare_refuses_to_overwrite_a_secret_it_did_not_create(monkeypatch):
    kc = FakeKubectl(existing={"grmp-token-loadtest-002"}, labelled=set())
    monkeypatch.setattr(lt, "Kubectl", lambda opts: kc)
    with pytest.raises(SystemExit):
        lt.cmd_prepare(_opts(), lt.user_ids("loadtest-", 1, 3))
    assert kc.calls == [], "撞名时什么都不建"


def test_cleanup_kube_deletes_labelled_tokens_pod_auth_and_optionally_nas():
    kc = FakeKubectl(labelled={"grmp-token-loadtest-001", "grmp-token-loadtest-002"})
    lt.cleanup_kube(_opts(purge_nas=True), kc, ["loadtest-001", "loadtest-002"])
    assert kc.calls[0] == ("delete", "secrets", ["grmp-token-loadtest-001", "grmp-token-loadtest-002"])
    assert kc.calls[1] == ("delete", "secrets", ["pod-auth-loadtest-001", "pod-auth-loadtest-002"])
    assert kc.calls[2][1] == ["exec", "deploy/statesvc", "--", "rm", "-rf", "--",
                              "/nas/users/loadtest-001", "/nas/users/loadtest-002"]


def test_keep_secrets_with_purge_nas_still_purges_nas():
    kc = FakeKubectl()
    lt.cleanup_kube(_opts(keep_secrets=True, purge_nas=True), kc, ["loadtest-001"])
    assert [c[0] for c in kc.calls] == ["run"], "只删 NAS 目录,不删 Secret"


# -- 压测 Pod 清单与网关清单对得上 -------------------------------------------------------------------

def test_loadtest_pod_reads_the_gateway_secrets_and_is_not_selected_by_the_gateway_service():
    yaml = pytest.importorskip("yaml")
    pod = yaml.safe_load((HERE / "loadtest-pod.yaml").read_text(encoding="utf-8"))
    gw_docs = [d for d in yaml.safe_load_all((ROOT / "k8s" / "base" / "gateway.yaml").read_text(encoding="utf-8")) if d]
    svc = next(d for d in gw_docs if d["kind"] == "Service" and d["metadata"]["name"] == "gateway")
    dep = next(d for d in gw_docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "gateway")
    labels = pod["metadata"]["labels"]
    assert any(labels.get(k) != v for k, v in svc["spec"]["selector"].items()), "压测 Pod 不能被网关 Service 选中"
    gw_env = dep["spec"]["template"]["spec"]["containers"][0]["env"]
    gw_refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in gw_env if "secretKeyRef" in (e.get("valueFrom") or {})}
    lt_refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in pod["spec"]["containers"][0]["env"]
               if "secretKeyRef" in (e.get("valueFrom") or {})}
    for ours, theirs in (("GSDB_LT_TRUST_SECRET", "GATEWAY_TRUST_SECRET"),
                         ("GSDB_LT_ADMIN_TOKEN", "GATEWAY_ADMIN_TOKEN"),
                         ("GSDB_LT_FUYAO_API_KEY", "GATEWAY_FUYAO_API_KEY")):
        assert (lt_refs[ours]["name"], lt_refs[ours]["key"]) == (gw_refs[theirs]["name"], gw_refs[theirs]["key"])
    # 逐台计时取沙箱地址用的平台地址:与网关读同一个配置项
    cm = lambda c: {e["name"]: e["valueFrom"]["configMapKeyRef"] for e in c["env"]      # noqa: E731
                    if "configMapKeyRef" in (e.get("valueFrom") or {})}
    gw_cm, lt_cm = cm(dep["spec"]["template"]["spec"]["containers"][0]), cm(pod["spec"]["containers"][0])
    assert (lt_cm["GSDB_LT_FUYAO_API"]["name"], lt_cm["GSDB_LT_FUYAO_API"]["key"]) == \
        (gw_cm["GATEWAY_FUYAO_API"]["name"], gw_cm["GATEWAY_FUYAO_API"]["key"])
    env = {e["name"]: e.get("value") for e in pod["spec"]["containers"][0]["env"]}
    assert env["GSDB_LT_GATEWAY"] == "http://%s.%s.svc" % (svc["metadata"]["name"], svc["metadata"]["namespace"])
    assert svc["spec"]["ports"][0]["port"] == 80


# -- 端到端:真网关代码 + 替身 -----------------------------------------------------------------------

@pytest.fixture()
def gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_LT_TRUST_SECRET", secrets.token_hex(16))
    monkeypatch.setenv("GSDB_LT_ADMIN_TOKEN", secrets.token_hex(16))
    args = argparse.Namespace(repo=str(ROOT), port=0, capacity=6, grmp_users=8, create_delay="0,0.05",
                              launch_delay="0.1,0.3", log=str(tmp_path / "harness.log"), gateway_backlog=0,
                              boot_delay="0,0", loopback_vms=False, vm_envd_port=0, vm_opencode_port=0)
    httpd, fake = hz.build(args, lambda m: None)
    # 网关代码里 ThreadingHTTPServer 的监听队列是默认的 5:并发建连一多,macOS 直接回 RST、Linux 丢包重传
    # (压测手册附录的实测)。这里测的是压测脚本本身,把队列放大,免得结果随平台抖动。
    httpd.socket.listen(128)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    fake.close()


def test_run_then_status_then_cleanup_against_the_real_gateway(gateway, tmp_path, capsys):
    out = tmp_path / "out"
    code = lt.main(["run", "--gateway", gateway, "--users", "10", "--deadline", "3", "--retry-wait", "0.5",
                    "--poll", "1", "--yes", "--out", str(out)])
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["outcomes"] == {lt.OK: 6, lt.FULL: 2, lt.NOT_OPENED: 2}
    assert code == 1, "没有全部成功,退出码非 0"
    rows = (out / "users.csv").read_text(encoding="utf-8-sig").splitlines()
    assert len(rows) == 11 and rows[0].startswith("user,outcome,")
    # 逐台计时:没给平台地址时只记平台状态,成功的 6 台都有「请求送达 + 平台建沙箱」等步骤
    steps = summary["steps"]
    assert steps["sandboxes"] == 6 and steps["slowest"]
    assert (out / "trace.csv").read_text(encoding="utf-8-sig").count("\n") == 7

    capsys.readouterr()
    assert lt.main(["status", "--gateway", gateway]) == 0
    assert "6 台" in capsys.readouterr().out
    assert lt.main(["cleanup", "--gateway", gateway, "--users", "10", "--keep-secrets", "--yes"]) == 0
    assert lt.main(["status", "--gateway", gateway]) == 0
    assert "0 台" in capsys.readouterr().out


def test_a_wrong_trust_secret_is_reported_as_an_identity_failure(gateway, tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_LT_TRUST_SECRET", "not-the-right-secret")
    lt.main(["run", "--gateway", gateway, "--users", "2", "--yes", "--poll", "1", "--out", str(tmp_path / "o")])
    summary = json.loads((tmp_path / "o" / "summary.json").read_text(encoding="utf-8"))
    assert summary["outcomes"] == {lt.AUTH: 2}
