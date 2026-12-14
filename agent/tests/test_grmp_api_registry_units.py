"""管控 API 登记(scripts/registry/api/,由 tools/gen_api_registry.py 生成):条数与附录 A 一致、全部能加载往返、
路径占位、敏感字段、时间窗上限、文件写法,以及生成物是最新的。"""
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest
import yaml

from common.grmp import api_entry as ae
from common.grmp.api_registry import ApiRegistry
from tools import gen_api_registry as gen

AGENT = pathlib.Path(__file__).resolve().parents[1]
REGISTRY = AGENT / "scripts" / "registry"
API_DIR = REGISTRY / "api"
DOC = AGENT.parent / "docs" / "delivery" / "v1.7.0-GRMP管控API登记需求.md"
CATALOG = gen.default_catalog()
needs_catalog = pytest.mark.skipif(
    not CATALOG.is_file(), reason="没有接口目录 catalog.yaml(用环境变量 %s 指过去)" % gen.CATALOG_ENV)

EXPECTED_TOTAL, EXPECTED_CORE = 104, 33
EXPECTED_BY_PRODUCT = {"gaussdb": 55, "tpops": 49}
EXPECTED_NEW = 10
_PATH_VAR = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
_PARAM_LINE = re.compile(
    r'^  - \{key: [a-z_][a-z0-9_]*, type: [A-Z_]+, in: (path|query|body)(, path: "[^"]+")?'
    r'(, required: false)?, description: "(?:[^"\\]|\\.)+"\}$')


@pytest.fixture(scope="module")
def entries():
    return ApiRegistry(REGISTRY).entries()


@pytest.fixture(scope="module")
def by_name(entries):
    return {e.name: e for e in entries}


@pytest.fixture(scope="module")
def appendix():
    return gen.parse_appendix(gen.DEFAULT_APPENDIX.read_text(encoding="utf-8"))


def _files():
    return sorted(API_DIR.rglob("*.yaml"))


# -- 与附录 A 一致 -------------------------------------------------------------------

def test_counts_and_names_match_appendix(entries, appendix):
    assert len(entries) == len(appendix) == EXPECTED_TOTAL
    assert sum(e.core for e in entries) == EXPECTED_CORE
    assert {p: sum(e.product == p for e in entries) for p in ae.PRODUCTS} == EXPECTED_BY_PRODUCT
    assert sorted(e.name for e in entries) == sorted(r.name for r in appendix)
    assert {e.name for e in entries if e.core} == {r.name for r in appendix if r.core}


def test_descriptive_fields_come_from_appendix(by_name, appendix):
    for row in appendix:
        e = by_name[row.name]
        assert (e.method, e.path, e.category, e.title) == (row.method, row.path, row.category, row.title), row.name
        assert e.purpose and e.source and e.versions, row.name
        assert not re.search(r"/Users/|/workspace/|~/|\.pdf", e.source), "source 只写文档名与章节:%s" % e.source


def test_delivery_doc_lists_every_entry_and_fixed_value(entries):
    """交付现场的需求文档与登记不能各说各话:104 个都列出、★ 一致、固定值一处不漏。"""
    text = DOC.read_text(encoding="utf-8")
    assert not [e.name for e in entries if "`%s`" % e.name not in text]
    starred = re.findall(r"^\| ★ \| `(api\.[a-z0-9_.]+)`", text, re.M)
    assert sorted(starred) == sorted(e.name for e in entries if e.core)
    section = text.split("### 5.3", 1)[1].split("###", 1)[0]
    listed = set(re.findall(r"^\| `(api\.[a-z0-9_.]+)` \|", section, re.M))
    assert listed == {e.name for e in entries if e.fixed}


def test_delivery_doc_lists_error_codes_to_confirm_on_site():
    """文档与回放口径不一的错误码,交付文档里要列进「待联调确认」,以现场实际返回为准。"""
    section = DOC.read_text(encoding="utf-8").split("### 待联调确认", 1)[1]
    assert "DBS.280011" in section and "DBS.200543" in section and "slowsql.detail" in section

