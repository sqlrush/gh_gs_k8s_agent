"""kb.py sync-check / sync-now(1.5.7):管理员说「导入成功了,大盘或诊断环境里却看不到」时,模型一条命令查到底。

现场(2026-12-02):模型手里没有工具,去翻 /opt/agent 的代码、读 root 才能读的文件,最后猜错了原因。这里把要看的都看一遍,
直接给出「问题出在哪一步、原因、能不能自己恢复、要动手的话怎么修」:
  · 本环境知识库:案例、条款、各类条目、关系边各多少;按大盘同样的规则,哪些条目不上大盘、为什么
    (案例解析失败、条款已废止、条款文件读不了、关系边没确认、条目已归档 —— 与 docker/kbcatalog.py 同一个口径);
  · 鲲鹏沙箱(有状态文件,见 syncstatus.py):已发布那份的版本与各目录文件数、谁发布到了第几版(导入环境才有)、
    本地还有哪些改动没发布出去、最近几轮发布 / 拉取的结果、同步进程还在不在;
  · K8s 部署(没有状态文件):直接读写共享知识库,没有同步环节,只核对大盘规则。
`sync-now` 请后台同步马上做一轮(导入环境:发布或合并;诊断环境:拉取),做完报结果。agent 没有 root:写一个固定名字的
请求文件(GSDB_KB_SYNC_REQUEST),root 那边只认「立即同步一次」这一个动作,不读内容、不带参数(docker/fuyao.py)。

给人看的文字不出现内部端口、接口路径、令牌与沙箱里的系统目录。
"""
from __future__ import annotations

import os
import pathlib
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import syncadmin as sa
from . import syncstatus as ss

REQUEST_ENV = "GSDB_KB_SYNC_REQUEST"
LIST_MAX = 20                  # 没发布的文件、不上大盘的条目最多列这么多个
SYNC_NOW_WAIT_S = 150          # sync-now 最多等这么久(合并时要从状态服务取文件)
RESULT_TEXT = {"published": "已发布 v{version}", "merged": "合并了服务端的新内容后已发布 v{version}",
               "unchanged": "没有要发布的改动", "refreshed": "取到别处发布的 v{version}",
               "locked": "正在导入,暂缓发布", "busy": "收尾正在发布,这一轮跳过",
               "stale": "被拒(已发布到 v{server_version}),合并了几轮仍晚一步", "pulled": "已同步到 v{version}",
               "failed": "失败:{error}"}


@dataclass(frozen=True)
class Finding:
    step: str
    cause: str
    auto: str
    fix: str
    blocking: bool = True        # 是不是「看不到」的原因;否则只是附带提示


@dataclass
class Local:
    case_files: int = 0
    cases: int = 0
    rule_files: int = 0
    rules: int = 0
    types: Dict[str, int] = field(default_factory=dict)
    edges: int = 0
    hidden: List[str] = field(default_factory=list)     # 不上大盘的条目及原因
    case_bad: int = 0
    error: str = ""


# ---------------------------------------------------------------- 本环境知识库

def collect_local(kb: pathlib.Path) -> Local:
    """按大盘的规则数一遍本地知识库(与 docker/kbcatalog.build 同一套加载函数)。"""
    from . import cases as kbcases
    from . import catalog as kbcat
    from . import graphfiles
    from . import rulesfile
    out = Local()
    try:
        out.case_files = len(kbcases.iter_case_files(kb))
        cases, findings = kbcases.load_cases(kb)
        out.cases = len(cases)
        bad = [msg for lvl, msg in findings if lvl == "error"]
        out.case_bad = len(bad)
        out.hidden += ["案例 %s(解析失败的案例不上大盘)" % m for m in bad]
        for path in rulesfile.iter_files(kb, "rules", (".yaml", ".yml")):
            out.rule_files += 1
            rel = path.relative_to(kb)
            entries, err = rulesfile.load_rule_file(path)
            if err:
                out.hidden.append("条款文件 %s:%s(整个文件读不了,里面的条款都不上大盘)" % (rel, err))
                continue
            for e in entries:
                if not isinstance(e, dict):
                    continue
                if rulesfile.rule_status(e) == rulesfile.STATUS_ACTIVE:
                    out.rules += 1
                else:
                    out.hidden.append("条款 %s(%s):已废止,按规定不上大盘" % (e.get("id") or "(没有编号)", rel))
        triples, gfind = graphfiles.load_triples(kb, case_ids=[c.id for c in cases])
        out.edges = sum(1 for t in triples if t.status == "accepted")
        pending_edges = len(triples) - out.edges
        if pending_edges:
            out.hidden.append("关系边 %d 条还没确认(没确认的不上大盘)" % pending_edges)
        out.hidden += ["关系图 %s(这条读不了)" % m for lvl, m in gfind if lvl == "error"]
        cat = kbcat.load(kb, with_docsets=False)
        out.types = kbcat.type_counts(cat)
        archived = [e.id for e in cat.entries if e.archived]
        if archived:
            out.hidden.append("已归档的条目 %d 条(%s)按规定不上大盘" % (len(archived), "、".join(archived[:5])
                                                                  + (" 等" if len(archived) > 5 else "")))
    except Exception as exc:                          # noqa: BLE001 —— 读不全也要把能说的说出来
        out.error = "%s: %s" % (type(exc).__name__, exc)
    return out


