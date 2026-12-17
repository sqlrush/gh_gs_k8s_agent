"""L0 · 参数校验(common/wl/params.py):每种类型的合法值与边界值、String 的注入写法、dbName 自动带、宽口径规则。"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.wl import params as P  # noqa: E402

S = P.ParamSpec


@pytest.mark.parametrize("raw,want", [
    ("0", "0"), ("42", "42"), ("-7", "-7"), (" 15 ", "15"), (str((1 << 63) - 1), str((1 << 63) - 1)),
    (str(-(1 << 63)), str(-(1 << 63))),
])
def test_integer_ok(raw, want):
    assert P.convert(S("n", "Integer"), raw) == (want, None)


@pytest.mark.parametrize("raw", ["", "1.5", "1e3", "0x10", "١٢", "１２", "1 OR 1=1", str(1 << 63), "--1", "+-1"])
def test_integer_bad(raw):
    assert P.convert(S("n", "Integer"), raw)[1]


@pytest.mark.parametrize("raw,want", [("true", "true"), ("FALSE", "false"), ("True", "true")])
def test_boolean_ok(raw, want):
    assert P.convert(S("b", "Boolean"), raw) == (want, None)


@pytest.mark.parametrize("raw", ["t", "1", "yes", "", "true;"])
def test_boolean_bad(raw):
    assert P.convert(S("b", "Boolean"), raw)[1]


@pytest.mark.parametrize("raw,want", [
    ("2026-12-16 10:00:00", "2026-12-16 10:00:00"), ("2026-12-16 10:00", "2026-12-16 10:00:00"),
    ("2026-12-16T10:05", "2026-12-16 10:05:00"), ("2024-02-29 23:59:59", "2024-02-29 23:59:59"),
])
def test_datetime_ok(raw, want):
    assert P.convert(S("t", "DateTime"), raw) == (want, None)


@pytest.mark.parametrize("raw", ["2026-13-01 00:00:00", "2025-02-29 00:00:00", "2026-12-16", "10:00:00",
                                 "2026-12-16 25:00:00", "2026/12/16 10:00:00", "2026-12-16 10:00:00'; --", ""])
def test_datetime_bad(raw):
    assert P.convert(S("t", "DateTime"), raw)[1]


@pytest.mark.parametrize("raw,ok", [("1765854000", True), ("1765854000123", True), ("123", False),
                                    ("17658540001", False), ("1765854000.5", False), ("-1765854000", False)])
def test_timestamp(raw, ok):
    assert (P.convert(S("ts", "Timestamp"), raw)[1] is None) == ok


@pytest.mark.parametrize("raw", ["orders", "app_user", "db-01", "v1.2", "10:00", "订单 库", "a b c", "x" * 128])
def test_string_ok(raw):
    assert P.convert(S("s", "String"), raw) == (raw, None)


INJECTIONS = [
    "orders'", "' OR '1'='1", "'; DROP TABLE t; --", "a;b", "a--b", "a/*b", "a*/b", "a\\b", "a\nb", "a\rb", "a\tb",
    "a\x00b", "‘orders’", "“orders”", "＇orders", "x" * 129, "a\"b", "a b", "$1", "a=b",
    "a(b)", "a,b", "%", "",
]


@pytest.mark.parametrize("raw", INJECTIONS)
def test_string_injections_rejected(raw):
    assert P.convert(S("s", "String"), raw)[1]


def test_string_relaxed_by_description_but_never_quotes():
    spec = S("p", "String", True, "路径；允许字符：/,")
    assert P.convert(spec, "a/b,c") == ("a/b,c", None)
    assert P.convert(spec, "a'b")[1] and P.convert(spec, "a;b")[1]


def test_validate_fills_dbname_from_session():
    specs = [S("dbName", "String", False), S("schema", "String")]
    assert P.validate(specs, {"schema": "app"}, target_db="biz") == {"dbName": "biz", "schema": "app"}
    assert P.validate(specs, {"schema": "app"})["dbName"] == "postgres"


def test_validate_rejects_manual_dbname_unknown_and_missing():
    specs = [S("dbName", "String", False), S("schema", "String"), S("n", "Integer")]
    with pytest.raises(P.ParamProblem) as exc:
        P.validate(specs, {"dbName": "x", "extra": "1"})
    text = "\n".join(exc.value.problems)
    assert "dbName" in text and "extra" in text and "缺少必填参数" in text


def test_validate_optional_param_may_be_omitted():
    assert P.validate([S("x", "Integer", False)], {}) == {}


def test_adhoc_limit_default_and_cap():
    specs = [S("limit", "Integer")]
    assert P.validate(specs, {}, adhoc=True) == {"limit": "200"}
    with pytest.raises(P.ParamProblem):
        P.validate(specs, {"limit": "1001"}, adhoc=True)
    with pytest.raises(P.ParamProblem):
        P.validate(specs, {"limit": "0"}, adhoc=True)
    with pytest.raises(P.ParamProblem):
        P.validate(specs, {}, adhoc=False)


def test_window_rules():
    specs = [S("begin_time", "DateTime"), S("end_time", "DateTime")]
    ok = P.validate(specs, {"begin_time": "2026-12-16 10:00", "end_time": "2026-12-16 12:00"}, adhoc=True)
    assert ok["end_time"] == "2026-12-16 12:00:00"
    with pytest.raises(P.ParamProblem):
        P.validate(specs, {"begin_time": "2026-12-16 10:00", "end_time": "2026-12-16 12:01"}, adhoc=True)
    with pytest.raises(P.ParamProblem):
        P.validate(specs, {"begin_time": "2026-12-16 10:00", "end_time": "2026-12-16 09:00"})
    assert P.validate(specs, {"begin_time": "2026-12-16 00:00", "end_time": "2026-12-16 23:00"})


def test_parse_pairs():
    assert P.parse_pairs(["a=1", "b=x=y"]) == {"a": "1", "b": "x=y"}
    for bad in (["a"], ["1a=1"], ["a=1", "a=2"]):
        with pytest.raises(P.ParamProblem):
            P.parse_pairs(bad)


def test_validate_does_not_modify_input():
    given = {"schema": "app"}
    specs = [S("dbName", "String", False), S("schema", "String")]
    P.validate(specs, given)
    assert given == {"schema": "app"} and len(specs) == 2
