"""时间类参数下发前补秒(v1.6.1 回放评测 MEM-4)。

中间件对 DateTime 参数只认 yyyy-MM-dd HH:mm:ss。用户、模型给的时间常常只到分钟(「2026-12-09 09:19」)或带 T,
原样传过去整条脚本被拒(首诊里的 diag.sql_plan_drift 就这样丢过)。规整放在参数下发这一层,直连与中间件两条路径都覆盖,
但**范围从严**:只动登记类型为 DateTime 的参数,且值整串恰好是「YYYY-MM-DD HH:MM」(可用 T 分隔)时才补 :00;
其他类型、其他写法(已带秒、带毫秒、带时区……)一律原样,合法性仍由 DateTime 校验去拦。
"""
import sys
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp.client import GrmpClient  # noqa: E402
from common.grmp.params import to_param_value, to_typed_param_value  # noqa: E402
from common.grmp.placeholder import ParamDef, ParamError, validate_value  # noqa: E402
from common.grmp.runner import DirectRunner  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402


@pytest.mark.parametrize("ptype", ["DateTime", "DATETIME", "datetime"])
@pytest.mark.parametrize("raw, want", [("2026-12-09 09:19", "2026-12-09 09:19:00"),
                                       ("2026-12-09T09:19", "2026-12-09 09:19:00")])
def test_minute_precision_datetime_params_get_seconds(ptype, raw, want):
    assert to_typed_param_value(raw, ptype) == want


@pytest.mark.parametrize("raw", ["2026-12-09 09:19:07", "2026-12-09T09:19:07", "2026-12-09 09:19:07.123",
                                 "2026-12-09 09:19+08:00", "2026-12-09 09:19:07+08:00", "2026-12-09 09:19Z",
                                 " 2026-12-09 09:19", "2026-12-09 09:19 ", "09:19", "2026-12-09", ""])
def test_other_datetime_spellings_pass_through_untouched(raw):
    assert to_typed_param_value(raw, "DateTime") == raw


@pytest.mark.parametrize("ptype", ["String", "STRING", "Integer", "Timestamp", "", None])
def test_time_like_values_of_non_datetime_params_are_untouched(ptype):
    assert to_typed_param_value("2026-12-09 09:19", ptype) == "2026-12-09 09:19"


def test_numbers_and_empty_strings_are_untouched():
    assert to_typed_param_value(10, "Integer") == "10"
    assert to_typed_param_value(True, "Boolean") == "true"
    assert to_typed_param_value("", "DateTime") == ""
    assert to_typed_param_value("", "String") == ""


def test_the_untyped_converter_still_passes_strings_through():
    assert to_param_value("2026-12-09 09:19") == "2026-12-09 09:19"


def test_the_normalized_value_passes_the_datetime_check_the_raw_one_fails():
    settings = Settings()
    with pytest.raises(ParamError):
        validate_value("DATETIME", "2026-12-09 09:19", settings)
    validate_value("DATETIME", to_typed_param_value("2026-12-09 09:19", "DateTime"), settings)


# ---------------------------------------------------------------- 中间件路径:类型取自接口一的命令清单

LIST = {"code": "0", "hasNextPage": False, "result": {"hasNextPage": False, "list": [
    {"cmd_name": "diag.sql_plan_drift", "id": "id-1", "param": [
        {"param_name": "begin_time", "data_type": "DateTime", "required": True, "description": ""},
        {"param_name": "note", "data_type": "String", "required": True, "description": ""},
        {"param_name": "limit", "data_type": "Integer", "required": True, "description": ""}]}]}}
INVOKE_OK = {"status": "finished", "result": {"type": "array", "data": [{"a": "1"}]}}


