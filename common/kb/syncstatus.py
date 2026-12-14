"""知识库同步的状态(鲲鹏沙箱 / Fuyao 模式,1.5.7):读沙箱里后台同步写的状态文件,给 kb.py health 与大盘说人话。

现场(2026-12-02):导入环境本地显示导入成功,大盘却一个多小时停在「案例 1、条款 0」—— 发布早就断了,
可模型、管理员、大盘谁都看不出来。状态文件由 root 侧的后台同步写(docker/syncstatus.py,格式见那里),
路径在环境变量 GSDB_KB_SYNC_STATUS 里;K8s 部署与只装技能包的环境没有这个变量(知识库直接在 NAS 上,不经同步),
这里一律返回空。

给人看的文字只说时间、版本、结果与原因,不出现内部端口、接口路径、沙箱里的系统目录。

知识库同步中(诊断环境,v1.6.1):启动器不再等知识库拉完就起 opencode,首轮交给后台同步(状态文件 kb.initial 为真)。
这期间知识库技能(检索、读取、大盘)不报「未接入 / 目录不存在」、也不悄悄给空结果,而是如实说「知识库同步中」、
按已经到的部分作答(syncing_note();接入点:query.KbSession.status → render、kb.py、kbsection)。
"""
from __future__ import annotations

import json
import os
import pathlib
import time
from typing import List, Optional

ENV = "GSDB_KB_SYNC_STATUS"
SCHEMA = 1
STALE_S = 10 * 60          # 诊断环境超过这么久没同步成功 → 提示
DEAD_S = 5 * 60            # 状态文件这么久没更新 → 后台同步没在跑(它每 5 秒写一次;发布等回包时由心跳线程写)
CONFLICT_DIR_PREFIX = "inbox/sync-conflicts/"
# 发布被拒(合并了几轮仍晚一步,stale)连续这么多轮、或从第一次被拒起已经这么久:不再说「下一轮自动再发、不用动手」,
# 说明自动合并没追上(v1.5.9;每轮一分钟,5 轮约 5 分钟)
STALE_ROUNDS = 5
STALE_ALERT_S = 10 * 60


# ---------------------------------------------------------------- 合并进来的是谁发布的(与 docker/syncstatus.py 同一规则)

def origin(merged_from: Optional[dict], me: Optional[str] = None) -> str:
    """self(全是本人发布的 = 本环境上次发布其实成功了、只是没收到回执)/ others / ""(说不清)。
    状态文件里有 root 侧按本人工号算好的 origin 就用它;kb.py sync-now 直接拿到的结果没有,按本环境的工号算。"""
    if not merged_from:
        return ""
    if merged_from.get("origin") is not None:
        return str(merged_from.get("origin") or "")
    me = os.environ.get("GSDB_USER_ID", "") if me is None else me
    if not merged_from.get("complete") or not me:
        return ""                                 # 记录不全、或不知道本人是谁:不下结论
    return "self" if list(merged_from.get("users") or []) == [me] else "others"


def others(merged_from: Optional[dict], me: Optional[str] = None) -> str:
    me = os.environ.get("GSDB_USER_ID", "") if me is None else me
    return "、".join(u for u in (merged_from or {}).get("users") or [] if u != me)


def merged_note(merged_from: Optional[dict], me: Optional[str] = None) -> str:
    """一句话说清合并进来的是什么。2026-12-03 现场:发布等回包超时,其实服务端写成了,下一轮 409、合并 ——
    以前一律说成「别的管理员先发布了」。"""
    mf = merged_from or {}
    who = origin(mf, me)
    if who == "self":
        return "本环境上次发布其实已经成功(v%s),只是没收到回执" % mf.get("to")
    if who == "others":
        return "先合并了别的管理员 %s 发布的新内容(到 v%s)" % (others(mf, me), mf.get("to"))
    return "先合并了服务端的新内容" + ("(到 v%s)" % mf["to"] if mf.get("to") else "")


def source_text(merged_from: Optional[dict], me: Optional[str] = None) -> str:
    """取回的新内容是谁发布的。"""
    who = origin(merged_from, me)
    return {"self": "本人在别处发布的", "others": "别的管理员 %s 发布的" % others(merged_from, me)}.get(who, "别处发布的")


def stale_stuck(kb: dict, now: float) -> bool:
    """发布一直被拒:连续 STALE_ROUNDS 轮,或从第一次被拒起已有 STALE_ALERT_S。"""
    if kb.get("result") != "stale":
        return False
    since = _num(kb.get("since")) or now
    return int(kb.get("fails") or 0) >= STALE_ROUNDS or now - since >= STALE_ALERT_S


def initial_sync(st: Optional[dict]) -> bool:
    """诊断环境的知识库首轮同步还没完成(导入环境启动时就拉齐了,不算)。"""
    return bool(st) and st.get("kind") != "kb-import" and bool((st.get("kb") or {}).get("initial"))