def test_new_version_entries_say_unsupported_means_not_enabled(by_name, appendix):
    new = [r.name for r in appendix if r.new]
    assert len(new) == EXPECTED_NEW
    for name in new:
        assert "现场版本不支持时按未开通处理" in by_name[name].description, name
        assert by_name[name].versions == ("%s-25.1.32" % gen.PRODUCT_LABEL[name.split(".")[1]],), name


# -- 加载、往返、路径与参数 -------------------------------------------------------------

def test_every_entry_round_trips_through_whitelist_record(entries):
    for e in entries:
        rec = e.to_record()
        assert rec.script_type == "API" and rec.readonly and rec.script_name == e.name
        assert ae.entry_from_record(rec).spec() == e.spec(), e.name
        assert [p.type for p in rec.params] == [ae.PARAM_TYPES[p.type] for p in e.params]


def test_path_placeholders_match_path_params(entries):
    for e in entries:
        used = set(_PATH_VAR.findall(e.path)) - ae.GRMP_FILLED
        declared = [p for p in e.params if p.location == "path"]
        assert used == {p.key for p in declared}, e.name
        assert all(p.required for p in declared), e.name
        assert e.param("project_id") is None


def test_no_param_asks_the_platform_to_act(entries):
    for e in entries:
        assert not [p.key for p in e.params if gen._ACTION_KEY.match(p.key)], e.name


def test_files_keep_the_sample_layout():
    files = _files()
    assert len(files) == EXPECTED_TOTAL
    for path in files:
        lines = path.read_text(encoding="utf-8").splitlines()
        rel = path.relative_to(API_DIR).as_posix()
        entry = ae.load_api(path)
        assert rel == "%s/%s.yaml" % (entry.product, entry.name.split(".", 2)[2]), rel
        assert re.match(r"^# 管控 API:(GaussDB|TPOPS) .+。只读,.+。$", lines[0]), rel
        assert lines[1].startswith("# 出处:") and "§" in lines[1], rel
        assert lines[2] == "name: %s" % entry.name, rel
        params = [x for x in lines if x.startswith("  - ")]
        assert len(params) == len(entry.params) and all(_PARAM_LINE.match(x) for x in params), rel


def test_fixed_values_are_rare_and_each_has_a_reason(entries):
    with_fixed = {e.name for e in entries if e.fixed}
    assert with_fixed == {n for n, ov in gen.OVERRIDES.items() if ov.fixed}
    for e in entries:
        if not e.fixed:
            continue
        lines = (API_DIR / e.product / ("%s.yaml" % e.name.split(".", 2)[2])).read_text(encoding="utf-8").splitlines()
        for _, dotted, _ in e.fixed:
            at = next(i for i, x in enumerate(lines) if x.startswith("  %s:" % dotted))
            assert lines[at - 1].startswith("  # "), "%s 的固定值 %s 没写原因" % (e.name, dotted)


# -- 响应过滤 ---------------------------------------------------------------------------

def test_keep_never_lists_sensitive_fields(entries):
    for e in entries:
        assert not [k for k in e.keep if gen.sensitive_prefix(k)], e.name


def test_known_download_links_are_dropped(by_name):
    asp, wdr = by_name["api.gaussdb.asp.results"], by_name["api.gaussdb.wdr.results"]
    assert "asp[].download_url" in asp.drop and "wdr_snapshots[].download_url" in wdr.drop
    payload = {"asp": [{"job_id": "j1", "status": "SUCCESS", "download_url": "https://obs/x?sig=1"}],
               "total_count": 1, "extra": "x"}
    assert ae.filter_response(payload, asp.keep, asp.drop) == {
        "asp": [{"job_id": "j1", "status": "SUCCESS"}], "total_count": 1}


@needs_catalog
def test_every_sensitive_catalog_field_is_in_drop(entries):
    catalog = gen.load_catalog(CATALOG)
    for e in entries:
        _, names = gen._response_names(catalog[e.name[len("api."):]])
        for field in names:
            hit = gen.sensitive_prefix(field)
            assert hit is None or gen.covered(hit, e.drop), "%s: %s 没进 drop" % (e.name, field)