def _local_lines(kb: pathlib.Path, loc: Local, now: float) -> List[str]:
    from . import catalog as kbcat
    lines = ["位置      : %s" % kb]
    if loc.error:
        lines.append("⚠ 本地知识库没读全:%s" % loc.error)
    lines.append("案例      : 上大盘 %d 个(cases/ 下 %d 个文件%s)" % (
        loc.cases, loc.case_files, ",%d 个解析失败" % loc.case_bad if loc.case_bad else ""))
    lines.append("条款      : 现行 %d 条(rules/ 下 %d 个文件)" % (loc.rules, loc.rule_files))
    kinds = [(name, loc.types.get(k, 0)) for k, name in kbcat.COVERAGE_ROWS if k not in ("norm", "case")]
    lines.append("知识条目  : " + (" · ".join("%s %d" % kv for kv in kinds if kv[1]) or "无"))
    lines.append("关系边    : 已确认 %d 条" % loc.edges)
    latest = _latest_mtime(kb)
    if latest:
        lines.append("最近更新  : %s" % time.strftime("%m-%d %H:%M:%S", time.localtime(latest)))
    return lines


def _latest_mtime(kb: pathlib.Path) -> float:
    latest = 0.0
    for sub in ("cases", "rules", "graph", "errata", "wiki", "product", "runbooks", "defects", "baselines", "profiles"):
        root = kb / sub
        if root.is_dir():
            for p in root.rglob("*"):
                try:
                    latest = max(latest, p.stat().st_mtime)
                except OSError:
                    pass
    return latest


# ---------------------------------------------------------------- 同步(鲲鹏沙箱)

def _num(v: object) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _hm(ts: object, now: float) -> str:
    t = _num(ts)
    if not t:
        return "—"
    return time.strftime("%H:%M:%S" if time.localtime(t)[:3] == time.localtime(now)[:3] else "%m-%d %H:%M", time.localtime(t))