_UNSET: dict = {}


def syncing_note(st: Optional[dict] = _UNSET, now: Optional[float] = None) -> str:
    """首轮同步还没完成时给检索 / 读取结果加的一句;不在同步中返回空串。st 不给就读状态文件(没有状态文件 = 空串)。"""
    st = load() if st is _UNSET else st
    if not initial_sync(st):
        return ""
    now = time.time() if now is None else now
    kb = st.get("kb") or {}
    head = "知识库同步中:沙箱刚启动,共享知识库正在后台同步(%s 起,首轮还没完成)" % _hm(kb.get("initial_since"), now)
    if _dead(st, now):
        head += ";⚠ 后台同步已 %s 没有动静,请联系平台" % _ago(st.get("updated_at"), now)
    elif kb.get("result") == "failed":
        head += ";最近一次没同步上(%s),每分钟自动重试" % (kb.get("error") or "原因不明")
    return head + "。结果只基于已经同步到的部分,可能不全:请如实告诉用户「知识库同步中」,稍后再查;不得用自带知识冒充规范"


def load(path: Optional[str] = None) -> Optional[dict]:
    p = path if path is not None else (os.environ.get(ENV) or "")
    if not p:
        return None
    try:
        data = json.loads(pathlib.Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("v") == SCHEMA else None


def _num(v: object) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _hm(ts: object, now: float) -> str:
    t = _num(ts)
    if not t:
        return "—"
    lt, ln = time.localtime(t), time.localtime(now)
    return time.strftime("%H:%M" if lt[:3] == ln[:3] else "%m-%d %H:%M", lt)


def _full(ts: object) -> str:
    t = _num(ts)
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""


def _ago(ts: object, now: float) -> str:
    s = max(0, int(now - _num(ts)))
    if s < 3600:
        return "%d 分钟" % max(1, s // 60)
    if s < 86400:
        return "%d 小时 %d 分钟" % (s // 3600, s % 3600 // 60)
    return "%d 天" % (s // 86400)


def _dead(st: dict, now: float) -> bool:
    return now - _num(st.get("updated_at")) > DEAD_S


def _publish_text(kb: dict, now: float) -> str:
    result, pending, ver = kb.get("result"), int(kb.get("pending") or 0), kb.get("version")
    mf = kb.get("merged_from")
    if result in ("published", "merged"):
        merged = "(%s)" % merged_note(mf) if result == "merged" else ""
        return "%s 已发布 v%s%s,本地没有待发布的改动" % (_hm(kb.get("at"), now), ver, merged)
    if result == "unchanged":
        if origin(mf) == "self":
            return "本地没有待发布的改动(知识库 v%s;%s)" % (ver, merged_note(mf))
        return "本地没有待发布的改动(知识库 v%s,上次成功同步 %s)" % (ver, _hm(kb.get("last_ok_at"), now))
    if result == "refreshed":
        return "本地没有待发布的改动;%s 已取到%s v%s" % (_hm(kb.get("at"), now), source_text(mf), ver)
    if result == "stale":
        left = ";本地有 %d 个文件的改动还没发布" % pending if pending else ""
        if stale_stuck(kb, now):
            return ("⚠ 连续 %d 轮发布被拒(从 %s 起):自动合并没追上,可能同步异常或有人在持续发布%s,大盘与诊断环境暂时看不到。"
                    "执行 kb.py sync-check 看怎么修" % (int(kb.get("fails") or 1), _hm(kb.get("since"), now), left))
        return "%s 发布被拒(%s)%s;一分钟内自动再合并、发布" % (_hm(kb.get("at"), now), kb.get("error") or "服务端版本变了", left)
    if result == "locked":
        return "正在导入,导完自动发布" + (";本地有 %d 个文件的改动待发布" % pending if pending else "")
    if result == "busy":
        return "收尾正在发布,稍后再看"
    if result == "pulled":
        return "启动时已取到知识库 v%s;之后导入的内容每分钟自动发布一次" % ver
    left = ("本地有 %d 个文件的改动还没发布" % pending) if pending else "本地的改动还没发布出去"
    return ("⚠ 最近 %d 次都没发出去(%s),从 %s 起;%s,大盘与诊断环境暂时看不到它们。每分钟自动重试,一直这样请联系平台"
            % (int(kb.get("fails") or 1), kb.get("error") or "原因不明", _hm(kb.get("since"), now), left))


def _pull_text(kb: dict, now: float) -> str:
    ver, last_ok = kb.get("version"), kb.get("last_ok_at")
    if kb.get("ok"):
        published = ("(知识库最近发布 %s)" % _hm(kb.get("published_at"), now)) if kb.get("published_at") else ""
        return "%s 已同步到 v%s%s" % (_hm(kb.get("at"), now), ver, published)
    if not last_ok or now - _num(last_ok) > STALE_S:
        return ("⚠ 已 %s 没同步上(%s),本环境的知识库停在 v%s:检索与大盘看到的可能不是最新内容,一直这样请联系平台"
                % (_ago(last_ok or kb.get("since"), now), kb.get("error") or "原因不明", ver if ver is not None else "—"))
    return "最近一次没同步上(%s),每分钟自动重试;上次成功 %s(v%s)" % (kb.get("error") or "原因不明", _hm(last_ok, now), ver)


def _index_older_than(kb_dir: pathlib.Path, since: float) -> bool:
    try:
        return (kb_dir / "index" / "state.json").stat().st_mtime < since
    except OSError:
        return True


def health_lines(st: Optional[dict], kb_dir: Optional[pathlib.Path] = None, now: Optional[float] = None) -> List[str]:
    """kb.py health 在「收件目录」之后输出的几行。导入环境说发布,诊断环境说同步;没有状态文件时为空。"""
    if not st:
        return []
    now = time.time() if now is None else now
    kb = st.get("kb") or {}
    importing = st.get("kind") == "kb-import"
    label = "知识库发布  : " if importing else "知识库同步  : "
    if _dead(st, now):
        lines = [label + "⚠ 后台同步已 %s 没有动静(同步程序可能没在跑),%s:请联系平台"
                 % (_ago(st.get("updated_at"), now), "本地的改动发不出去" if importing else "检索与大盘看到的可能不是最新内容")]
    elif not kb:
        lines = [label + "还没同步过(沙箱刚启动,稍等一分钟)"]
    elif initial_sync(st):
        lines = [label + syncing_note(st, now).split("。", 1)[0].replace("知识库同步中:", "同步中 —— ", 1)]
    else:
        lines = [label + (_publish_text(kb, now) if importing else _pull_text(kb, now))]
    c = kb.get("conflicts") or {}
    cdir = str(c.get("dir") or "")
    if c.get("count") and cdir.startswith(CONFLICT_DIR_PREFIX) and (kb_dir is None or (kb_dir / cdir).is_dir()):
        where = str(kb_dir / cdir) if kb_dir is not None else cdir
        lines.append("同步冲突    : %s 有 %d 个文件两边都改过,已用本环境的版本发布;另一位改的那份存在 %s,"
                     "请核对,需要的内容并进来后删掉这个目录" % (_hm(c.get("at"), now), int(c["count"]), where))
    since = _num(kb.get("reindex_since"))
    if importing and since and kb_dir is not None and _index_older_than(kb_dir, since):
        lines.append("检索索引    : ⚠ %s 合并进来别处发布的内容,本地检索索引还没重建:请执行 kb.py index"
                     "(只算缺的那部分,建完自动发布)" % _hm(since, now))
    if kb.get("skipped_names"):
        lines.append("[warn ] %d 个文件名不是 UTF-8,发布时跳过了:请改成正常的文件名后重新导入" % int(kb["skipped_names"]))
    if kb.get("file_errors"):
        lines.append("[warn ] %d 个知识库文件没拉下来,每分钟自动重试;一直这样请联系平台" % int(kb["file_errors"]))
    if st.get("lease") == "lost":
        lines.append("[warn ] 本人目录已由另一台沙箱接管:这台沙箱的对话记录不再保存(知识库照常同步),请重新进入本环境")
    return lines


def dashboard(st: Optional[dict], now: Optional[float] = None) -> Optional[dict]:
    """大盘知识库页用的一小块:最近同步 / 最近发布的时刻、版本,没同步上时给管理员看的一句提示。"""
    if not st:
        return None
    now = time.time() if now is None else now
    kb = st.get("kb") or {}
    dead = _dead(st, now)
    last_ok = _num(kb.get("last_ok_at"))
    syncing = initial_sync(st)
    stuck = dead or (not syncing and not kb.get("ok") and (not last_ok or now - last_ok > STALE_S) and bool(kb))
    hint = "知识库同步中(沙箱刚启动,首轮还没完成),这里的数字稍后会补全" if syncing and not dead else ""
    if stuck:
        why = "后台同步没在跑" if dead else (kb.get("error") or "原因不明")
        hint = ("本环境的知识库已经 %s 没从共享知识库同步上(%s),看到的可能不是最新内容。"
                "请联系平台检查本环境的知识库同步;导入后迟迟看不到的,知识库管理员可在导入环境执行 kb.py health 看「知识库发布」一行"
                % (_ago(last_ok or st.get("updated_at"), now), why))
    return {"version": kb.get("version"), "synced_at": _full(last_ok), "published_at": _full(kb.get("published_at")),
            "ok": not stuck, "hint": hint}


__all__ = ["ENV", "load", "initial_sync", "syncing_note", "health_lines", "dashboard", "origin", "others", "merged_note",
           "source_text", "stale_stuck",
           "STALE_ROUNDS", "STALE_ALERT_S"]
