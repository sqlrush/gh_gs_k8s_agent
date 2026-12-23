"""混合检索编排 —— 按"发现"查库:词法 ∥ 向量 ∥ 图扩展 → RRF 融合 → 分类型 top-k → 阈值。

给两类调用方:
  · 诊断 skill 的脚本:`from_findings(findings)`——确定性入口,每条 finding 一组引用;
  · 会话里的模型:`from_text(q)`——纯问答路径。
两者都**永不抛异常**:知识库不可达 / 没配 / 没索引,都变成 KbStatus.attached=False + 原因,
由 render.py 写成「知识库未接入(原因)」——skill 本身照常。

检索层的两条纪律:
  · 向量给入口(像什么),图给链路(现象→根因→处置,只走 accepted、confidence=1 且生效的边;
    根因经 identified_as 落到登记过的已知缺陷时,按本实例版本标确认 / 疑似 / 待核对版本,见 defect_path.py);
  · 分数阈值——低于门槛整类返回空,由渲染层明写「无」,不凑数。
"""
from __future__ import annotations

import datetime
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import config as kbconfig
from . import defect_match as kbdefect
from . import defect_path as kbdpath
from . import env_weight as kbenv
from . import store_files as sf
from . import store_graph as sg
from . import store as spg
from . import supersede as kbsup
from . import store_sqlite as ssq
from . import syncstatus as kbsyncstatus
from . import text as kbtext
from .embed import Embedder, EmbedError
from .env_weight import EnvQueryContext
from .feature_recall import (
    FindingRefs,
    KbStatus,
    PathRef,
    QueryResult,
    RRF_K,
    Ref,
    SHORT_QUERY_TOKENS,
    Relevance,
    SimpleFinding,
    _short_query,
    cjk_phrase_hits,
    finding_label,
    finding_query_text,
    identifiers_in,
    is_strong_token,
    relevance,
    result_to_dict,
    rule_metadata,
    rrf,
)
from .indexer import read_state

# 三种模式,按环境里实际连得上什么自动感知(状态行「模式:」):
# 「向量库」= <kb>/index/store.sqlite(SQLite + sqlite-vec,2026-10-23 起;原高斯 / PG 向量库下线)
MODE_FULL = "向量库+图库"          # SQLite 索引 + Neo4j 都在
MODE_PG_FILEGRAPH = "向量库+图文件"  # SQLite 索引在,Neo4j 没配或不可达 → 路径改走 graph/*.yaml
MODE_PG_ONLY = "向量库"            # SQLite 索引在,没有任何图(只在测试替身里出现)
MODE_FILES = "文件"                # 还没建索引 / 打不开 → 整个检索走 <kb>/ 文件(词法 + 图文件)

TIME_BUDGET_S = 3.0


# ---------------------------------------------------------------- session

def open_store(cfg: kbconfig.KbConfig) -> Tuple[Optional[ssq.SqliteStore], str]:
    """(SQLite 索引, 打不开的原因)。还没建 / 打不开 / 格式旧了 都不抛,原因带回去,调用方退到文件模式。"""
    try:
        store = ssq.SqliteStore.open_readonly(ssq.store_path(cfg.kb_dir), dims=cfg.embeddings.dims)
    except spg.StoreError as exc:
        return None, str(exc)
    try:
        if not store.has_index():
            store.close()
            return None, "索引是旧格式或不完整(要重建索引)"
    except spg.StoreError as exc:
        store.close()
        return None, str(exc)
    return store, ""


def _graph_files(kb: pathlib.Path) -> Optional[sf.FileGraph]:
    try:
        return sf.load_graph(kb)
    except Exception:            # 文件树本身坏到组不出图:没有图,状态行会写出来
        return None


def open_graph(cfg: kbconfig.KbConfig, lookup: Callable[[str], str]) -> Tuple[Optional[object], str]:
    """(图, 退到图文件的原因)。Neo4j 通就用 Neo4j(原因为空);没配或不可达就退到 graph/*.yaml 组的内存图。"""
    if cfg.store.graph is None:
        return _graph_files(cfg.kb_dir), "kb.yaml 未配置 store.graph"
    try:
        gpw = lookup(cfg.store.graph.credential)
        graph = sg.GraphStore(cfg.store.graph.url, cfg.store.graph.user, gpw,
                              database=cfg.store.graph.database, timeout_s=5.0)
        graph.ping()
        return graph, ""
    except Exception as exc:
        return _graph_files(cfg.kb_dir), f"Neo4j 不可用:{exc}"


