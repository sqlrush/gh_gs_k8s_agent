"""巡检镜像(v1.7.0)在构建、打包、冒烟脚本里的约定:镜像清单只有一份(scripts/images.sh),冒烟覆盖触发接口五步。"""
import pathlib
import re
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
IMAGES = (_ROOT / "scripts" / "images.sh").read_text(encoding="utf-8")
DOCKERFILE = (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
SMOKE = (_ROOT / "scripts" / "smoke-image.sh").read_text(encoding="utf-8")


def _listed(name):
    m = re.search(r'^%s="([^"]*)"$' % name, IMAGES, re.M)
    assert m, "scripts/images.sh 里没有 %s" % name
    return m.group(1).split()


def test_every_target_in_the_list_is_a_stage_of_the_dockerfile():
    stages = set(re.findall(r"^FROM \S+ AS (\S+)", DOCKERFILE, re.M))
    targets = _listed("GSDB_TARGETS")
    assert "inspect" in targets
    assert set(targets) <= stages, sorted(set(targets) - stages)


def test_every_standalone_image_has_its_dockerfile():
    for name in _listed("GSDB_STANDALONE"):
        assert (_ROOT / "docker" / ("Dockerfile." + name)).is_file(), name


@pytest.mark.parametrize("script", ["build-images.sh", "package-images.sh"])
def test_build_and_package_read_the_same_list(script):
    text = (_ROOT / "scripts" / script).read_text(encoding="utf-8")
    assert re.search(r'^\s*\. "\$HERE/scripts/images\.sh"', text, re.M), "%s 要 source scripts/images.sh" % script
    assert "$GSDB_TARGETS" in text and "$GSDB_STANDALONE" in text
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "gaussdb-agent-inspect" not in code, "镜像名不在脚本里写死(注释里列出来给人看可以)"


def test_the_image_list_is_plain_shell():
    subprocess.run(["bash", "-n", str(_ROOT / "scripts" / "images.sh")], check=True)
    out = subprocess.run(["bash", "-c", '. "$1"; echo "$GSDB_TARGETS|$GSDB_STANDALONE"', "_",
                          str(_ROOT / "scripts" / "images.sh")], check=True, capture_output=True, text=True).stdout
    assert out.strip() == "%s|%s" % (" ".join(_listed("GSDB_TARGETS")), " ".join(_listed("GSDB_STANDALONE")))


# ---- 冒烟:巡检段 -----------------------------------------------------------------------------------------------

def _inspect_section():
    m = re.search(r"^# 8 巡检镜像.*?(?=^echo \"== 汇总)", SMOKE, re.M | re.S)
    assert m, "smoke-image.sh 里没有巡检段"
    return m.group(0)


def test_the_smoke_script_parses():
    subprocess.run(["bash", "-n", str(_ROOT / "scripts" / "smoke-image.sh")], check=True)


def test_the_smoke_runs_the_inspect_image_like_the_cluster_does():
    body = _inspect_section()
    assert "IN=gaussdb-agent-inspect:$TAG" in SMOKE
    assert '"${RO[@]}"' in body and "--tmpfs /var/lib/gsdb" in body, "与清单一样只读根文件系统,工作目录可写"
    assert '-v "$NAS/inspect:/nas/inspect"' in body
    assert "smoke-in" in re.search(r"^cleanup\(\)\{.*\}$", SMOKE, re.M).group(0), "退出时清掉巡检容器"


@pytest.mark.parametrize("contract", [
    '"$IGW/session")',                       # 建会话
    '"$IGW/session/$SID/prompt_async")',     # 发起巡检
    '"$IGW/session/$SID/message"',           # 轮询、取结果
    '-X DELETE "$IGW/session/$SID")',        # 删会话
])
def test_the_smoke_covers_the_five_step_contract(contract):
    assert contract in _inspect_section()


@pytest.mark.parametrize("guard", ["code=401", "127.0.0.1:15196", "/session/$SID/shell", "code=404",
                                   '\\"agent\\":\\"inspector\\"', "inspect-report/v1", "report.md"])
def test_the_smoke_checks_the_filter_and_the_nas_output(guard):
    assert guard in _inspect_section()


def test_the_smoke_password_is_generated_per_run_not_written_down():
    body = _inspect_section()
    assert re.search(r"^IPW=\$\(python3 -c 'import secrets;", body, re.M)
    assert not re.search(r"OPENCODE_SERVER_PASSWORD=['\"]?[A-Za-z0-9]", body)
