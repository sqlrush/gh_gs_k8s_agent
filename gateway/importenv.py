"""本人知识库导入环境的地址与口令:网页剪藏(kbclip)与界面上传(kbupload)共用(2026-12-01 从 kbclip 抽出)。

K8s(按需 / 固定池化):导入容器 kb-import-<工号>.<命名空间>.svc,没在跑就拉起来再等就绪;
Fuyao:导入沙箱,地址由路由器给(没有就建、暂停了就恢复)。两边都转到它的 4095(docker/clipd.py)。
不行时直接回一个页面脚本看得懂的 JSON 错误,返回 None。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from . import identity as idt
from . import pods
from .diagnose import NotReady

RECEIVER_PORT = 4095            # 导入容器 / 导入沙箱里的剪藏与上传接收(k8s/templates/kb-import.yaml)


@dataclass(frozen=True)
class Where:
    host: str
    password: str
    sandbox: bool


def in_sandbox(h) -> bool:
    return h.app.pool is not None and bool(getattr(h.app.pool, "handles_kb_import", False))


def locate(h, who: idt.Identity, what: str, again: str) -> Optional[Where]:
    """what:日志里的用途(剪藏 / 上传);again:还在启动时让用户怎么做。"""
    if in_sandbox(h):
        t = _sandbox_target(h, who, what)
        return None if t is None else Where(t.host, t.password, True)
    password = _ready(h, who, what, again)
    if password is None:
        return None
    return Where("%s-%s.%s.svc" % (pods.KIND_KB_IMPORT, who.user_id, h.app.cfg.namespace), password, False)


def note_activity(h, who: idt.Identity, where: Where) -> None:
    """算导入环境的活动,否则刚剪完 / 传完它就可能被回收。"""
    if where.sandbox:
        h.app.pool.note_activity(who.user_id, kind=pods.KIND_KB_IMPORT)
    else:
        h.app.mgr.touch(who.user_id, kind=pods.KIND_KB_IMPORT)


def _reject(h, code: int, msg: str) -> None:
    h._json(code, {"error": msg})


def _sandbox_target(h, who: idt.Identity, what: str):
    from . import poolrouter
    try:
        return h.app.pool.target(who.user_id, True, kind=pods.KIND_KB_IMPORT)
    except pods.PrerequisiteMissing as exc:
        h.app.log("%s:为 %s 准备导入沙箱失败(前置条件):%s" % (what, who.user_id, exc))
        _reject(h, 503, "您的导入环境尚未开通,请联系管理员。")
    except (poolrouter.PoolFull, poolrouter.PoolWait):
        _reject(h, 503, "您的导入环境正在准备(或当前人数已满),请稍后再试。")
    except Exception as exc:                        # noqa: BLE001
        h.app.log("%s:为 %s 准备导入沙箱失败:%s" % (what, who.user_id, exc))
        _reject(h, 502, "导入环境准备失败,请联系平台。")
    return None


def _ready(h, who: idt.Identity, what: str, again: str) -> Optional[str]:
    try:
        return h.app.ensure_ready(who.user_id, True, pods.KIND_KB_IMPORT)
    except pods.PrerequisiteMissing as exc:
        h.app.log("%s:为 %s 准备导入环境失败(前置条件):%s" % (what, who.user_id, exc))
        _reject(h, 503, "您的导入环境尚未开通,请联系管理员。")
    except NotReady as exc:
        h.app.log("%s:%s 的导入环境未就绪:%s" % (what, who.user_id, exc.detail))
        why = ("(%s)" % exc.category) if exc.category else ""
        if exc.permanent:
            _reject(h, 503, "导入环境启动失败%s,等待不会好转,请联系管理员处理。" % why)
        else:
            _reject(h, 504, "导入环境还在启动%s,%s。" % (why, again))
    except Exception as exc:                    # noqa: BLE001
        h.app.log("%s:为 %s 准备导入环境失败:%s" % (what, who.user_id, exc))
        _reject(h, 502, "导入环境准备失败,请联系管理员。")
    return None
