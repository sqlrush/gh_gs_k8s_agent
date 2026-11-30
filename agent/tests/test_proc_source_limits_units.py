"""取不到存储过程源码时按统一口径讲原因与开放条件(common/proc_source.py + common/limits.py,2026-11-30)。"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from common import proc_source  # noqa: E402

NAME, SCRIPT = "gmag.pkg.p", "proctune.source_adm"


def test_each_reason_maps_to_its_limit():
    keys = lambda reason, denied=False: [k for k, _ in proc_source.limit_items(reason, denied, NAME, SCRIPT)]  # noqa: E731
    assert keys("", True) == ["proc_source_denied"]
    assert keys("执行账号没有 ADM_SOURCE 的读权限(permission denied)") == ["proc_source_denied"]
    assert keys("本库是 M 兼容库,没有 ADM_SOURCE 视图(它只在 A 兼容库提供),pg_proc 取不到时没有别的兜底") == ["proc_source_no_adm"]
    assert keys("中间件里还没有登记这条脚本(按交付说明导入本版白名单增量后可用)") == ["script_unregistered"]
    assert keys("agent诊断脚本执行失败") == ["opaque_failure"]
    assert keys("") == [] and keys("别的原因") == []


def test_a_too_long_package_body_is_explained_and_asks_for_the_source():
    out = proc_source.too_long_report(proc_source.TooLong(NAME, 20000))
    assert out.startswith("# 存储过程源码取不全:gmag.pkg.p") and "超过 20000 行" in out
    assert "请 DBA 导出" in out and "## 限制说明" in out
    assert isinstance(proc_source.TooLong(NAME), ValueError), "老的 except ValueError 照样接得住"


def test_an_empty_body_gets_a_limit_and_a_real_body_does_not():
    note = "pg_proc 里这个过程的源码为空;ADM_SOURCE 也取不到(执行账号没有 ADM_SOURCE 的读权限(42501))"
    out = proc_source.empty_body_limits("", note, NAME, SCRIPT)
    assert "## 限制说明" in out and "ADM_SOURCE 的读权限" in out and "gmag.pkg.p" in out
    assert proc_source.empty_body_limits("BEGIN NULL; END", note, NAME, SCRIPT) == ""
    assert "proc_source_denied" not in proc_source.empty_body_limits("", "", NAME, SCRIPT), "渲染后的文字,不是键名"