def test_middleware_path_adds_seconds_only_to_datetime_params(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    calls = []

    def post(self, path, payload):
        calls.append(payload)
        return LIST if len(calls) == 1 else INVOKE_OK
    monkeypatch.setattr(GrmpClient, "_post", post)
    client = GrmpClient("http://grmp.example:8080", token="t", data_ip="10.0.0.5", timeout=1)
    client.invoke("diag.sql_plan_drift", {"begin_time": "2026-12-09 09:19", "note": "2026-12-09 09:19", "limit": 15})
    sent = {p["param_name"]: p["param_value"] for p in calls[-1]["param"]}
    assert sent == {"begin_time": "2026-12-09 09:19:00", "note": "2026-12-09 09:19", "limit": "15"}
    assert len(calls) == 2, "不多调中间件"


def _fake_middleware(monkeypatch, tmp_path, listing):
    """按载荷区分接口一(带 offset)与接口二;返回记录下来的全部载荷。"""
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    calls = []

    def post(self, path, payload):
        calls.append(payload)
        return listing if "offset" in payload else INVOKE_OK
    monkeypatch.setattr(GrmpClient, "_post", post)
    return calls


def test_middleware_path_reloads_the_list_after_invalidate_cache_before_reading_types(monkeypatch, tmp_path):
    """_invoke_once 先 resolve_id(必要时拉接口一)再读类型:清单刚失效也照样补秒。"""
    calls = _fake_middleware(monkeypatch, tmp_path, LIST)
    client = GrmpClient("http://grmp.example:8080", token="t", data_ip="10.0.0.5", timeout=1)
    client.invoke("diag.sql_plan_drift", {"begin_time": "2026-12-09 09:19"})
    client.invalidate_cache()
    client.invoke("diag.sql_plan_drift", {"begin_time": "2026-12-09 09:20"})
    lists = [c for c in calls if "offset" in c]
    sent = [{p["param_name"]: p["param_value"] for p in c["param"]} for c in calls if "param" in c]
    assert len(lists) == 2, "失效后重新拉了一次清单"
    assert sent == [{"begin_time": "2026-12-09 09:19:00"}, {"begin_time": "2026-12-09 09:20:00"}]


def test_middleware_path_passes_through_when_the_type_is_unknown(monkeypatch, tmp_path):
    """类型查不到(清单没登记 data_type、或没登记这个参数)时原样下发,不补秒,合法性交给中间件校验。"""
    listing = {"code": "0", "hasNextPage": False, "result": {"hasNextPage": False, "list": [
        {"cmd_name": "diag.sql_plan_drift", "id": "id-1", "param": [
            {"param_name": "begin_time", "required": True, "description": ""}]}]}}
    calls = _fake_middleware(monkeypatch, tmp_path, listing)
    client = GrmpClient("http://grmp.example:8080", token="t", data_ip="10.0.0.5", timeout=1)
    client.invoke("diag.sql_plan_drift", {"begin_time": "2026-12-09 09:19", "end_time": "2026-12-09 09:29"})
    sent = {p["param_name"]: p["param_value"] for p in calls[-1]["param"]}
    assert sent == {"begin_time": "2026-12-09 09:19", "end_time": "2026-12-09 09:29"}


# ---------------------------------------------------------------- 直连路径:类型取自登记的脚本

class _Record:
    script_content = "SELECT '{{begin_time}}' AS b, '{{note}}' AS n"
    params = (ParamDef("begin_time", "DateTime"), ParamDef("note", "String"))
    readonly = True


class _Registry:
    def find(self, name):
        return _Record()


class _DB:
    def __init__(self):
        self.sql = ""

    def set_statement_timeout(self, seconds):
        pass

    def query(self, sql):
        self.sql = sql
        return ["b", "n"], [("x", "y")]

    def close(self):
        pass


def test_direct_path_adds_seconds_only_to_datetime_params():
    db = _DB()
    settings = Settings(string_param_policy="as_is")
    runner = DirectRunner("demo", registry=_Registry(), settings=settings, open_db=lambda name, ro: db)
    runner.run("diag.sql_plan_drift", {"begin_time": "2026-12-09 09:19", "note": "2026-12-09 09:19"})
    assert "'2026-12-09 09:19:00' AS b" in db.sql and "'2026-12-09 09:19' AS n" in db.sql
