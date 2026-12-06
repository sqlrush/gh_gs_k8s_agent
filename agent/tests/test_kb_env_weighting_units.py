"""WP3 单元测试:案例扩展字段、环境感知加权检索、官方文档集过滤、本地缺陷匹配与导入模板。"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
_IMPORT_SCRIPTS = _ROOT / "skills" / "gaussdb-kb-import" / "scripts"
sys.path.insert(0, str(_IMPORT_SCRIPTS))

import kb_cases  # noqa: E402
from common import kbsection  # noqa: E402
from common.env_profile.schema import EnvProfile, KbContext, VersionLayer  # noqa: E402
from common.kb import (  # noqa: E402
    cases as kbcases,
    catalog as kbcat,
    config as kbconfig,
    defect_match as kbdefect,
    docset as kbdocset,
    env_weight as kbenv,
    indexer as kbindexer,
    query as kbquery,
    store as spg,
    store_sqlite as ssq,
)
from common.kb.env_weight import EnvQueryContext  # noqa: E402


# ---------------------------------------------------------------- fixtures / helpers

def _write(path: pathlib.Path, content: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.strip() + "\n", encoding="utf-8")
    return path


def _sample_kb(tmp_path: pathlib.Path) -> pathlib.Path:
    kb = tmp_path / "kb"
    _write(kb / "VERSION", "2026.12")
    _write(kb / "kb.yaml", "embeddings: {source: none}\n")

    # 1. 金丝雀反向先例(同系统 DEMOA + 同版本 505.2 + 已确认 + WALWriteLock)
    _write(kb / "cases" / "S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers.md", """
---
id: S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers
title: 早高峰 WALWriteLock 冲高与日志提交排队
system: DEMOA
occurred_at: 2025-10-10
engine: gaussdb
severity: S1
primary_factor: 单行登录日志高频同步提交导致 WALWriteLock 竞争
conclusion: 已确认
source: sources/report-wal.docx#前言
objects: [WALWriteLock, wal_buffers, synchronous_commit]
signals: [WALWriteLock 冲高, 登录响应变慢, WALFlushWait]
rules: [GS-WAL-001]
topics: [wal, wait]
versions: ["505.2", "505.2.1.SPC0600"]
compat_mode: A
dominant_wait_class: LWLOCK_EVENT
onset_shape: sudden
anti_patterns: ["不调大 wal_buffers", "不全局关闭 synchronous_commit"]
related_runbooks: ["RB-WAL-001"]
action_conditions: ["变更窗内先做应用拆批验证", "局部会话调整需业务确认"]
---
## 现场
早高峰 WALWriteLock 冲高导致登录响应从 20ms 升至 300ms,LWLOCK_EVENT 占比超 80%。
## 判断
高频单行日志逐条提交触发 WALWriteLock 刷盘串行;与 wal_buffers 大小无关。
## 处置
拆批提交并在变更窗内仅对日志会话设置 synchronous_commit=local,禁止盲目调大 wal_buffers。
## 复发标志
WALWriteLock 占等待事件前排且 TPS 中单行日志写占比高。
""")

    # 2. 异系统异版本推测案例(同现象词但不同系统 DEMOB、旧版本 503.1、推测)
    _write(kb / "cases" / "S2-20240501-DEMOB-WALWriteLock偶发抖动.md", """
---
id: S2-20240501-DEMOB-WALWriteLock偶发抖动
title: 夜间 WALWriteLock 偶发抖动
system: DEMOB
occurred_at: 2024-05-01
engine: gaussdb
severity: S2
primary_factor: 夜间批量写入集中触发 WALWriteLock 抖动
conclusion: 推测
source: sources/report-old.docx#前言
objects: [WALWriteLock]
signals: [WALWriteLock 偶发抖动]
topics: [wal]
versions: ["503.1"]
compat_mode: PG
dominant_wait_class: IO_EVENT
onset_shape: periodic
---
## 现场
夜间批量作业出现 WALWriteLock 偶发抖动与写入耗时上升。
## 判断
推测与夜间并发写入峰值有关。
## 处置
建议评估错峰批量执行。
## 复发标志
夜间 WALWriteLock 偶发抖动。
""")

    # 3. 规范与修正
    _write(kb / "rules" / "wal.yaml", """