def test_list_entries_keep_their_counts(by_name):
    """巡检靠总条数判断「是否只取到了一部分」:告警记录的 total_count 等分页计数必须留在 keep 里。"""
    alarm = by_name["api.tpops.alarm.records"]
    assert alarm.keep == ("records", "total_count")
    payload = {"records": [{"alarm_id": "a1"}], "total_count": 37, "extra": 1}
    assert ae.filter_response(payload, alarm.keep, alarm.drop) == {"records": [{"alarm_id": "a1"}], "total_count": 37}
    counted = {n for n, d in gen.DOC_FIELDS.items() if {"total_count", "count", "total"} & set(d.keep)}
    assert len(counted) == 19
    for name, doc in gen.DOC_FIELDS.items():
        e = by_name[name]
        assert set(doc.keep) <= set(e.keep) and set(doc.drop) <= set(e.drop), name
        lines = (API_DIR / e.product / ("%s.yaml" % e.name.split(".", 2)[2])).read_text(encoding="utf-8").splitlines()
        for key in ("keep", "drop"):
            if getattr(doc, key):
                at = lines.index(next(x for x in lines if x.startswith("  %s: " % key)))
                assert lines[at - 1].startswith("  # %s 里的 " % key) and "取自文档响应表" in lines[at - 1], name


def test_log_persistence_status_keeps_troubleshooting_fields_but_not_obs_url(by_name):
    e = by_name["api.gaussdb.log.persistence_status"]
    assert {"instance_name", "cluster_mode", "file_save_days", "current_nodes", "obs_bucket"} <= set(e.keep)
    assert {"obs_bucket.url", "current_nodes[].obs_bucket.url"} <= set(e.drop)
    payload = {"instance_name": "db1", "cluster_mode": "Independent", "file_save_days": 7,
               "obs_bucket": {"name": "b", "url": "10.0.0.1", "port": 5443},
               "current_nodes": [{"node_id": "n1", "switch_status": "ON", "obs_bucket": {"name": "b", "url": "x"}}]}
    assert ae.filter_response(payload, e.keep, e.drop) == {
        "instance_name": "db1", "cluster_mode": "Independent", "file_save_days": 7,
        "obs_bucket": {"name": "b", "port": 5443},
        "current_nodes": [{"node_id": "n1", "switch_status": "ON", "obs_bucket": {"name": "b"}}]}


def test_slowsql_detail_has_no_paging_and_says_so(by_name):
    """文档没有分页参数:登记不造分页,description 写明由调用方缩短时间窗;total 留着看一次返回了多少行。"""
    for name in ("api.gaussdb.slowsql.detail", "api.tpops.slowsql.detail"):
        e = by_name[name]
        assert not {"offset", "limit", "page_no", "page_size"} & {p.key for p in e.params}, name
        assert gen.NO_PAGING_NOTE in e.description and "total" in e.keep, name


_FIELDS_DIR = CATALOG.parents[1] / "work" / "fields"


@pytest.mark.skipif(not (CATALOG.is_file() and _FIELDS_DIR.is_dir()), reason="没有接口目录或文档字段表(work/fields)")
def test_keep_and_drop_cover_every_documented_response_field(entries):
    """对照各版本文档的完整响应表:顶层字段(错误码除外)都在 keep 或 drop 里,命中敏感键名的路径都被 drop 覆盖。"""
    catalog, tables, gaps = gen.load_catalog(CATALOG), {}, []
    for e in entries:
        for src in catalog[e.name[len("api."):]].get("source") or []:
            m = gen._SOURCE_RE.match(str(src))
            doc = "%s-%s" % (m.group("prod"), m.group("ver"))
            if doc not in tables:
                tables[doc] = json.loads((_FIELDS_DIR / ("%s.json" % doc)).read_text(encoding="utf-8"))
            for row in (tables[doc].get(m.group("sec")) or {}).get("response") or []:
                gaps += _doc_field_gaps(e, re.sub(r"^\[\]\.?", "", str(row.get("name") or "")), doc)
    assert not gaps, "\n".join(sorted(set(gaps)))


def _doc_field_gaps(e, field, doc):
    if not field or field.startswith("["):
        return []
    top, hit = field.split(".")[0].replace("[]", ""), gen.sensitive_prefix(field)
    gaps = ["%s: %s 有敏感字段 %s 没进 drop" % (e.name, doc, field)] if hit and not gen.covered(hit, e.drop) else []
    if e.keep and top not in e.keep and top not in ("error_code", "error_msg") and not gen.covered(top, e.drop):
        gaps.append("%s: %s 的顶层字段 %s 不在 keep 里" % (e.name, doc, top))
    return gaps