class KbSession:
    """一次调用内共用的连接。open() 永不抛:连不上就退到文件模式;目录不存在 / kb.yaml 无效才是 attached=False。"""

    def __init__(self, cfg: Optional[kbconfig.KbConfig], pg: Optional["ssq.SqliteStore"],
                 graph: Optional[sg.GraphStore], embedder: Optional[Embedder],
                 reason: str = "", notes: Sequence[str] = (), graph_reason: str = ""):
        self.cfg = cfg
        self.pg = pg            # 检索用的存储:SqliteStore,或文件模式的 FileStore(名字沿用旧的 pg)
        self.graph = graph
        self.embedder = embedder
        self.reason = reason
        self.graph_reason = graph_reason
        self.notes: List[str] = list(notes)
        self._vector_failed = False
        self.alias = ""                 # 当前连接别名(诊断 skill 的会话),用来匹配环境画像
        self._catalog = None
        self._triples = None
        # 官方文档集:各自的索引、单独的候选池(几万块官方文档不许把本行的规范与案例挤出候选)
        self.docsets: List[Tuple[Any, "ssq.SqliteStore", bool]] = []

    # --- 八类知识 / 分层(条目元数据从文件现读;拿不到就当没有,检索照常)---------------

    def catalog(self):
        if self._catalog is None and self.cfg is not None:
            from . import catalog as kbcat
            try:
                self._catalog = kbcat.load(self.cfg.kb_dir)
            except Exception as exc:                      # noqa: BLE001  坏文件不许炸掉 skill
                self.notes.append(f"条目目录读取失败:{exc}")
                self._catalog = kbcat.Catalog(entries=(), topics=())
        return self._catalog

    def triples(self):
        if self._triples is None and self.cfg is not None:
            from . import graphfiles as gf
            try:
                cases = [e.id for e in self.catalog().entries if e.type == "case"]
                self._triples, _ = gf.load_triples(self.cfg.kb_dir, case_ids=cases)
            except Exception:                             # noqa: BLE001
                self._triples = []
        return self._triples or []

    def profile(self):
        """当前连接别名对应的画像条目(没有别名 / 没登记就是 None)。"""
        if not self.alias or self.catalog() is None:
            return None
        from . import catalog as kbcat
        return kbcat.profile_for_alias(self.catalog(), self.alias)

    def topics_for_finding(self, f: Any) -> Tuple[str, ...]:
        from . import topics as kbtopics
        cat = self.catalog()
        if cat is None:
            return ()
        return kbtopics.finding_topics(str(getattr(f, "code", "") or ""), str(getattr(f, "dimension", "") or ""),
                                       finding_query_text(f), cat.topics)

    def topics_for_text(self, q: str) -> Tuple[str, ...]:
        from . import topics as kbtopics
        cat = self.catalog()
        return kbtopics.infer_topics(q, cat.topics) if cat is not None else ()

    def l0_lines(self) -> Tuple[str, ...]:
        """L0 摘要两行:本实例画像(或没登记)、八类知识各多少。为 0 的类型如实说未登记。"""
        from . import catalog as kbcat
        cat = self.catalog()
        if cat is None:
            return ()
        lines: List[str] = []
        prof = self.profile()
        if prof is not None:
            m = prof.meta
            lines.append(f"> 本实例({self.alias}):{prof.id}《{prof.title}》{m.get('product', '')} {m.get('version', '')}"
                         f" · {m.get('deployment', '部署形态未写')}")
        elif self.alias:
            lines.append(f"> 本实例({self.alias}):未登记环境画像——条目的产品系列 / 版本适用性按「未知」处理")
        c = kbcat.type_counts(cat)
        official = len(cat.from_docset())
        parts = [("规范", c.get("norm", 0) + c.get("errata", 0)), ("案例", c.get("case", 0)), ("画像", c.get("profile", 0)),
                 ("基线", c.get("baseline", 0)), ("缺陷", c.get("defect", 0)), ("手册", c.get("runbook", 0)),
                 ("产品文档", c.get("product", 0)), ("Wiki", c.get("wiki", 0))]
        lines.append("> 已登记:" + " · ".join(f"{k} {v}" + (f"(含官方文档集 {official})" if k == "产品文档" and official else "")
                                             for k, v in parts)
                     + "(为 0 的如实说「本行未登记」)· 总索引 `kb.py overview`")
        if official and self.cfg is not None and self.cfg.docset_applicability_unknown:
            lines.append("> ⚠ 测试开关开着:官方文档集对所有实例都按「适用性未知」处理(只许在测试环境)")
        return tuple(lines)

    def _open_docsets(self) -> None:
        """装好的官方文档集逐套只读打开;向量只在该套是用同一个嵌入模型算的时候用(否则只走关键词,说明原因)。"""
        if self.cfg is None:
            return
        from . import docset as kbdocset
        for ds in kbdocset.installed(self.cfg.kb_dir):
            if not ds.index_path.is_file():
                self.notes.append(f"官方文档集 {ds.code}:还没建索引,检索不到")
                continue
            try:
                store = ssq.SqliteStore.open_readonly(ds.index_path, dims=self.cfg.embeddings.dims)
            except spg.StoreError as exc:
                self.notes.append(f"官方文档集 {ds.code}:{exc}")
                continue
            model = store.meta_get("embed_model") or ""
            vec_ok = bool(self.embedder is not None and store.capabilities().vector and model
                          and model == self.embedder.model)
            if self.embedder is not None and model and model != self.embedder.model:
                self.notes.append(f"官方文档集 {ds.code}:向量是 {model} 算的,本库配的是 {self.embedder.model},"
                                  "这套文档本次只走关键词(导入环境跑 `kb.py index` 会按本库模型重算)")
            self.docsets.append((ds, store, vec_ok))

    @classmethod
    def open(cls, kb_dir: Optional[pathlib.Path] = None,
             password_lookup: Optional[Callable[[str], str]] = None) -> "KbSession":
        kb = pathlib.Path(kb_dir) if kb_dir else kbconfig.resolve_kb_dir(None)
        if not kb.is_dir():
            return cls(None, None, None, None, reason=f"知识库目录不存在:{kb}")
        try:
            cfg = kbconfig.load(kb)
        except kbconfig.KbConfigError as exc:
            return cls(None, None, None, None, reason=f"kb.yaml 无效:{exc}")
        lookup = password_lookup or _default_password_lookup
        pg, why = open_store(cfg)
        if pg is None:
            return cls._open_files(cfg, why)

        graph, graph_reason = open_graph(cfg, lookup)
        notes: List[str] = []
        embedder: Optional[Embedder] = None
        caps = pg.capabilities()
        if caps.vector:
            try:
                embedder = Embedder.from_config(cfg)
                if embedder is None:
                    notes.append("向量:未启用(kb.yaml 未配 embeddings)")
            except (EmbedError, kbconfig.KbConfigError) as exc:
                notes.append(f"向量:未启用({exc})")
        else:
            notes.append("向量:未启用(%s)" % (pg.vector_note or "sqlite-vec 不可用"))
        session = cls(cfg, pg, graph, embedder, notes=notes, graph_reason=graph_reason)
        session._open_docsets()
        return session

    @classmethod
    def _open_files(cls, cfg: kbconfig.KbConfig, reason: str) -> "KbSession":
        """文件模式:<kb>/ 文件上做词法检索,路径走 graph/*.yaml;原因写进状态行,不藏。"""
        try:
            fs = sf.FileStore.load(cfg.kb_dir)
        except Exception as exc:
            return cls(cfg, None, None, None, reason=f"{reason};文件模式加载失败:{exc}")
        from . import docset as kbdocset
        has_docsets = bool(kbdocset.installed(cfg.kb_dir))
        if not fs.has_index() and not has_docsets:
            # 装完还没导入任何材料:整节写「未接入(空库)」就够了,不要给每条发现挂一串「无」。
            return cls(cfg, None, None, None, reason=f"知识库是空的(还没导入任何规范或工单;{reason})")
        # 本行库还没索引、但标准知识库(官方文档集)装好了:官方文档照样能查,向量按配置用(本行池走文件模式)
        embedder: Optional[Embedder] = None
        if has_docsets:
            try:
                embedder = Embedder.from_config(cfg)
            except (EmbedError, kbconfig.KbConfigError):
                embedder = None
        session = cls(cfg, fs, fs.graph, embedder, reason=reason, notes=["向量:未启用(文件模式无向量)"])
        session._open_docsets()
        return session

    def close(self) -> None:
        if self.pg is not None:
            self.pg.close()
        for _ds, store, _v in self.docsets:
            store.close()
        self.docsets = []

    @property
    def attached(self) -> bool:
        return self.pg is not None

    @property
    def mode(self) -> str:
        if self.pg is None:
            return ""
        if isinstance(self.pg, sf.FileStore):
            return MODE_FILES
        if self.graph is None:
            return MODE_PG_ONLY
        return MODE_PG_FILEGRAPH if isinstance(self.graph, sf.FileGraph) else MODE_FULL

    def status(self) -> KbStatus:
        # 诊断环境首轮同步还没完成(v1.6.1):如实说「知识库同步中」,按已经到的部分作答 —— 不说「未接入」、不悄悄给空结果
        sync = kbsyncstatus.syncing_note()
        if not self.attached or self.cfg is None or self.pg is None:
            return KbStatus(attached=False, reason=self.reason or "未接入", sync=sync)
        counts = self.pg.counts()
        state = read_state(self.cfg.kb_dir) or {}
        version = ""
        try:
            version = (self.cfg.kb_dir / "VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        caps = self.pg.capabilities()
        if caps.vector and self.embedder is not None:
            total, done = self.pg.coverage()
            engine = self.pg.meta_get("vector_engine") or "vector"
            pct = f"{done * 100 // total}%" if total else "0%"
            vector = f"{engine}(覆盖 {pct})" + ("·本次超时未用" if self._vector_failed else "")
        else:
            vector = next((n.split(":", 1)[1] for n in self.notes if n.startswith("向量:")), "未启用")
        mode = self.mode
        return KbStatus(attached=True, reason=self.reason if mode == MODE_FILES else "",
                        version=version or str(state.get("kb_version", "")),
                        counts=counts, vector=vector, graph=self._graph_label(), mode=mode, l0=self.l0_lines(), sync=sync)

    def _graph_label(self) -> str:
        if self.graph is None:
            # 「加载不出来」和「没配」是两回事,别显示成同一句
            if self.graph_reason:
                return self.graph_reason
            return next((n.split(":", 1)[1] for n in self.notes if n.startswith("图:")), "未配置")
        if isinstance(self.graph, sf.FileGraph):
            n = self.graph.counts().get("edges.confirmed", 0)
            return f"图文件 {n} 条已确认边" + (f"({self.graph_reason})" if self.graph_reason else "")
        try:
            c = self.graph.counts()
        except sg.GraphStoreError as exc:
            return f"不可用({exc})"
        label = f"Neo4j {c.get('edges.confirmed', 0)} 条已确认边"
        if c.get("edges.no_status"):
            # 旧版索引写的边不带 status,不进路径(拿不准就不进);不点明的话,路径小节全是「无」却看不出原因。
            # 措辞不带命令:状态行会进诊断报告,而诊断环境里没有导入命令。
            label += f"({c['edges.no_status']} 条边是旧版索引写的、不带 status,不进路径;重建索引后恢复)"
        return label

    # --- 检索 -------------------------------------------------------------

    def search(self, key: str, label: str, q_text: str, objects: Sequence[str] = (),
               free_text: bool = False, topics: Sequence[str] = (),
               env_ctx: Optional[EnvQueryContext] = None,
               include_docsets: Optional[bool] = None) -> FindingRefs:
        """free_text:用户自己问的话(kb.py query --q)。很短的问题(「死锁」「连接数」)没有强 token,
        按诊断发现那套绝对门槛一条都过不了;这时词全部命中就算相关(见 _relevant)。
        env_ctx:可选环境感知上下文;传入时启用本地优先加权、环境条件打分与官方文档集版本过滤。"""
        if not self.attached or self.cfg is None or self.pg is None:
            return FindingRefs(key=key, label=label, query=q_text)
        th = self.cfg.thresholds
        started = time.monotonic()
        notes: List[str] = []
        merged_objs = tuple(objects) + (env_ctx.query_objects() if env_ctx is not None else ())
        idents = identifiers_in(q_text + " " + " ".join(merged_objs))
        tokens = kbtext.query_tokens(q_text + " " + " ".join(merged_objs))
        if free_text and not _short_query(tokens):
            tokens = list(dict.fromkeys([*tokens, *kbtext.symptom_tokens(q_text)]))

        emb: Optional[List[float]] = None
        if self.embedder is not None:
            try:
                emb = self.embedder.embed_one(q_text, timeout_s=self.cfg.embeddings.query_timeout_s)
            except Exception:
                emb = None
            if emb is None:
                self._vector_failed = True
                notes.append("向量本次超时/失败,只用词法 + 图")

        lex_result = self._safe(lambda: self.pg.search_chunks_lexical(tokens, k=30))
        lex = lex_result or []
        vec = self._safe(lambda: self.pg.search_chunks_vector(emb, k=30)) if emb is not None else None
        fused = rrf([lex, vec] if vec is not None else [lex])
        by_kind: Dict[str, List[Tuple[float, spg.Hit]]] = {}
        seen_docs: Dict[str, float] = {}
        # 两遍:先绝对门槛(强 token + 覆盖),再在幸存者里取同类最高分做相对门槛——
        # 参照分若来自一个高分但不相关的命中,真正相关的反而会被相对门槛砍掉。
        survivors = [(score, hit, lex_s, vec_s) for (score, hit, lex_s, vec_s) in fused.values()
                     if self._relevant(tokens, hit, lex_s, vec_s, free_text)]
        best_lex: Dict[str, float] = {}
        for _score, hit, lex_s, _vec_s in survivors:
            best_lex[hit.kind] = max(best_lex.get(hit.kind, 0.0), lex_s)
        for score, hit, lex_s, vec_s in survivors:
            if vec_s < th.vector_min and lex_s < best_lex.get(hit.kind, 0.0) * th.relative_floor:
                continue
            if score > seen_docs.get(hit.doc_id, -1.0):
                seen_docs[hit.doc_id] = score
                by_kind.setdefault(hit.kind, [])
                by_kind[hit.kind] = [(s, h) for s, h in by_kind[hit.kind] if h.doc_id != hit.doc_id] + [(score, hit)]
        query_ds = (kbenv.should_query_docsets(env_ctx, q_text, include_docsets=include_docsets)
                    if env_ctx is not None else (include_docsets is not False))
        if query_ds:
            for score, hit in self._docset_hits(tokens, emb, free_text, th, env_ctx=env_ctx):
                by_kind.setdefault("product", []).append((score, hit))
        if env_ctx is not None:
            by_kind = self._apply_env_weights(by_kind, th, env_ctx)
        else:
            for k in by_kind:
                by_kind[k].sort(key=lambda p: (-p[0], p[1].doc_id))

        floor_scale = 0.0 if env_ctx is not None else 1.0
        clauses = self._refs(by_kind.get("rule", []), th.clause * floor_scale, th.top_clause)
        # 处置全部被取代的案例排到后面(先过门槛再排,门槛判断不受影响):旧做法仍可追溯,但不能排在现行做法前面
        case_floor = th.case * floor_scale
        case_pool = sorted((p for p in by_kind.get("case", []) if p[0] >= case_floor),
                           key=lambda p: (kbsup.fully_superseded(p[1].meta or {}), -p[0], p[1].doc_id))
        cases = self._refs(case_pool, case_floor, th.top_case, with_sections=True)
        raws = self._refs(by_kind.get("raw", []), th.chunk * floor_scale, th.top_raw)
        # 修正(errata)排在指南前面:库内优先级 修正 > 条款 > 指南,检索结果的顺序要和契约一致
        errata_first = sorted(by_kind.get("guide", []) + by_kind.get("errata", []),
                              key=lambda p: (p[1].kind != "errata", -p[0], p[1].doc_id))
        guides = self._refs(errata_first, th.chunk * floor_scale, th.top_guide)
        typed = self._typed_refs(by_kind, th, free_text, env_ctx=env_ctx)

        # 图:现象节点 → 路径;对象 → 条款
        paths: List[PathRef] = []
        graph_state = "absent" if self.graph is None else "budget"
        if self.graph is not None and time.monotonic() - started < TIME_BUDGET_S:
            nodes = self._safe(lambda: self.pg.search_nodes_lexical(tokens, k=10, kinds=["symptom"]))
            nl = nodes or []
            nv = self._safe(lambda: self.pg.search_nodes_vector(emb, k=10, kinds=["symptom"])) if emb is not None else None
            nfused = rrf([nl, nv] if nv is not None else [nl])
            node_ok = [(i, s, h, l, v) for i, (s, h, l, v) in nfused.items()
                       if self._relevant(tokens, h, l, v, free_text)]
            best_node = max((l for (_i, _s, _h, l, _v) in node_ok), default=0.0)
            symptom_ids = [i for i, s, h, l, v in sorted(node_ok, key=lambda p: -p[1])
                           if s >= th.symptom and (v >= th.vector_min or l >= best_node * th.node_relative_floor)][:3]
            today = datetime.date.today().isoformat()
            hits = self._safe(lambda: self.graph.paths(symptom_ids, today=today))
            graph_state = "ok" if nodes is not None and hits is not None else "error"
            # 按现象的匹配名次排,同一现象内再按案例支持数——不能让弱匹配的现象靠案例多挤到前面
            rank = {sid: i for i, sid in enumerate(symptom_ids)}
            hits = sorted(hits or [], key=lambda p: (rank.get(p.symptom_id, 99), -len(p.cases)))
            for p in hits[:th.top_path]:
                paths.append(PathRef(symptom=p.symptom, rootcause=p.rootcause, action=p.action,
                                     cases=tuple(c.split(":", 1)[1] if c.startswith("case:") else c for c in p.cases),
                                     sources=p.sources))
            dpaths, dnotes = kbdpath.path_refs(self.graph, symptom_ids, today, self.catalog, lambda: self._env_meta(env_ctx),
                                               limit=th.top_path, safe=self._safe)
            paths, notes = paths + dpaths, notes + dnotes
            if idents:
                node_ids = [f"{kind}:{i}" for i in idents for kind in ("object", "guc", "wait_event", "error")]
                clause_map = self._safe(lambda: self.graph.clauses_for(node_ids)) or {}
                extra = [cid for ids in clause_map.values() for cid in ids]
                have = {c.id for c in clauses}
                extra_docs = self._safe(lambda: self.pg.docs_by_ids(
                    [f"rule:{c.split(':', 1)[1]}" for c in extra if f"rule:{c.split(':', 1)[1]}" not in have])) or {}
                for doc in extra_docs.values():
                    clauses = clauses + (Ref(id=doc.id, kind="rule", title=doc.title, score=1.0,
                                             source=doc.source, meta=doc.meta),)

        hints: Tuple[str, ...] = ()
        if topics and self.catalog() is not None:
            from . import layers as kblayers
            try:
                hints = tuple(kblayers.hint_lines(self.catalog(), self.triples(), list(topics)))
            except Exception:                             # noqa: BLE001  提示是附加的,失败不影响引用
                hints = ()
        refs = FindingRefs(key=key, label=label, query=q_text, clauses=tuple(clauses), cases=tuple(cases),
                           paths=tuple(paths), raws=tuple(raws), guides=tuple(guides), notes=tuple(notes),
                           typed=typed, topics=tuple(topics), hints=hints)
        sys.audit("gsdb.kb.search", lex_result is not None, graph_state, refs)
        if not refs.clauses and not refs.cases and not refs.paths:
            self._log_miss(key, q_text)
        return refs

    def _apply_env_weights(self, by_kind: Dict[str, List[Tuple[float, spg.Hit]]],
                           th: Any, env_ctx: EnvQueryContext) -> Dict[str, List[Tuple[float, spg.Hit]]]:
        """先按原始分数过门槛并剔除版本不适用条目,再叠加环境感知倍率并重排。"""
        from . import versions as kbversions
        floors = {"rule": th.clause, "case": th.case}
        today = datetime.date.today().isoformat()
        pmeta = self._env_meta(env_ctx)
        weighted: Dict[str, List[Tuple[float, spg.Hit]]] = {}
        for kind, items in by_kind.items():
            floor = floors.get(kind, th.chunk)
            rows: List[Tuple[float, spg.Hit]] = []
            for base_score, hit in items:
                if base_score < floor:
                    continue
                meta = hit.meta or {}
                if kind in ("case", "rule") and pmeta and kbversions.judge(dict(meta), pmeta).state == kbversions.NOT_APPLICABLE:
                    continue
                w_score = kbenv.score_hit(base_score, hit.kind, meta, env_ctx,
                                          is_docset=bool(meta.get("docset")), today=today)
                rows.append((w_score, hit))
            rows.sort(key=lambda p: (-p[0], p[1].doc_id))
            weighted[kind] = rows
        return weighted

    def search_with_env(self, key: str, label: str, q_text: str, env_ctx: EnvQueryContext,
                        *, purpose: str = "triage", include_docsets: Optional[bool] = None,
                        free_text: bool = False, topics: Sequence[str] = ()) -> FindingRefs:
        """环境感知检索:前置建档(profile)与首诊并行(triage)共用,自动合并本地零延迟缺陷匹配。"""
        prev_alias = self.alias
        if env_ctx.alias and not self.alias:
            self.alias = env_ctx.alias
        try:
            if not self.attached or self.cfg is None:
                return FindingRefs(key=key, label=label, query=q_text)
            if purpose == "profile" and not (q_text or "").strip():
                return self._profile_preload(key, label, env_ctx)
            eff_topics = tuple(topics) or (self.topics_for_text(q_text) if q_text else ())
            eff_free_text = free_text or (purpose == "triage")
            # search 已从 env_ctx 取出对象和等待事件；首诊额外用实测状态补充词法检索。
            refs = self.search(key, label, q_text, objects=env_ctx.signals if purpose == "triage" else (),
                               free_text=eff_free_text, topics=eff_topics,
                               env_ctx=env_ctx, include_docsets=include_docsets)
            # 证据特征先例召回:即使用户仅给短词或换词,只要主等待类/阻塞链/状态/对象/版本特征吻合,
            # 也稳定带出相似本地案例供对比区分证据。
            if purpose != "profile":
                merged_cases = self._merge_feature_precedents(refs.cases, q_text, env_ctx)
                if merged_cases != refs.cases:
                    refs = FindingRefs(**{**refs.__dict__, "cases": merged_cases})
            matched = kbdefect.match_defects(
                self.cfg.kb_dir,
                product=env_ctx.product,
                version=env_ctx.version,
                signals=() if purpose == "profile" else env_ctx.signals,
                wait_events=() if purpose == "profile" else env_ctx.wait_events,
                error_codes=() if purpose == "profile" else env_ctx.error_codes,
                query_text="" if purpose == "profile" else q_text,
                catalog=self.catalog(),
            )
            if not matched:
                return refs
            merged_typed = self._merge_defect_matches(refs.typed, matched, env_ctx)
            return FindingRefs(**{**refs.__dict__, "typed": merged_typed})
        finally:
            self.alias = prev_alias

    def _merge_feature_precedents(
        self,
        existing: Tuple[Ref, ...],
        q_text: str,
        env_ctx: EnvQueryContext,
    ) -> Tuple[Ref, ...]:
        """按结构化证据特征(主等待类、信号、对象、版本)补充召回相似本地先例并按环境加权排序。"""
        from . import feature_recall as kbfrec
        if self.cfg is None:
            return existing
        return kbfrec.merge_feature_precedents(
            cat=self.catalog(),
            top_case=self.cfg.thresholds.top_case,
            existing=existing,
            q_text=q_text,
            env_ctx=env_ctx,
            load_sections=lambda did: (self._safe(lambda: self.pg.doc_sections(did)) or {}) if self.pg else {},
            make_ref=Ref,
        )

    def _profile_preload(self, key: str, label: str, env_ctx: EnvQueryContext) -> FindingRefs:
        """建档前置检索:零词法开销拉取本地匹配的 profile/baseline/norm(rule)/errata/defect。"""
        from . import feature_recall as kbfrec
        return kbfrec.build_profile_preload(
            cat=self.catalog(),
            kb_dir=self.cfg.kb_dir if self.cfg else None,
            thresholds=self.cfg.thresholds if self.cfg else None,
            prof=self.profile(),
            key=key,
            label=label,
            env_ctx=env_ctx,
            make_ref=Ref,
            merge_defects=self._merge_defect_matches,
            make_finding_refs=FindingRefs,
        )

    @staticmethod
    def _merge_defect_matches(existing: Tuple[Ref, ...], matches: Sequence[kbdefect.DefectMatch],
                              env_ctx: EnvQueryContext) -> Tuple[Ref, ...]:
        """用受影响缺陷匹配结果补全并替代已修复/无关缺陷,保持本地缺陷前置可见。"""
        kept = [r for r in existing if r.kind != "defect"]
        seen = set()
        defect_refs: List[Ref] = []
        for m in matches:
            doc_id = f"defect:{m.id}"
            if doc_id in seen:
                continue
            seen.add(doc_id)
            w_score = kbenv.score_hit(m.score, "defect", {"affected_versions": m.affected_versions}, env_ctx)
            defect_refs.append(Ref(
                id=doc_id, kind="defect", title=m.title, score=round(w_score, 3),
                snippet=(m.workaround or m.summary)[:160], source=m.file,
                meta={"_applies": m.verdict, "vendor_status": m.vendor_status,
                      "fixed_in": m.fixed_in, "affected_versions": m.affected_versions,
                      "matched_signals": list(m.matched_signals), "summary": m.summary,
                      "workaround": m.workaround},
            ))
        return tuple(defect_refs + kept)

    def _docset_hits(self, tokens: Sequence[str], emb: Optional[List[float]], free_text: bool, th: Any,
                     env_ctx: Optional[EnvQueryContext] = None) -> List[Tuple[float, spg.Hit]]:
        """官方文档集的候选池:每套单独取「关键词前 12 + 向量前 12」,门槛与本地池同一套,相对门槛只在本池里比。"""
        out: List[Tuple[float, spg.Hit]] = []
        for ds, store, vec_ok in self.docsets:
            if env_ctx is not None and not kbenv.docset_applies(ds.manifest, env_ctx):
                continue
            lex = self._safe(lambda: store.search_chunks_lexical(tokens, k=12)) or []
            vec = self._safe(lambda: store.search_chunks_vector(emb, k=12)) if emb is not None and vec_ok else None
            fused = rrf([lex, vec] if vec is not None else [lex])
            survivors = [(s, h, ls, vs) for (s, h, ls, vs) in fused.values() if self._relevant(tokens, h, ls, vs, free_text)]
            best = max((ls for _s, _h, ls, _vs in survivors), default=0.0)
            seen: Dict[str, Tuple[float, spg.Hit]] = {}
            for s, h, ls, vs in survivors:
                if vs < th.vector_min and ls < best * th.relative_floor:
                    continue
                if s > seen.get(h.doc_id, (-1.0, h))[0]:
                    seen[h.doc_id] = (s, h)
            out += list(seen.values())
        return out

    def _typed_refs(self, by_kind: Dict[str, List[Tuple[float, spg.Hit]]], th: Any, free_text: bool,
                    env_ctx: Optional[EnvQueryContext] = None) -> Tuple[Ref, ...]:
        """六类类型化条目:每类最多 top_typed 条;按本实例画像标适用性——不适用的降到同类末尾、写明理由,不丢。
        别的系统的基线与本实例无关,直接不出;画像只在纯问答里出(诊断时 L0 已经写了本实例的画像)。"""
        from . import versions as kbversions
        pmeta: Optional[Dict[str, Any]] = self._env_meta(env_ctx) or None
        out: List[Ref] = []
        floor = 0.0 if env_ctx is not None else th.chunk
        for kind in spg.TYPED_KINDS:
            if kind == "profile" and not free_text:
                continue
            refs = list(self._refs(by_kind.get(kind, []), floor, th.top_typed + 2))
            labeled = []
            for r in refs:
                meta = dict(r.meta)
                if kind == "baseline" and pmeta and meta.get("system") and meta.get("system") != pmeta.get("system"):
                    continue
                if kind == "defect":
                    affected, verdict_text = kbdefect.defect_applicability(
                        meta, product=str((pmeta or {}).get("product") or ""),
                        version=str((pmeta or {}).get("version") or ""),
                    )
                    if env_ctx is not None and affected is False:
                        continue
                    meta["_applies"] = verdict_text if env_ctx is not None else kbversions.defect_verdict(meta, pmeta)
                    verdict = kbversions.Verdict(kbversions.NOT_APPLICABLE if affected is False else kbversions.APPLICABLE)
                elif meta.get("docset") and self.cfg is not None and self.cfg.docset_applicability_unknown:
                    verdict = kbversions.Verdict(kbversions.UNKNOWN, "测试开关:官方文档适用性按未知处理")
                    meta["_applies"] = verdict.label
                else:
                    verdict = kbversions.judge(meta, pmeta)
                    meta["_applies"] = verdict.label
                labeled.append((verdict.state == kbversions.NOT_APPLICABLE, Ref(**{**r.__dict__, "meta": meta})))
            labeled.sort(key=lambda p: p[0])
            out += [r for _bad, r in labeled[:th.top_typed]]
        return tuple(out)

    def _env_meta(self, env_ctx: Optional[EnvQueryContext]) -> Dict[str, Any]:
        """本实例画像(按连接别名)叠加首诊实测的产品 / 版本:版本适用性(条目、缺陷路径)都按它判。"""
        prof = self.profile()
        return {**(dict(prof.meta) if prof is not None else {}), **((env_ctx.profile_meta() if env_ctx else None) or {})}

    def _relevant(self, tokens: Sequence[str], hit: spg.Hit, lex_s: float, vec_s: float,
                  free_text: bool = False) -> bool:
        """绝对门槛:向量够像直接过;否则词法原始分要过下限,且命中至少一个强 token 并命中 ≥2 个
        查询 token(或覆盖率达标)。相对门槛(同类最高分的比例)由调用方在幸存者里做。

        用户自己问的短问题(≤ SHORT_QUERY_TOKENS 个词、至少一个中文二元组或整词)词全部命中也算:
        「死锁」「连接数」「主从切换」没有强 token,不开向量时(现场的默认)以前一条都查不到。
        诊断发现生成的查询是长证据,不走这一条 —— 泛词误召回的防线照旧。"""
        th = self.cfg.thresholds if self.cfg else kbconfig.Thresholds()
        if vec_s >= th.vector_min:
            return True
        if lex_s < th.lexical_min:
            return False
        r = relevance(tokens, f"{hit.title} {hit.content}")
        if free_text and _short_query(tokens) and r.coverage >= 1.0:
            return True
        return r.strong >= 1 and (r.matched >= 2 or r.coverage >= th.min_coverage)

    def _refs(self, ranked: Sequence[Tuple[float, spg.Hit]], floor: float, top: int,
              with_sections: bool = False) -> Tuple[Ref, ...]:
        out: List[Ref] = []
        for score, hit in ranked:
            if score < floor or len(out) >= top:
                break
            sections = self._safe(lambda: self.pg.doc_sections(hit.doc_id)) if with_sections else None
            snippet = hit.content.split("\n", 1)[1] if " › " in hit.content.split("\n", 1)[0] else hit.content
            out.append(Ref(id=hit.doc_id, kind=hit.kind, title=hit.title, score=round(score, 3),
                           snippet=snippet[:160], source=hit.source, meta=hit.meta, sections=sections or {}))
        return tuple(out)

    def _safe(self, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except (spg.StoreError, sg.GraphStoreError, OSError) as exc:
            self.notes.append(f"检索降级:{exc}")
            return None

    def _log_miss(self, key: str, q_text: str) -> None:
        if self.cfg is None:
            return
        try:
            path = self.cfg.kb_dir / "index" / "misses.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(f"{datetime.date.today().isoformat()}\t{key}\t{q_text[:80]}\n")
        except OSError:
            pass


def _default_password_lookup(name: str) -> str:
    from ..credential import load_secret
    return load_secret(name)


def section_for(findings: Sequence[Any], kb_dir: Optional[pathlib.Path] = None,
                alias: str = "", env_ctx: Optional[EnvQueryContext] = None) -> Tuple[str, Dict[str, Any]]:
    """skill 脚本一行接入:返回 (markdown 小节, JSON 字典)。永不抛——知识库出任何问题都是「未接入(原因)」。
    alias:当前连接别名,用来匹配环境画像;由调用方给(诊断技能用 common.kbsection.current_alias())。
    知识库这一层不读登录会话 —— 它两个包都带,而导入环境不连库(delivery/manifest.py 的归属清单与守卫测试)。"""
    from . import render as kbrender
    try:
        result = from_findings(findings, kb_dir=kb_dir, alias=alias, env_ctx=env_ctx)
    except Exception as exc:                           # 兜底,理论上 from_findings 已不抛
        result = QueryResult(status=KbStatus(attached=False, reason=f"知识库检索异常:{exc}"))
    return kbrender.render_section(result), result_to_dict(result)


# ---------------------------------------------------------------- entry points


def from_findings(findings: Sequence[Any], kb_dir: Optional[pathlib.Path] = None,
                  session: Optional[KbSession] = None, alias: str = "",
                  env_ctx: Optional[EnvQueryContext] = None) -> QueryResult:
    """诊断 skill 的确定性入口:每条 finding 一组引用;永不抛。"""
    started = time.monotonic()
    own = session is None
    sess = session or KbSession.open(kb_dir)
    sess.alias = alias or (env_ctx.alias if env_ctx else "") or sess.alias
    try:
        if not sess.attached:
            items: Tuple[FindingRefs, ...] = ()
        elif env_ctx is not None:
            items = tuple(
                sess.search_with_env(
                    str(getattr(f, "code", "") or f"#{i}"), finding_label(f),
                    finding_query_text(f), env_ctx, topics=sess.topics_for_finding(f),
                )
                for i, f in enumerate(findings)
            )
        else:
            items = tuple(sess.search(str(getattr(f, "code", "") or f"#{i}"), finding_label(f),
                                      finding_query_text(f), objects=(), topics=sess.topics_for_finding(f))
                          for i, f in enumerate(findings))
        status = sess.status()
    except Exception as exc:                      # 兜底:知识库任何异常都不许炸掉 skill
        status = KbStatus(attached=False, reason=f"知识库检索异常:{exc}")
        items = ()
    finally:
        if own:
            sess.close()
    return QueryResult(status=status, items=items, elapsed_ms=int((time.monotonic() - started) * 1000))


def search_with_env(q_text: str, env_ctx: EnvQueryContext, *, kb_dir: Optional[pathlib.Path] = None,
                    session: Optional[KbSession] = None, purpose: str = "triage",
                    include_docsets: Optional[bool] = None, free_text: bool = False) -> QueryResult:
    """环境感知前置检索顶层入口(建档 profile / 首诊 triage);永不抛。"""
    started = time.monotonic()
    own = session is None
    sess = session or KbSession.open(kb_dir)
    sess.alias = env_ctx.alias or sess.alias
    try:
        key = f"env:{purpose}"
        label = (q_text or f"环境前置检索({env_ctx.version or env_ctx.system or 'default'})")[:60]
        items = (sess.search_with_env(
            key, label, q_text, env_ctx, purpose=purpose,
            include_docsets=include_docsets, free_text=free_text,
        ),) if sess.attached else ()
        status = sess.status()
    except Exception as exc:
        status = KbStatus(attached=False, reason=f"知识库检索异常:{exc}")
        items = ()
    finally:
        if own:
            sess.close()
    return QueryResult(status=status, items=items, elapsed_ms=int((time.monotonic() - started) * 1000))


def from_text(q: str, kb_dir: Optional[pathlib.Path] = None,
              session: Optional[KbSession] = None, alias: str = "") -> QueryResult:
    """纯问答入口(kb.py query --q [--alias db01])。"""
    started = time.monotonic()
    own = session is None
    sess = session or KbSession.open(kb_dir)
    sess.alias = alias or sess.alias
    try:
        items = (sess.search("q:" + q[:24], q[:60], q, free_text=True, topics=sess.topics_for_text(q)),) \
            if sess.attached else ()
        status = sess.status()
    except Exception as exc:
        status = KbStatus(attached=False, reason=f"知识库检索异常:{exc}")
        items = ()
    finally:
        if own:
            sess.close()
    return QueryResult(status=status, items=items, elapsed_ms=int((time.monotonic() - started) * 1000))