- id: GS-WAL-001
  severity: warn
  check: advisory
  rule: WALWriteLock 冲高优先排查高频小事务提交,不盲目调大 wal_buffers
  keywords: [WALWriteLock, wal_buffers, synchronous_commit]
  source: 《本地运维规范》§4.1
""")
    _write(kb / "errata" / "E-001-wal.md", """
---
id: E-001
description: WALWriteLock 优先核对高频单行提交与拆批策略
source: 本地勘误#2026-10
topics: [wal]
---
# WALWriteLock 勘误

出现 WALWriteLock 冲高时先查单行日志提交频率,不先调 wal_buffers。
""")

    # 4. 画像与基线(含同系统 DEMOA 与异系统 DEMOB)
    _write(kb / "profiles" / "EP-DEMOA.md", """
---
id: EP-DEMOA
type: profile
title: DEMOA 核心实例环境画像
system: DEMOA
product: GaussDB 集中式
version: 505.2.1.SPC0600
aliases: [demoa_primary]
source: env-inventory#demoa
topics: [wal]
---
## 摘要
DEMOA 核心联机库,GaussDB 集中式 505.2.1.SPC0600,A 兼容模式。
""")
    _write(kb / "baselines" / "BL-DEMOA-WAL.md", """
---
id: BL-DEMOA-WAL
type: baseline
title: DEMOA 日常 WAL 写入基线
system: DEMOA
metric: wal_write_ms
unit: ms
value_kind: 瞬时值
source: monitor#demoa
topics: [wal]
---
## 摘要
DEMOA 正常时段 WALWriteLock 等待占比 < 5%。
## 正常表现
日常 0.5-2ms,高峰不超过 5ms。
""")
    _write(kb / "baselines" / "BL-DEMOB-WAL.md", """
---
id: BL-DEMOB-WAL
type: baseline
title: DEMOB 日常 WAL 写入基线
system: DEMOB
metric: wal_write_ms
unit: ms
value_kind: 瞬时值
source: monitor#demob
topics: [wal]
---
## 摘要
DEMOB 夜间批量 WAL 写入基线。
## 正常表现
夜间 5-15ms。
""")

    # 5. 已知缺陷:1 条命中 505.2,1 条已在 505.2 修复,1 条仅影响 openGauss 5.0
    _write(kb / "defects" / "KD-5051.md", """
---
id: KD-5051
type: defect
title: WALWriteLock 在高并发短事务下异常放大
affected_versions: 505.1.0–505.2.1
fixed_in: 505.2.2
vendor_status: 已确认
applies:
  product: GaussDB 集中式
source: vendor-advisory#KD-5051
topics: [wal, wait]
---
## 摘要
505.2.1 及之前版本在高并发单行提交下 WALWriteLock 竞争放大,伴随 GAUSS-05051 日志告警。
## 现象
WALWriteLock 与 WALFlushWait 持续冲高,日志出现 GAUSS-05051。
## 复现条件
每秒超过 8000 次短事务同步提交。
## 规避办法
应用侧合并提交并评估升级至 505.2.2 及以上版本。
## 判断边界
需确认非底层存储 IOPS 硬件故障。
""")
    _write(kb / "defects" / "KD-5030.md", """
---
id: KD-5030
type: defect
title: 旧版 503 WALWriteLock 死循环缺陷
affected_versions: 503.0–503.1
fixed_in: 503.2
vendor_status: 已确认
applies:
  product: GaussDB 集中式
source: vendor-advisory#KD-5030
topics: [wal]
---
## 摘要
仅影响 503.1 及以下版本的 WALWriteLock 异常,503.2 起已修复。
## 现象
WALWriteLock 持续 100% 卡死。
## 规避办法
升级到 503.2 或更高版本。
""")
    _write(kb / "defects" / "KD-0050.md", """
---
id: KD-0050
type: defect
title: openGauss 5.0 专属 WAL 缓冲区刷新抖动
affected_versions: [5.0.0, 5.0.3]
fixed_in: 5.0.4
vendor_status: 待确认
applies:
  product: openGauss