# -- 限制 -------------------------------------------------------------------------------

def test_timeout_and_window_limits(by_name, entries):
    windowed = [e for e in entries if gen.has_window(p.key for p in e.params)]
    assert len(windowed) == 19
    for e in entries:
        assert e.timeout_s == gen.TIMEOUT_S, e.name
        if e in windowed:
            assert e.max_window_hours is not None and e.max_window_hours <= gen.RECORD_WINDOW_HOURS, e.name
        else:
            assert e.max_window_hours is None, e.name
    assert by_name["api.tpops.monitor.metrics"].max_window_hours == 24
    assert by_name["api.gaussdb.task.list"].max_window_hours == 168
    named = {e.name: e.window for e in windowed if e.window != ae.DEFAULT_WINDOW}
    assert named == {
        **{"api.%s.backup.%s" % (p, n): ("begin_time", "end_time")
           for p in ae.PRODUCTS for n in ("list", "differential_list")},
        "api.gaussdb.ffic.files": ("start_time_utc", "end_time_utc"),
        "api.tpops.inspection.tasks": ("last_execute_time_start", "last_execute_time_end")}


def test_window_points_at_the_declared_start_end_params(entries):
    """声明了成对起止时间参数的接口,window 都指向其中一组;只有一组就是它,多组的选择写了原因(登记文件注释)。"""
    for e in entries:
        pairs = gen.window_pairs(p.key for p in e.params)
        if not pairs:
            assert e.window == ae.DEFAULT_WINDOW, e.name
            continue
        assert e.window in pairs and e.max_window_hours is not None, e.name
        assert all(e.param(k) is not None for k in e.window), e.name
        if len(pairs) == 1:
            assert e.window == pairs[0], e.name
            continue
        lines = (API_DIR / e.product / ("%s.yaml" % e.name.split(".", 2)[2])).read_text(encoding="utf-8").splitlines()
        at = next(i for i, x in enumerate(lines) if x.startswith("limits:"))
        assert lines[at - 1].startswith("# ") and gen.OVERRIDES[e.name].window[:2] == e.window, e.name


def test_several_start_end_pairs_must_be_chosen_explicitly():
    params = tuple(gen.Param(k, "STRING", "query", k, False, "") for k in
                   ("a_time_start", "a_time_end", "b_time_start", "b_time_end"))
    with pytest.raises(gen.GenError, match="多组起止参数"):
        gen.choose_window("api.tpops.x.y", params, gen.Override())
    with pytest.raises(gen.GenError, match="不在"):
        gen.choose_window("api.tpops.x.y", params, gen.Override(window=("c_time_start", "c_time_end", "原因")))
    assert gen.choose_window("api.tpops.x.y", params, gen.Override(window=("b_time_start", "b_time_end", "原因"))) == (
        "b_time_start", "b_time_end")


def test_window_check_on_millisecond_params(by_name):
    e = by_name["api.tpops.slowsql.list"]
    typed = ae.parse_values(e, {"instance_id": "i1", "body_instance_id": "i1", "threshold": "1",
                                "node_ids": '["n1"]', "start_time": "1765400000000",
                                "end_time": str(1765400000000 + 169 * 3600 * 1000)})
    with pytest.raises(ae.ApiEntryError, match="168 小时"):
        ae.check_window(e, typed)


def test_window_check_on_named_string_params(by_name):
    """备份列表的起止参数叫 begin_time/end_time、取值是带时区的时间串:靠登记里的 window 才量得到跨度。"""
    e = by_name["api.gaussdb.backup.list"]
    ok = ae.parse_values(e, {"begin_time": "2026-12-01T00:00:00+0800", "end_time": "2026-12-08T00:00:00+0800"})
    ae.check_window(e, ok)
    with pytest.raises(ae.ApiEntryError, match="168 小时"):
        ae.check_window(e, {**ok, "end_time": "2026-12-08T00:00:01+0800"})


# -- 拼请求:嵌套路径、同名改名、固定值 ---------------------------------------------------