def _ago(ts: object, now: float) -> str:
    s = max(0, int(now - _num(ts)))
    if s < 120:
        return "%d 秒" % s
    if s < 3600:
        return "%d 分钟" % (s // 60)
    return "%d 小时 %d 分钟" % (s // 3600, s % 3600 // 60)


def _event_text(ev: dict) -> str:
    """一轮同步的结果。合并过的说清合并进来的是谁发布的:全是本人 = 上次发布其实成功了、只是没收到回执(v1.5.9)。"""
    result, mf = str(ev.get("result")), ev.get("merged_from")
    if mf and result in ("merged", "unchanged", "refreshed"):
        if result == "refreshed":
            return "取到%s v%s" % (ss.source_text(mf), ev.get("version"))
        note = ss.merged_note(mf)
        return note + (";之后的改动已发布 v%s" % ev.get("version") if result == "merged" else ";没有别的改动要发布")
    try:
        return RESULT_TEXT.get(result, result).format(
            version=ev.get("version"), server_version=ev.get("server_version"), error=ev.get("error") or "原因不明")
    except (KeyError, IndexError, ValueError):
        return result


def _counts_text(counts: Dict[str, int]) -> str:
    names = (("cases", "案例文件"), ("rules", "条款文件"), ("errata", "修正"), ("wiki", "Wiki"), ("product", "产品文档"),
             ("runbooks", "运维手册"), ("defects", "缺陷"), ("baselines", "基线"), ("profiles", "画像"), ("graph", "关系图文件"))
    return " · ".join("%s %d" % (name, counts.get(k, 0)) for k, name in names if counts.get(k)) or "没有内容文件"


def _sync_lines(st: dict, me: str, now: float) -> List[str]:
    kb, importing = st.get("kb") or {}, st.get("kind") == "kb-import"
    srv = kb.get("server") or {}
    alive = now - _num(st.get("updated_at")) <= ss.DEAD_S
    lines = ["同步进程  : " + ("在跑(%s前还有动静)" % _ago(st.get("updated_at"), now) if alive
                              else "⚠ 已 %s没有动静" % _ago(st.get("updated_at"), now))]
    if srv:
        lines.append("已发布    : v%s(%s 发布);%s" % (srv.get("version"), _hm(srv.get("published_at"), now),
                                                  _counts_text(srv.get("counts") or {})))
    recent = srv.get("recent") or []
    if importing and recent:
        lines.append("发布记录  : " + "、".join("%s → v%s(%s)" % (r.get("user"), r.get("v"), _hm(r.get("at"), now))
                                              for r in reversed(recent[-6:])))
    ver = kb.get("version")
    behind = int(_num(srv.get("version")) - _num(ver)) if srv and ver is not None else 0
    if importing:
        pending, files = int(kb.get("pending") or 0), list(kb.get("pending_files") or [])
        head = "本地      : 手上是 v%s%s" % (ver if ver is not None else "—", ",比已发布的落后 %d 个版本" % behind if behind > 0 else "")
        if pending:
            lines.append(head + ";%d 个文件的改动还没发布出去:" % pending)
            lines += ["              %s" % f for f in files[:LIST_MAX]]
            if pending > min(len(files), LIST_MAX):
                lines.append("              ……其余 %d 个" % (pending - min(len(files), LIST_MAX)))
        else:
            lines.append(head + ";本地没有没发布的改动")
    else:
        lines.append("本地      : v%s%s(最近一次成功拉取 %s)" % (ver if ver is not None else "—",
                                                          ",落后已发布 %d 个版本" % behind if behind > 0 else "",
                                                          _hm(kb.get("last_ok_at"), now)))
    hist = list(st.get("history") or [])[-6:]
    if hist:
        lines.append("最近几次  : " + ("\n            ".join("%s %s %s" % (_hm(e.get("at"), now),
                                                                          "发布" if e.get("op") == "publish" else
                                                                          "取回" if e.get("op") == "refresh" else "拉取",
                                                                          _event_text(e)) for e in reversed(hist))))
    return lines


def _classify(err: str) -> Tuple[str, str]:
    """失败分类 → (能不能自己恢复, 要动手时怎么修)。"""
    if err in ("连不上状态服务", "从状态服务取文件时中断") or err.startswith("状态服务返回 5"):
        return ("每分钟自动重试,状态服务恢复后一分钟内同步上",
                "持续超过 10 分钟请联系平台检查状态服务(把这段输出给平台)")
    if err == "沙箱磁盘满了":
        return ("不会自己恢复", "清理收件目录里处理完的文件(kb.py inbox-clean)、删掉不用的大文件后,执行 kb.py sync-now")
    if err == "取冲突文件的服务端版本失败":
        return ("下一轮自动重试", "不用动手;持续出现请联系平台")
    return ("下一轮自动重试", "持续出现请联系平台,把这段输出给平台")


def _diagnose_sync(st: Optional[dict], me: str, kb_dir: pathlib.Path, now: float,
                   admin: Optional[dict] = None) -> List[Finding]:
    """admin:导入环境里 gsdb-kb-admin status 的结果(有它就能让模型自己动手修:重启、看日志)。"""
    can_fix = admin is not None
    if can_fix and sa.unit_down(admin):
        unit = admin.get("unit") or {}
        return [Finding("后台同步服务", "同步服务没在跑(%s/%s,重启过 %s 次)" % (unit.get("active"), unit.get("sub"),
                                                                       unit.get("restarts") or 0), "不会自己恢复",
                        "执行 kb.py sync-restart 重启它(本地改动不会丢);起不来就执行 kb.py sync-log 看日志,把输出给平台")]
    if st is None:
        return [Finding("后台同步", "还没有同步状态(沙箱刚启动不到一分钟,或者同步进程从没跑起来)",
                        "刚启动的话一分钟内就有", "一分钟后再执行 kb.py sync-check;仍然没有,请联系平台检查这台沙箱的后台同步")]
    kb, importing = st.get("kb") or {}, st.get("kind") == "kb-import"
    step = "发布(导入环境 → 共享知识库)" if importing else "拉取(共享知识库 → 本环境)"
    out: List[Finding] = []
    if now - _num(st.get("updated_at")) > ss.DEAD_S:
        fix = ("执行 kb.py sync-restart 重启后台同步服务(本地改动不会丢),一分钟后再 kb.py sync-check;起不来就执行"
               " kb.py sync-log 看日志、把输出给平台" if can_fix else
               "请平台重启这台沙箱的后台同步服务(重新执行一次沙箱启动器也可以);重启后会自动合并、"
               + ("发布,本地改动不会丢。在这之前不要删除或重建这台沙箱" if importing else "拉取"))
        out.append(Finding("后台同步服务", "同步进程停了(已 %s没有动静)" % _ago(st.get("updated_at"), now), "不会自己恢复", fix))
        return out
    result, pending = kb.get("result"), int(kb.get("pending") or 0)
    srv = kb.get("server") or {}
    if ss.initial_sync(st) and result != "failed":    # v1.6.1:启动不等知识库,首轮交给后台同步
        out.append(Finding(step, "首轮同步还没完成(%s 起;沙箱刚启动,知识库由后台同步拉取,不挡启动)"
                           % _hm(kb.get("initial_since"), now), "拉完自动可用,一般一两分钟内",
                           "稍等一两分钟再查;超过 10 分钟还没完成请联系平台"))
    if result == "failed":
        auto, fix = _classify(str(kb.get("error") or ""))
        if can_fix:
            fix += ";完整日志:kb.py sync-log;马上重试:kb.py sync-now"
        out.append(Finding(step, "最近 %d 次都失败:%s(从 %s 起)" % (int(kb.get("fails") or 1), kb.get("error") or "原因不明",
                                                              _hm(kb.get("since"), now)), auto, fix))
    elif result == "stale":
        out.append(_stale_finding(step, kb, srv, me, now, can_fix))
    elif result == "locked" and pending:
        since = _lock_age(kb_dir)
        out.append(Finding(step, "知识库正被导入命令占着%s,这时不发布;%d 个改动等着" % (
            "(已 %s)" % _ago(since, now) if since is not None else "", pending),
            "导完自动发布;没有导入在跑的话,占用超过 10 分钟会自动失效",
            "等导入命令跑完;想马上发布,等它结束后执行 kb.py sync-now"))
    elif importing and pending:
        out.append(Finding(step, "%d 个改动还没到发布的时候(每分钟发布一次)" % pending, "一分钟内自动发布",
                           "想马上发布执行 kb.py sync-now"))
    if kb.get("file_errors"):
        out.append(Finding(step, "%d 个文件写不进本环境" % int(kb["file_errors"]), "每分钟重试", "持续出现请联系平台"))
    if kb.get("skipped_names"):
        out.append(Finding(step, "%d 个文件名不是 UTF-8,发不出去" % int(kb["skipped_names"]), "不会自己恢复",
                           "把这些文件改成正常的文件名后重新导入"))
    return out


def _stale_finding(step: str, kb: dict, srv: dict, me: str, now: float, can_fix: bool) -> Finding:
    """发布被拒、合并了几轮仍晚一步。头几轮下一轮自动再发;连续 STALE_ROUNDS 轮或 STALE_ALERT_S 以上就不再说「不用动手」
    (v1.5.9:以前一直说不用动手,而连续被拒往往是同步出了问题、或有人一刻不停地在发布)。"""
    mf = kb.get("merged_from") or {}
    who = ss.origin(mf, me)
    if who == "self":
        by = "服务端的新版本是本环境自己先前发布成功的(只是没收到回执)"
    elif who == "others":
        by = "别的管理员 %s 已经发布到 v%s" % (ss.others(mf, me), srv.get("version") or "?")
    else:
        names = sorted({r.get("user") for r in srv.get("recent") or [] if r.get("user") and r.get("user") != me})
        by = ("别的管理员 %s 已经" % "、".join(names) if names else "服务端已经") + "发布到 v%s" % (srv.get("version") or "?")
    rounds, since = int(kb.get("fails") or 1), _num(kb.get("since")) or now
    if not ss.stale_stuck(kb, now):
        return Finding(step, "发布被拒:%s,这台合并了几轮仍晚一步(第 %d 轮)" % (by, rounds),
                       "下一轮(一分钟内)自动再合并、发布", "不用动手;想马上再试执行 kb.py sync-now")
    then = ("执行 kb.py sync-log 看日志、kb.py sync-restart 重启后台同步(本地改动不会丢)" if can_fix
            else "请平台查看并重启这台沙箱的后台同步(本地改动不会丢)")
    return Finding(step, "发布连续 %d 轮被拒(从 %s 起,已 %s;%s):自动合并没追上 —— 可能同步异常,或有人在持续发布" % (
        rounds, _hm(since, now), _ago(since, now), by), "可能追不上,不会自己恢复",
        "先执行 kb.py sync-now 立即重试;还不行," + then + ";如果是另一位管理员在持续导入,请他先停一下导入,"
        "等这边发布成功后再继续")


def _lock_age(kb_dir: pathlib.Path) -> Optional[float]:
    """导入命令占住知识库的时刻(锁文件的修改时间);没有锁返回 None。"""
    try:
        return (kb_dir / ".lock").stat().st_mtime
    except OSError:
        return None


def _notes(st: Optional[dict], me: str, kb_dir: pathlib.Path, now: float) -> List[str]:
    """不挡同步、但管理员该知道的:别的管理员也在发布、同步冲突、要重建索引、本人目录被接管。"""
    if not st:
        return []
    kb = st.get("kb") or {}
    notes = [ln for ln in ss.health_lines(st, kb_dir, now) if ln.startswith(("同步冲突", "检索索引", "[warn ] 本人目录"))]
    others = sorted({(r.get("user"), r.get("v")) for r in ((kb.get("server") or {}).get("recent") or [])
                     if r.get("user") and r.get("user") != me}, key=lambda x: _num(x[1]))
    if st.get("kind") == "kb-import" and others:
        last = {}
        for user, v in others:
            last[user] = v
        notes.append("别的管理员也在发布:%s。两边改了同一个文件时,以后发布的那份为准,另一份另存在收件目录的 sync-conflicts/ 下"
                     "(要换回另一份:kb.py sync-restore <批次目录或文件>)" % "、".join("%s 发布到 v%s" % kv for kv in last.items()))
    lost = [e for e in st.get("history") or [] if ss.origin(e.get("merged_from"), me) == "self"]
    if st.get("kind") == "kb-import" and lost:
        e = lost[-1]
        notes.append("%s:本环境上次发布其实已经成功(v%s),只是没收到回执(等状态服务回包超时);后台同步已自动对齐,"
                     "本地改动没丢,不用动手" % (_hm(e.get("at"), now), (e.get("merged_from") or {}).get("to")))
    return notes


# ---------------------------------------------------------------- 结论

def _conclusion(mode: str, st: Optional[dict], findings: List[Finding], loc: Local, now: float,
                readonly: bool) -> Tuple[int, List[str]]:
    blocking = [f for f in findings if f.blocking]
    lines: List[str] = []
    if blocking:
        f = blocking[0]
        lines += ["问题出在:%s" % f.step, "原因    :%s" % f.cause, "自动恢复:%s" % f.auto, "怎么修  :%s" % f.fix]
        for g in blocking[1:]:
            lines.append("另外    :%s —— %s;%s" % (g.step, g.cause, g.fix))
        return 2, lines
    kb = (st or {}).get("kb") or {}
    srv = kb.get("server") or {}
    if mode == "k8s":
        lines.append("同步    :本环境直接读写共享知识库,没有同步环节,导入成功的内容立即就在共享知识库里")
    elif (st or {}).get("kind") == "kb-import":
        lines.append("同步    :导入环境这一侧没有问题,本地的改动都已发布(v%s,%s)" % (kb.get("version"), _hm(
            srv.get("published_at") or kb.get("last_ok_at"), now)))
        lines.append("          诊断环境每分钟拉一次,通常一两分钟内可见;还看不到,请在诊断环境执行 kb.py sync-check 看拉取那一侧")
    else:
        lines.append("同步    :本环境已同步到已发布的最新版 v%s(共享知识库最近一次发布在 %s)" % (
            kb.get("version"), _hm(srv.get("published_at") or kb.get("published_at"), now)))
        lines.append("          你是在那之后导入的话,内容还没从导入环境发布出来:请知识库管理员在导入环境执行 kb.py sync-check")
    if loc.hidden:
        who = "请知识库管理员在导入环境" if readonly else ""
        lines.append("大盘少的:下面这些按大盘的规则不显示 —— 解析失败的按报错改好%s后执行 kb.py index;"
                     "已废止、已归档的按规定不上大盘;关系边确认后才显示" % ("(%s修)" % who if who else ""))
        return 2, lines
    lines.append("大盘    :本环境的知识库没有被大盘规则过滤掉的条目;大盘按文件修改时间缓存,刷新页面即可")
    return 0, lines


def run(kb: pathlib.Path, readonly: bool, now: Optional[float] = None, st: Optional[dict] = None,
        mode: Optional[str] = None) -> Tuple[int, List[str]]:
    """kb.py sync-check 的全部输出(行)与退出码:0 没发现问题,2 找到了问题(结论里写着)。"""
    now = time.time() if now is None else now
    if mode is None:
        mode = "fuyao" if os.environ.get(ss.ENV) else "k8s"
    if mode == "fuyao" and st is None:
        st = ss.load()
    me = os.environ.get("GSDB_USER_ID", "")
    importing = (st or {}).get("kind") == "kb-import" if st else not readonly
    env = ("导入环境" if importing else "诊断环境") + (" · 鲲鹏沙箱(经后台同步与共享知识库来回)" if mode == "fuyao"
                                                 else " · 直接读写共享知识库")
    loc = collect_local(kb)
    lines = ["知识库自查(kb.py sync-check) · %s" % env, "== 本环境的知识库"] + _local_lines(kb, loc, now)
    findings: List[Finding] = []
    if mode == "fuyao":
        lines.append("== 同步")
        lines += _sync_lines(st, me, now) if st else ["同步状态  : 还没有(沙箱刚启动不到一分钟?)"]
        admin = None
        if importing and sa.available():
            admin, err = sa.call("status")
            lines.append("== 同步服务详情(导入环境,只给知识库管理员;令牌、口令已打码)")
            lines += sa.details_lines(admin, now) if admin else ["拿不到:%s" % err]
        findings = _diagnose_sync(st, me, kb, now, admin)
    if loc.hidden:
        lines.append("== 大盘上看不到的(按大盘的规则过滤掉的)")
        lines += ["- %s" % h for h in loc.hidden[:LIST_MAX]]
        if len(loc.hidden) > LIST_MAX:
            lines.append("- ……其余 %d 条" % (len(loc.hidden) - LIST_MAX))
    notes = _notes(st, me, kb, now) if mode == "fuyao" else []
    code, concl = _conclusion(mode, st, findings, loc, now, readonly)
    lines += ["== 结论"] + concl + (["== 另请留意"] + notes if notes else [])
    return code, lines


# ---------------------------------------------------------------- 立即同步一次

def sync_now(timeout_s: float = SYNC_NOW_WAIT_S, clock: Callable[[], float] = time.time,
             sleep: Callable[[float], None] = time.sleep) -> Tuple[int, List[str]]:
    """请后台同步马上做一轮(导入环境发布或合并,诊断环境拉取),做完报结果。K8s 部署没有同步环节。
    导入环境有 gsdb-kb-admin 时直接让它做(当场出结果,同步进程停了也能做);否则留请求文件给后台同步。"""
    req = os.environ.get(REQUEST_ENV) or ""
    if not req or not os.environ.get(ss.ENV):
        return 0, ["本环境直接读写共享知识库,没有同步环节,不用同步。"]
    if sa.available() and ((ss.load() or {}).get("kind") == "kb-import"):
        return sa.sync_cmd()
    t0 = clock()
    try:
        fd = os.open(req, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o644)
        try:
            os.write(fd, b"1\n")
        finally:
            os.close(fd)
    except OSError as exc:
        return 1, ["请求没写进去(%s):请联系平台" % (exc.strerror or exc)]
    st: Optional[dict] = None
    while clock() - t0 < timeout_s:
        sleep(1.0)
        st = ss.load()
        kb = (st or {}).get("kb") or {}
        served = _num(kb.get("served_at"))
        if served >= t0 - 1 and _num(kb.get("at")) >= served:
            break
    else:
        return 2, ["后台同步 %d 秒内没有处理这个请求:同步进程可能停了。执行 kb.py sync-check 看结论" % int(timeout_s)]
    kb = (st or {}).get("kb") or {}
    now = clock()
    lines = ["已请后台同步马上做了一轮(%s):%s" % (_hm(kb.get("at"), now), _event_text(kb))]
    if st.get("kind") == "kb-import":
        pending = int(kb.get("pending") or 0)
        lines.append("本地还有 %d 个文件的改动没发布出去" % pending if pending else "本地的改动都已发布")
    ok = bool(kb.get("ok")) and not (st.get("kind") == "kb-import" and int(kb.get("pending") or 0))
    if not ok:
        lines.append("没有一次做成:执行 kb.py sync-check 看问题出在哪一步、怎么修")
    return (0 if ok else 2), lines


__all__ = ["run", "sync_now", "collect_local", "Finding", "REQUEST_ENV"]