source: community#KD-0050
topics: [wal]
---
## 摘要
openGauss 5.0.0–5.0.3 环境下 WALWriteLock 刷新抖动。
## 现象
WALWriteLock 抖动伴随 WALFlushWait。
## 规避办法
升级到 openGauss 5.0.4。
""")
    return kb


def _attach_docset(kb: pathlib.Path, code: str, product: str, versions: str,
                   doc_id: str, title: str, body: str) -> None:
    ds_dir = kb / kbdocset.DOCSETS_DIR / code
    (ds_dir / "items").mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": kbdocset.SCHEMA,
        "code": code, "title": f"{product} {versions} 官方手册",
        "product": product, "versions": versions, "deployment": "主备版",
        "source_file": f"{code}.chm", "as_of": "2026-01-01",
    }
    import json
    (ds_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    (ds_dir / "catalog.json").write_text(json.dumps([{
        "id": doc_id, "title": title, "summary": body[:80], "topics": ["wal"],
        "kind": "param", "path": ["参数参考"], "doc_key": f"{doc_id}.html",
    }], ensure_ascii=False), encoding="utf-8")
    store = ssq.SqliteStore.open_writer(ds_dir / "index.sqlite", dims=0)
    store.setup()
    from common.kb import text as kbtext
    doc = spg.DocRow(
        id=f"product:{doc_id}", kind="product", title=title, source=f"{code}.chm",
        version=versions,
        meta={"docset": code, "product": product, "versions": versions, "summary": body[:80]},
        content_hash=f"h-{doc_id}",
    )
    chunk = spg.ChunkRow(
        id=f"product:{doc_id}#0", doc_id=doc.id, seq=0, section="正文", content=body,
        content_hash=f"c-{doc_id}", tokens=kbtext.tokenize(f"{title} {body}"),
        signal_tokens=kbtext.tokenize(title),
    )
    store.upsert_doc(doc, [chunk])
    store.publish()


# ---------------------------------------------------------------- 1. 案例扩展字段与模板

def test_case_parses_all_extended_fields(tmp_path):
    p = _write(tmp_path / "S1-20260102-DEMOA-锁阻塞.md", """
---
id: S1-20260102-DEMOA-锁阻塞
title: 空闲事务持锁导致排队
system: DEMOA
occurred_at: 2026-01-02
conclusion: 已确认
source: sources/t.docx#前言
versions: ["505.2", "505.2.1.SPC0600"]
compat_mode: a
dominant_wait_class: LOCK_EVENT
onset_shape: sudden
anti_patterns: ["不直接终止业务会话", "不杀中间排队会话"]
related_runbooks: ["RB-LCK-001", "KD-5051"]
action_conditions: ["业务确认后经应用侧释放", "禁止工作时段未经审批强杀"]
expires_at: 2027-12-31
---
## 现场
大量会话等待 transactionid。
## 判断
空闲事务在事务内调用外部接口超时。
## 处置
通知应用侧排查并重启对应连接池。
""")
    c, errs = kbcases.parse_case(p.read_text(encoding="utf-8"), p)
    assert errs == [] and c is not None
    assert c.versions == ("505.2", "505.2.1.SPC0600")
    assert c.compat_mode == "A"
    assert c.dominant_wait_class == "LOCK_EVENT"
    assert c.onset_shape == "sudden"
    assert c.anti_patterns == ("不直接终止业务会话", "不杀中间排队会话")
    assert c.related_runbooks == ("RB-LCK-001", "KD-5051")
    assert c.action_conditions == ("业务确认后经应用侧释放", "禁止工作时段未经审批强杀")
    assert c.expires_at == "2027-12-31"


def test_case_backward_compatible_without_extended_fields(tmp_path):
    p = _write(tmp_path / "S2-20250224-DEMOA-旧案例.md", """
---
id: S2-20250224-DEMOA-旧案例
title: 旧格式案例
system: DEMOA
occurred_at: 2025-02-24
conclusion: 已确认
source: sources/old.csv#row=2
---
## 现场
旧案例现象。
## 判断
旧案例根因。
## 处置
旧案例处置。
""")
    c, errs = kbcases.parse_case(p.read_text(encoding="utf-8"), p)
    assert errs == [] and c is not None
    assert c.versions == () and c.compat_mode == "" and c.dominant_wait_class == ""
    assert c.onset_shape == "" and c.anti_patterns == () and c.related_runbooks == ()
    assert c.action_conditions == () and c.expires_at == ""


def test_case_rejects_invalid_onset_shape(tmp_path):
    p = _write(tmp_path / "S2-20260101-DEMOA-bad.md", """