def test_requests_follow_registered_locations(by_name):
    e = by_name["api.gaussdb.slowsql.list"]
    typed = ae.parse_values(e, {"instance_id": "i1", "body_instance_id": "i1", "start_time": "1765400000000",
                                "end_time": "1765403600000", "threshold": "3", "node_ids": '["n1"]'})
    req = ae.build_request(e, typed, {"project_id": "p"})
    assert req.path == "/gaussdb/v3/p/instances/i1/slow-sql-list"
    assert req.body["instance_id"] == "i1" and "body_instance_id" not in req.body
    tp = by_name["api.tpops.inspection.records"]
    req = ae.build_request(tp, ae.parse_values(tp, {"limit": "10", "offset": "0", "start_time": "1705892651000"}), {})
    assert req.body == {"inspection_start_time_range": [{"start_time": "1705892651000"}], "limit": 10, "offset": 0}
    nodes = by_name["api.gaussdb.slowsql.nodes"]
    assert ae.build_request(nodes, ae.parse_values(nodes, {"instance_id": "i1"}), {"project_id": "p"}).body == {
        "action": "slow"}


# -- 生成器 -----------------------------------------------------------------------------

@needs_catalog
def test_generator_check_passes():
    env = {**os.environ, gen.CATALOG_ENV: str(CATALOG)}
    run = subprocess.run([sys.executable, str(AGENT / "tools" / "gen_api_registry.py"), "--check"],
                         capture_output=True, text=True, env=env, check=False)
    assert run.returncode == 0, run.stdout + run.stderr


@needs_catalog
def test_generator_is_deterministic_and_reports_drift(tmp_path):
    first = gen.generate(gen.DEFAULT_APPENDIX, CATALOG)
    assert first == gen.generate(gen.DEFAULT_APPENDIX, CATALOG)
    gen.write(tmp_path, first)
    (tmp_path / "tpops" / "alarm.counts.yaml").write_text("x\n", encoding="utf-8")
    (tmp_path / "tpops" / "stray.yaml").write_text("x\n", encoding="utf-8")
    assert gen.compare(tmp_path, first) == ["过期 tpops/alarm.counts.yaml", "多余 tpops/stray.yaml(不在附录里)"]


@pytest.mark.parametrize("loc,doc_type,desc,want", [
    ("body", "Long", "开始时间,13 位 UTC UNIX 毫秒时间戳", "EPOCH_MS"),
    ("body", "Integer", "慢 SQL 阈值,单位为秒", "INTEGER"),
    ("query", "String", "任务开始时间,采用 UTC UNIX 毫秒时间戳", "EPOCH_MS"),
    ("body", "String", "巡检执行开始时间,毫秒时间戳的字符串", "STRING"),
    ("body", "Array of strings", "节点ID集合", "STRING_LIST"),
    ("query", "Array", "监控指标分组名", "STRING_LIST"),
    ("body", "Boolean", "是否生效", "BOOLEAN"),
    ("query", "文档未说明", "实例ID", "STRING"),
    ("query", "文档未说明", "索引位置,偏移量", "INTEGER"),
])
def test_param_type_rules(loc, doc_type, desc, want):
    assert gen.param_type(loc, doc_type, desc) == want


def test_param_type_refuses_unknown_types():
    with pytest.raises(gen.GenError, match="没有对应"):
        gen.param_type("body", "Map<String,String>", "")


def test_params_rules_nested_containers_and_clashes():
    raw = {"path_params": [{"name": "project_id", "required": True, "type": "String", "desc": "项目"},
                           {"name": "instance_id", "required": True, "type": "String", "desc": "实例ID。"}],
           "query_params": [],
           "body_params": [{"name": "instance_id", "required": True, "type": "String", "desc": "实例ID。"},
                           {"name": "query_info", "required": False, "type": "Object", "desc": "条件"},
                           {"name": "query_info.userName", "required": "文档未说明", "type": "String", "desc": "用户"},
                           {"name": "items", "required": True, "type": "Array of objects", "desc": "数组"},
                           {"name": "items[].instance_id", "required": True, "type": "String", "desc": "ID"}]}
    params = gen.build_params("api.gaussdb.x.y", raw, gen.Override())
    got = [(p.key, p.location, p.path, p.required) for p in params]
    assert got == [("instance_id", "path", "instance_id", True), ("body_instance_id", "body", "instance_id", True),
                   ("user_name", "body", "query_info.userName", False),
                   ("items_instance_id", "body", "items[0].instance_id", True)]
    assert gen.OPTIONAL_GUESS_NOTE in params[2].description