---
id: S2-20260101-DEMOA-bad
title: 非法形态
system: DEMOA
occurred_at: 2026-01-01
conclusion: 推测
source: sources/x.md#1
onset_shape: random_burst
---
## 现场
现象。
## 判断
判断。
## 处置
处置。
""")
    _, errs = kbcases.parse_case(p.read_text(encoding="utf-8"), p)
    assert any("onset_shape" in e for e in errs)


def test_case_rejects_invalid_expires_at(tmp_path):
    p = _write(tmp_path / "S2-20260101-DEMOA-badexp.md", """
---
id: S2-20260101-DEMOA-badexp
title: 非法过期日期
system: DEMOA
occurred_at: 2026-01-01
conclusion: 推测
source: sources/x.md#1
expires_at: 2026/13/99
---
## 现场
现象。
## 判断
判断。
## 处置
处置。
""")
    _, errs = kbcases.parse_case(p.read_text(encoding="utf-8"), p)
    assert any("expires_at" in e for e in errs)


def test_catalog_and_indexer_propagate_extended_case_meta(tmp_path):
    kb = _sample_kb(tmp_path)
    cat = kbcat.load(kb, with_docsets=False)
    ent = next(e for e in cat.of_type("case") if e.id.startswith("S1-20251010-DEMOA"))
    assert ent.meta["versions"] == ["505.2", "505.2.1.SPC0600"]
    assert ent.meta["compat_mode"] == "A"
    assert ent.meta["dominant_wait_class"] == "LWLOCK_EVENT"
    assert ent.meta["onset_shape"] == "sudden"
    assert "不调大 wal_buffers" in ent.meta["anti_patterns"]
    assert ent.meta["related_runbooks"] == ["RB-WAL-001"]
    assert ent.meta["action_conditions"]

    cases, _ = kbcases.load_cases(kb)
    docs = {d.id: d for d, _ in kbindexer.case_docs(cases, kb)}
    d = docs["case:S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers"]
    assert d.meta["dominant_wait_class"] == "LWLOCK_EVENT"
    assert d.meta["versions"] == ["505.2", "505.2.1.SPC0600"]
    assert "不调大 wal_buffers" in d.meta["anti_patterns"]


def test_import_template_and_case_markdown_write_extended_fields(tmp_path):
    tpl = kb_cases.CANDIDATE_TEMPLATE["case"]
    for key in ("versions", "compat_mode", "dominant_wait_class", "onset_shape",
                "anti_patterns", "related_runbooks", "action_conditions"):
        assert key in tpl

    md = kb_cases._case_markdown("S2-20260301-DEMOA-测试导入", {
        "title": "测试导入扩展字段", "system": "DEMOA", "occurred_at": "2026-03-01",
        "engine": "gaussdb", "severity": "S2", "primary_factor": "主因",
        "conclusion": "已确认", "objects": ["wal_buffers"], "signals": ["WALWriteLock"],
        "versions": ["505.2.1.SPC0600"], "compat_mode": "A", "dominant_wait_class": "LWLOCK_EVENT",
        "onset_shape": "sudden", "anti_patterns": ["不调大 wal_buffers"],
        "related_runbooks": ["RB-WAL-001"], "action_conditions": ["变更窗执行"],
        "expires_at": "<占位应忽略>",
        "sections": {"现场": "现象说明", "判断": "判断说明", "处置": "处置说明"},
    }, "sources/demo.docx#前言", "tester")
    p = _write(tmp_path / "S2-20260301-DEMOA-测试导入.md", md)
    parsed, errs = kbcases.parse_case(p.read_text(encoding="utf-8"), p)
    assert errs == [] and parsed is not None
    assert parsed.versions == ("505.2.1.SPC0600",)
    assert parsed.anti_patterns == ("不调大 wal_buffers",)
    assert parsed.expires_at == ""


# ---------------------------------------------------------------- 2. EnvQueryContext 构造

def test_env_context_from_wp2_env_profile():
    prof = EnvProfile(
        instance_key="demoa_primary",
        version_layer=VersionLayer(product="GaussDB 集中式", major="505.2", patch="505.2.1.SPC0600", compat_mode="A"),
        kb_context=KbContext(system="DEMOA"),
    )
    ctx = EnvQueryContext.from_env_profile(
        prof, dominant_wait_class="LWLOCK_EVENT", wait_events=("WALWriteLock",), error_codes=("GAUSS-05051",),
    )
    assert ctx.product == "GaussDB 集中式"
    assert ctx.version == "505.2.1.SPC0600"
    assert ctx.compat_mode == "A"
    assert ctx.system == "DEMOA"
    assert ctx.alias == "demoa_primary"
    assert ctx.dominant_wait_class == "LWLOCK_EVENT"
    assert ctx.wait_events == ("WALWriteLock",)
    assert ctx.error_codes == ("GAUSS-05051",)


def test_env_context_from_dict_and_overrides():
    ctx = EnvQueryContext.from_env_profile(
        {"product": "openGauss", "version": "5.0.3", "system": "DEMOB", "compat_mode": "pg"},
        signals="WALWriteLock, 锁等待", include_docsets=True,
    )
    assert ctx.product == "openGauss" and ctx.version == "5.0.3"
    assert ctx.compat_mode == "PG" and ctx.signals == ("WALWriteLock", "锁等待")
    assert ctx.include_docsets is True


# ---------------------------------------------------------------- 3. 加权公式单测

def test_layer_weight_local_strictly_beats_official_docset():
    ctx = EnvQueryContext(product="GaussDB 集中式", version="505.2", system="DEMOA")
    s_errata = kbenv.score_hit(0.60, "errata", {}, ctx)
    s_rule = kbenv.score_hit(0.60, "rule", {}, ctx)
    s_runbook = kbenv.score_hit(0.60, "runbook", {}, ctx)
    s_case = kbenv.score_hit(0.60, "case", {}, ctx)
    s_docset = kbenv.score_hit(0.60, "product", {"docset": "T505"}, ctx, is_docset=True)
    assert s_errata > s_rule == s_runbook > s_case > s_docset
    assert pytest.approx(s_errata, rel=1e-4) == 0.90
    assert pytest.approx(s_docset, rel=1e-4) == 0.60


def test_case_same_system_boosts_score_1_30x():
    ctx = EnvQueryContext(system="DEMOA")
    s_same = kbenv.score_hit(0.50, "case", {"system": "DEMOA"}, ctx)
    s_diff = kbenv.score_hit(0.50, "case", {"system": "DEMOB"}, ctx)
    assert pytest.approx(s_same / s_diff, rel=1e-3) == kbenv.CASE_SAME_SYSTEM


def test_case_version_match_boost_and_mismatch_penalty():
    ctx = EnvQueryContext(version="505.2.1.SPC0600")
    s_match = kbenv.score_hit(0.50, "case", {"versions": ["505.2"]}, ctx)
    s_none = kbenv.score_hit(0.50, "case", {}, ctx)
    s_miss = kbenv.score_hit(0.50, "case", {"versions": ["503.1"]}, ctx)
    assert s_match > s_none > s_miss
    assert pytest.approx(s_match / s_none, rel=1e-3) == kbenv.CASE_SAME_VERSION
    assert pytest.approx(s_miss / s_none, rel=1e-3) == kbenv.CASE_DIFF_VERSION


def test_case_compat_mode_match_and_mismatch():
    ctx = EnvQueryContext(compat_mode="A")
    s_match = kbenv.score_hit(0.50, "case", {"compat_mode": "A"}, ctx)
    s_any = kbenv.score_hit(0.50, "case", {"compat_mode": "ANY"}, ctx)
    s_diff = kbenv.score_hit(0.50, "case", {"compat_mode": "M"}, ctx)
    assert s_match > s_any > s_diff


def test_case_conclusion_strength_ordering():
    ctx = EnvQueryContext()
    s_ok = kbenv.score_hit(0.50, "case", {"conclusion": "已确认"}, ctx)
    s_guess = kbenv.score_hit(0.50, "case", {"conclusion": "推测"}, ctx)
    s_pend = kbenv.score_hit(0.50, "case", {"conclusion": "待验证"}, ctx)
    assert s_ok > s_guess > s_pend
    assert pytest.approx(s_ok / s_guess, rel=1e-3) == 1.25 / 0.90


def test_case_superseded_and_expired_penalties():
    ctx = EnvQueryContext()
    active = kbenv.score_hit(0.60, "case", {"conclusion": "已确认"}, ctx, today="2026-12-04")
    sup = kbenv.score_hit(0.60, "case", {"conclusion": "已确认", "superseded": ["旧处置"], "current": False},
                          ctx, today="2026-12-04")
    expired = kbenv.score_hit(0.60, "case", {"conclusion": "已确认", "expires_at": "2025-01-01"},
                              ctx, today="2026-12-04")
    assert active > expired > sup


def test_case_signal_and_dominant_wait_class_bonus_capped():
    ctx = EnvQueryContext(
        dominant_wait_class="LWLOCK_EVENT", onset_shape="sudden",
        wait_events=("WALWriteLock",), signals=("WALFlushWait", "单行日志"), objects=("wal_buffers",),
    )
    meta_none = {}
    meta_one = {"dominant_wait_class": "LWLOCK_EVENT"}
    meta_many = {
        "dominant_wait_class": "LWLOCK_EVENT", "onset_shape": "sudden",
        "signals": ["WALWriteLock", "WALFlushWait", "单行日志"], "objects": ["wal_buffers"],
    }
    s0 = kbenv.score_hit(0.50, "case", meta_none, ctx)
    s1 = kbenv.score_hit(0.50, "case", meta_one, ctx)
    s_max = kbenv.score_hit(0.50, "case", meta_many, ctx)
    assert s_max > s1 > s0
    assert pytest.approx((s_max / kbenv.LOCAL_DEFAULT_WEIGHT) - 0.50, rel=1e-3) == kbenv.SIGNAL_BONUS_CAP


# ---------------------------------------------------------------- 4. 官方文档集过滤与开关

def test_docset_applicability_unknown_defaults_false(tmp_path):
    cfg = kbconfig.load(tmp_path)
    assert cfg.docset_applicability_unknown is False


def test_docset_applies_filters_wrong_version_and_product():
    ctx = EnvQueryContext(product="GaussDB 集中式", version="505.2.1.SPC0600")
    assert kbenv.docset_applies({"product": "GaussDB 集中式", "versions": "505.2"}, ctx) is True
    assert kbenv.docset_applies({"product": "GaussDB 集中式", "versions": "503.1"}, ctx) is False
    assert kbenv.docset_applies({"product": "openGauss", "versions": "5.0.3"}, ctx) is False


def test_should_query_docsets_off_by_default_on_for_version_behavior_or_flag():
    ctx = EnvQueryContext(product="GaussDB 集中式", version="505.2")
    assert kbenv.should_query_docsets(ctx, "WALWriteLock 冲高") is False
    assert kbenv.should_query_docsets(ctx, "lockwait_timeout 默认值") is True
    assert kbenv.should_query_docsets(ctx, "报错 GAUSS-00012 怎么处理") is True
    assert kbenv.should_query_docsets(ctx, "WALWriteLock 冲高", include_docsets=True) is True
    assert kbenv.should_query_docsets(ctx, "lockwait_timeout 默认值", include_docsets=False) is False
    ctx_flag = EnvQueryContext(product="GaussDB 集中式", version="505.2", include_docsets=True)
    assert kbenv.should_query_docsets(ctx_flag, "任意查询") is True


# ---------------------------------------------------------------- 5. 本地缺陷匹配

def test_defect_match_hits_affected_version_with_signals(tmp_path):
    kb = _sample_kb(tmp_path)
    hits = kbdefect.match_defects(
        kb, product="GaussDB 集中式", version="505.2.1.SPC0600",
        wait_events=("WALWriteLock",), error_codes=("GAUSS-05051",),
    )
    assert [m.id for m in hits] == ["KD-5051"]
    m = hits[0]
    assert m.affected is True and "受影响" in m.verdict
    assert "GAUSS-05051" in m.matched_signals and "WALWriteLock" in m.matched_signals
    assert "505.2.2" in m.workaround


def test_defect_match_excludes_fixed_in_version(tmp_path):
    kb = _sample_kb(tmp_path)
    hits = kbdefect.match_defects(
        kb, product="GaussDB 集中式", version="505.2.2.SPC0100",
        wait_events=("WALWriteLock",), error_codes=("GAUSS-05051",),
    )
    assert hits == ()


def test_defect_match_excludes_unaffected_version_and_wrong_product(tmp_path):
    kb = _sample_kb(tmp_path)
    # 505.2 上不能命中 503 缺陷或 openGauss 缺陷
    hits_505 = kbdefect.match_defects(kb, product="GaussDB 集中式", version="505.2.1", query_text="WALWriteLock")
    ids = {m.id for m in hits_505}
    assert "KD-5051" in ids and "KD-5030" not in ids and "KD-0050" not in ids

    # openGauss 5.0.3 只命 KD-0050(YAML list 版本写法)
    hits_og = kbdefect.match_defects(kb, product="openGauss", version="5.0.3", wait_events=("WALWriteLock",))
    assert [m.id for m in hits_og] == ["KD-0050"]


def test_defect_match_profile_only_returns_version_affected_list(tmp_path):
    kb = _sample_kb(tmp_path)
    hits = kbdefect.match_defects(kb, product="GaussDB 集中式", version="505.2.1")
    assert [m.id for m in hits] == ["KD-5051"]
    assert hits[0].matched_signals == ()


def test_defect_match_missing_dir_returns_empty_safely(tmp_path):
    assert kbdefect.match_defects(tmp_path / "does-not-exist", version="505.2") == ()


def test_defect_match_handles_yaml_list_affected_versions():
    aff, verdict = kbdefect.defect_applicability(
        {"affected_versions": ["5.0.0", "5.0.3"], "fixed_in": "5.0.4", "applies": {"product": "openGauss"}},
        product="openGauss", version="5.0.3",
    )
    assert aff is True and "受影响" in verdict
    aff_fixed, verdict_fixed = kbdefect.defect_applicability(
        {"affected_versions": ["5.0.0", "5.0.3"], "fixed_in": "5.0.4", "applies": {"product": "openGauss"}},
        product="openGauss", version="5.0.4",
    )
    assert aff_fixed is False and "已含修复" in verdict_fixed


# ---------------------------------------------------------------- 6. 端到端环境感知检索

def test_e2e_canary_reverse_precedent_ranks_top1(tmp_path):
    kb = _sample_kb(tmp_path)
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", compat_mode="A",
        system="DEMOA", alias="demoa_primary", dominant_wait_class="LWLOCK_EVENT",
        onset_shape="sudden", wait_events=("WALWriteLock",), signals=("WALFlushWait",),
    )
    res = kbquery.search_with_env("WALWriteLock 冲高 登录响应变慢", ctx, kb_dir=kb)
    assert res.status.attached is True
    item = res.items[0]
    assert item.cases and item.cases[0].short_id == "S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers"
    if len(item.cases) > 1:
        assert item.cases[0].score > item.cases[1].score
    js_case = kbquery.result_to_dict(res)["items"][0]["cases"][0]
    assert "不调大 wal_buffers" in js_case["anti_patterns"]
    assert js_case["related_runbooks"] == ["RB-WAL-001"]
    assert js_case["action_conditions"]


def test_e2e_local_case_outranks_official_docset_even_with_docsets_enabled(tmp_path):
    kb = _sample_kb(tmp_path)
    _attach_docset(
        kb, "T505", "GaussDB 集中式", "505.2", "PD-T505-001",
        "WALWriteLock 与 wal_buffers 参数参考",
        "WALWriteLock 冲高与 wal_buffers 缓冲区默认参数配置参考说明,涉及 WALFlushWait 刷新。",
    )
    _attach_docset(
        kb, "T503", "GaussDB 集中式", "503.1", "PD-T503-001",
        "旧版 503 WALWriteLock 参数参考",
        "503.1 版本 WALWriteLock 与 wal_buffers 缓冲区参数参考说明。",
    )
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", compat_mode="A",
        system="DEMOA", dominant_wait_class="LWLOCK_EVENT", wait_events=("WALWriteLock",),
        include_docsets=True,
    )
    res = kbquery.search_with_env("WALWriteLock 冲高 wal_buffers", ctx, kb_dir=kb)
    item = res.items[0]
    prod_refs = [r for r in item.typed if r.kind == "product"]
    assert any(r.id == "product:PD-T505-001" for r in prod_refs), prod_refs
    assert all(r.id != "product:PD-T503-001" for r in prod_refs), "不适用版本的官方集必须被过滤"
    top_local = max(r.score for r in (list(item.cases) + list(item.clauses) + list(item.guides)))
    top_official = max(r.score for r in prod_refs)
    assert top_local > top_official, f"本地导入层分({top_local})必须高于官方文档集({top_official})"


def test_e2e_triage_hides_docsets_by_default_and_attaches_affected_defects(tmp_path):
    kb = _sample_kb(tmp_path)
    _attach_docset(
        kb, "T505", "GaussDB 集中式", "505.2", "PD-T505-001",
        "WALWriteLock 参数参考",
        "WALWriteLock 与 wal_buffers 缓冲区参数配置说明。",
    )
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", system="DEMOA",
        wait_events=("WALWriteLock",),
    )
    res = kbquery.search_with_env("WALWriteLock 冲高", ctx, kb_dir=kb, purpose="triage")
    item = res.items[0]
    assert not any(r.kind == "product" and r.meta.get("docset") for r in item.typed)
    defect_ids = [r.id for r in item.typed if r.kind == "defect"]
    assert "defect:KD-5051" in defect_ids
    assert "defect:KD-5030" not in defect_ids and "defect:KD-0050" not in defect_ids


def test_e2e_profile_preload_zero_query_returns_local_context(tmp_path):
    kb = _sample_kb(tmp_path)
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", system="DEMOA", alias="demoa_primary",
    )
    res = kbquery.search_with_env("", ctx, kb_dir=kb, purpose="profile")
    assert res.status.attached is True
    item = res.items[0]
    assert any(r.short_id == "GS-WAL-001" for r in item.clauses)
    assert any(r.kind == "errata" for r in item.guides)
    typed_ids = {r.id for r in item.typed}
    assert "profile:EP-DEMOA" in typed_ids
    assert "baseline:BL-DEMOA-WAL" in typed_ids
    assert "baseline:BL-DEMOB-WAL" not in typed_ids
    assert "defect:KD-5051" in typed_ids
    assert "defect:KD-5030" not in typed_ids


def test_e2e_superseded_case_ranked_after_active_case(tmp_path):
    kb = _sample_kb(tmp_path)
    # 建一个同系统同版本但被取代的旧案例 + 图边取代标记
    _write(kb / "cases" / "S1-20240101-DEMOA-WALWriteLock旧处置.md", """