def test_action_params_and_non_readonly_entries_are_refused():
    raw = {"path_params": [], "query_params": [{"name": "action", "required": True, "type": "String", "desc": "x"}],
           "body_params": []}
    with pytest.raises(gen.GenError, match="执行动作"):
        gen.build_params("api.tpops.x.y", raw, gen.Override())
    row = gen.AppendixRow("api.tpops.x.y", False, "c", "t", False, "GET", "/v3/x", "p", "")
    with pytest.raises(gen.GenError, match="未标只读"):
        gen.build(row, {"tpops.x.y": {**raw, "readonly": "待确认"}})


def test_response_rules():
    raw = {"response_fields": [{"name": "asp[].download_url"}, {"name": "asp[].status"}, {"name": "total"},
                               {"name": "token"}]}
    assert gen.build_response(raw, gen.Override()) == (("asp", "total"), ("asp[].download_url", "token"))
    root = {"response_fields": [{"name": "[].total_count"}, {"name": "[].nodes[].ssl_cert"}]}
    assert gen.build_response(root, gen.Override()) == ((), ("nodes[].ssl_cert",))


def test_doc_fields_append_and_refuse_stale_or_unsafe_rows():
    raw = {"response_fields": [{"name": "records[].id"}, {"name": "token"}]}
    doc = gen.DocFields(("total_count",), ("records[].download_url",))
    assert gen.build_response(raw, gen.Override(), doc) == (
        ("records", "total_count"), ("token", "records[].download_url"))
    root = {"response_fields": [{"name": "[].id"}]}
    bad = [(raw, gen.Override(), gen.DocFields(("records",)), "已在接口目录里"),
           (raw, gen.Override(), gen.DocFields(("password",)), "命中敏感键名"),
           (raw, gen.Override(), gen.DocFields(drop=("token",)), "已被目录的 drop 覆盖"),
           (raw, gen.Override(), gen.DocFields(drop=("records[].status",)), "不是敏感路径"),
           (root, gen.Override(), gen.DocFields(("total",)), "全回"),
           (raw, gen.Override(keep_all=True), gen.DocFields(("total",)), "全回")]
    for raw_, ov, doc_, msg in bad:
        with pytest.raises(gen.GenError, match=msg):
            gen.build_response(raw_, ov, doc_)


@pytest.mark.parametrize("value,flow,want", [
    ("实例 ID", False, "实例 ID"),
    ("false", False, '"false"'),
    ("a,b", True, '"a,b"'),
    ("a,b", False, "a,b"),
    ("asp[].download_url", True, '"asp[].download_url"'),
    ("键: 值", False, '"键: 值"'),
])
def test_scalar_quoting(value, flow, want):
    assert gen.scalar(value, flow=flow) == want
    assert yaml.safe_load(want) == value


def test_appendix_parser_checks_counts_and_resolves_same_as_left():
    text = "\n".join([
        "**报告（2）**", "",
        "| | 编号 | 接口 | 方法与路径 | 巡检里的用途 |",
        "|  | `api.gaussdb.wdr.download` | G · 下载 WDR 报告（新版） | `POST /gaussdb/v3/{project_id}/x` "
        "| 取报告。【成功返回形式待确认】 |",
        "| ★ | `api.tpops.wdr.download` | T · 下载 WDR 快照 | `POST /gaussdb/v3/x` | 取快照。【同左】 |"])
    rows = gen.parse_appendix(text)
    assert [(r.name, r.core, r.new, r.title, r.note) for r in rows] == [
        ("api.gaussdb.wdr.download", False, True, "下载 WDR 报告", "成功返回形式待确认"),
        ("api.tpops.wdr.download", True, False, "下载 WDR 快照", "成功返回形式待确认")]
    with pytest.raises(gen.GenError, match="标题写 3 个"):
        gen.parse_appendix(text.replace("（2）", "（3）"))