---
id: S1-20240101-DEMOA-WALWriteLock旧处置
title: 早高峰 WALWriteLock 冲高旧处置
system: DEMOA
occurred_at: 2024-01-01
conclusion: 已确认
source: sources/old-wal.docx#前言
objects: [WALWriteLock, wal_buffers]
signals: [WALWriteLock 冲高, 登录响应变慢, WALFlushWait]
versions: ["505.2"]
dominant_wait_class: LWLOCK_EVENT
---
## 现场
早高峰 WALWriteLock 冲高导致登录响应变慢。
## 判断
单行日志提交导致 WALWriteLock 竞争。
## 处置
曾尝试调大 wal_buffers。
## 复发标志
WALWriteLock 冲高。
""")
    _write(kb / "graph" / "wal.yaml", """
- src: {kind: rootcause, name: 单行日志提交导致WALWriteLock竞争}
  rel: handled_by
  dst: {kind: action, name: 曾尝试调大wal_buffers}
  confidence: 1.0
  status: accepted
  source: cases/S1-20240101-DEMOA-WALWriteLock旧处置.md#处置
  case: S1-20240101-DEMOA-WALWriteLock旧处置
  valid_from: "2024-01-01"
  valid_to: "2025-10-10"
  superseded_by: S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers
""")
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", system="DEMOA",
        dominant_wait_class="LWLOCK_EVENT", wait_events=("WALWriteLock",),
    )
    res = kbquery.search_with_env("WALWriteLock 冲高 登录响应变慢", ctx, kb_dir=kb)
    ids = [c.short_id for c in res.items[0].cases]
    assert "S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers" in ids
    if "S1-20240101-DEMOA-WALWriteLock旧处置" in ids:
        assert ids.index("S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers") < ids.index("S1-20240101-DEMOA-WALWriteLock旧处置")


def test_kbsection_passes_env_ctx_backward_compatibly(tmp_path, monkeypatch):
    kb = _sample_kb(tmp_path)
    monkeypatch.setenv("GSDB_KB_DIR", str(kb))
    f = kbsection.Item(
        code="WAL_LOCK", dimension="wait", metric="WALWriteLock",
        value="82%", evidence="WALWriteLock 冲高 登录响应变慢 WALFlushWait", severity="🔴严重",
    )
    ctx = EnvQueryContext(
        product="GaussDB 集中式", version="505.2.1.SPC0600", system="DEMOA",
        dominant_wait_class="LWLOCK_EVENT", wait_events=("WALWriteLock",),
    )
    md_env, d_env = kbsection.section([f], env_ctx=ctx)
    assert kbsection.is_attached(d_env) and "S1-20251010-DEMOA-WALWriteLock冲高不调wal_buffers" in md_env
    # 不传 env_ctx 保持旧行为兼容
    md_legacy, d_legacy = kbsection.section([f])
    assert kbsection.is_attached(d_legacy) and md_legacy
